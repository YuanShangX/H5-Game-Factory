"""End-to-end automatic production and continuation. Only the vendor HTTP is simulated."""

import asyncio
import json
from collections import Counter
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import Asset, Build, Command, Game, Idea, Operation, Requirement, Task
from app.db.models import TestRun as Report
from app.harness.context import Harness
from app.harness.files import sha
from app.main import create_app
from app.production import handlers
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.worker import Worker
from tests.test_gateway import provider, sse
from tests.test_planning import specimen
from tests.test_trials import JS


def tool_response(name, args, request_id):
    action = {
        "index": 0,
        "id": "call-" + request_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }
    return sse([{"tool_calls": [action]}], "tool_calls", message_id=request_id)


def contract(name, content):
    if name == "Blueprint":
        plan = specimen()
        plan["assets"] = [
            {
                "key": "coin",
                "method": "draw",
                "phase": "prototype",
                "description": "圆形金币",
                "width": 32,
                "height": 32,
                "reference": None,
            }
        ]
        return plan
    if name == "Illustration":
        return {
            "shapes": [
                {
                    "kind": "ellipse",
                    "points": [70, 70, 930, 930],
                    "fill": "#ffcc00",
                    "outline": "#552200",
                    "width": 40,
                }
            ]
        }
    assessment = {
        "outcome": "recommend",
        "quality": 75,
        "rationale": "单击操作可实现",
        "controls": "点击金币",
        "fun": "收集",
        "feasibility": "单机",
        "risks": [],
    }
    if name == "Selection":
        return assessment
    assert all(image["image_url"]["url"].startswith("data:image/") for image in content[1:])
    data = json.loads(content[0]["text"])
    assert len(content) - 1 == len(data["frames"]) > 0
    if name == "Verdict":
        assert data["observed"]["play"]["actual"]["after"]["score"]["text"] == "1"
        return {
            **assessment,
            "outcome": "polish",
            "observations": ["收集成功"],
            "next_action": "调整配色",
        }
    assert name == "VisualReview"
    return {"outcome": "pass", "issues": [], "observation": "测试替身", "frames": data["frames"]}


def start_game(engine, sessions, tmp_path, *, verdict="polish"):
    requests = {}
    source = JS.replace("collect", '<img alt="coin" src="./assets/coin.png">')

    def handle(req):
        body = json.loads(req.content)
        key = req.headers["idempotency-key"]
        assert body["stream"] and key not in requests
        if "tools" in body:
            if body["messages"][-1]["role"] == "tool":
                requests[key] = "FinishEdit"
                return tool_response("FinishEdit", {"summary": "完成测试工程"}, key)
            requests[key] = "WriteSource"
            content = source
            if "Verdict" in requests.values():
                content += "\ndocument.body.style.backgroundColor = '#ffeedd';"
            return tool_response("WriteSource", {"path": "src/main.ts", "content": content}, key)
        name = body["response_format"]["json_schema"]["name"]
        requests[key] = name
        reply = contract(name, body["messages"][-1]["content"])
        if name == "Verdict":
            reply["outcome"] = verdict
        return sse([{"content": json.dumps(reply)}], message_id=key)

    ai = provider(handle)
    cfg = ai.settings
    cfg.data_root = tmp_path
    cfg.llm_vision_model = cfg.llm_model
    cfg.llm_response_format = "json_schema"
    with sessions.begin() as db:
        idea = Idea(title="收集金币", description="点击金币得一分", fingerprint=sha(b"coin"))
        db.add(idea)
        db.flush()
        payload = {
            "idea_ids": [str(idea.id)],
            "batch_id": str(uuid4()),
            "mode": "automatic",
            "selection_limit": 1,
            "currency": "TOK",
            "budget": "2000000",
        }
    with TestClient(create_app(settings=cfg, engine=engine)) as client:
        started = client.post("/api/batches", json=payload)
        assert (
            started.status_code == 200
            and client.post("/api/batches", json=payload).json() == started.json()
        )
        key = UUID(started.json()["task_ids"][0])
        assert not client.get("/api/releases").json()["items"]
    return ai, requests, key, payload["batch_id"]


def drain(engine, sessions, ai):
    with checkpoints(engine, schema=None) as saver:
        runner = Worker(Workflow(Harness(sessions, ai.settings, handlers(), gateway=ai), saver))
        for _ in range(18):
            if not asyncio.run(runner.once()):
                return
        raise AssertionError("automatic queue did not drain")


def test_automatic_production_through_public_api(engine, sessions, tmp_path):
    ai, requests, key, batch_id = start_game(engine, sessions, tmp_path)
    drain(engine, sessions, ai)
    with sessions() as db:
        task = db.get(Task, key)
        assert task.status == "delivered", (
            task.status,
            task.stage,
            task.reason,
            list(requests.values()),
        )
        assert not db.scalar(select(Command))
        reports = list(db.scalars(select(Report).order_by(Report.sealed_at)))
        assert [r.scope for r in reports] == ["prototype", "polish", "package"]
        assert all(
            r.sealed_at and len(r.environment["frames"]) > 0 and not r.blockers for r in reports
        )
        assert len(list(db.scalars(select(Asset)))) == 1
        builds = list(db.scalars(select(Build).order_by(Build.version_no)))
        assert builds[0].git_commit != builds[1].git_commit == builds[2].git_commit
        calls = list(db.scalars(select(Operation).where(Operation.provider.startswith("chat:"))))
        assert {str(op.id) for op in calls} == set(requests)
        assert all(op.status == "succeeded" for op in calls)
        assert Counter(requests.values()) == Counter(
            Selection=1,
            Blueprint=2,
            Illustration=1,
            WriteSource=2,
            FinishEdit=2,
            VisualReview=3,
            Verdict=1,
        )
    with TestClient(create_app(settings=ai.settings, engine=engine)) as client:
        batch = client.get("/api/batches/" + batch_id).json()
        assert batch["counts"] == {"delivered": 1}
        assert batch["spent"] == str(10 * len(requests)) and batch["held"] == "0"
        assert not batch["operations"] and not batch["receipts_due"]
        (item,) = client.get("/api/releases").json()["items"]
        assert item["id"] == str(task.candidate_build_id)
        assert item["report_id"] == str(reports[-1].id)
        assert "assets/coin.png" in item["files"]
        download = client.get("/api/releases/" + item["id"] + "/download")
        assert download.status_code == 200 and sha(download.content) == item["digest"]


def test_continue_shelved_prototype(engine, sessions, tmp_path):
    ai, requests, key, batch_id = start_game(engine, sessions, tmp_path, verdict="shelve")
    drain(engine, sessions, ai)
    with sessions() as db:
        task = db.get(Task, key)
        assert task.status == "shelved", (task.stage, task.reason)
        base = db.get(Build, task.candidate_build_id)
        assert base.kind == "preview" and base.boot_ok
        assert db.get(Game, task.game_id).accepted_build_id is None
    url = f"/api/tasks/{key}/builds/{base.id}"
    resume = {
        "batch_id": str(uuid4()),
        "instruction": "调整配色",
        "locked": ["点击金币只加一分"],
        "mode": "automatic",
        "budget": "2000000",
    }
    with TestClient(create_app(settings=ai.settings, engine=engine)) as client:
        assert not client.get("/api/releases").json()["items"]
        before = client.get("/api/batches/" + batch_id).json()
        assert before["counts"] == {"shelved": 1} and before["held"] == "0"
        path = tmp_path / base.path / "game.js"
        source = path.read_bytes()
        path.write_bytes(b"altered")
        assert client.post(url + "/continue", json=resume).status_code == 409
        path.write_bytes(source)
        response = client.post(url + "/continue", json=resume)
        assert response.status_code == 200, response.text
        assert client.post(url + "/continue", json=resume).json() == response.json()
        child_id = UUID(response.json()["id"])
        assert child_id != key
    with sessions() as db:
        child = db.get(Task, child_id)
        assert child.game_id == task.game_id and child.phase == "polish" and child.stage == "plan"
        req = db.get(Requirement, (child_id, 1))
        assert req.base_build_id == base.id and req.constraints_json == resume["locked"]
    drain(engine, sessions, ai)
    with sessions() as db:
        assert db.get(Task, key).status == "shelved"
        child = db.get(Task, child_id)
        assert child.status == "delivered", (child.stage, child.reason)
        accepted = db.get(Build, db.get(Game, child.game_id).accepted_build_id)
        assert accepted.task_id == child_id and accepted.git_commit != base.git_commit
        assert len(list(db.scalars(select(Asset)))) == 1
        assert len(requests) == 12 and list(requests.values()).count("Illustration") == 1
    with TestClient(create_app(settings=ai.settings, engine=engine)) as client:
        assert client.get(url + "/preview").json()["digest"] == base.digest
        assert path.read_bytes() == source
        assert client.get("/api/batches/" + batch_id).json()["spent"] == before["spent"]
        batch = client.get("/api/batches/" + resume["batch_id"]).json()
        assert batch["counts"] == {"delivered": 1} and batch["held"] == "0"
        assert int(batch["spent"]) + int(before["spent"]) == 10 * len(requests)
        download = client.get(f"/api/releases/{accepted.id}/download")
        assert download.status_code == 200 and sha(download.content) == accepted.digest
