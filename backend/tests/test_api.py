"""Local workbench API, snapshot consistency, idempotent commands and finite SSE replay."""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.models import Batch, Run, Task
from app.db.tasks import _event, claim_step, set_paused, start_idea_batch
from app.main import create_app
from app.workflow.transitions import next_on_success


@pytest.fixture
def client(engine, tmp_path):
    with TestClient(
        create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    ) as api:
        yield api


def test_task_api_unknown_command_and_sse(client, ideas):
    data = {"batch_id": str(uuid4()), "idea_ids": [str(ideas[0])]}
    response = client.post("/api/batches", json=data)
    assert response.status_code == 200, response.text
    assert client.post("/api/batches", json=data).json() == response.json()
    assert client.post("/api/batches", json={**data, "mode": "automatic"}).status_code == 409
    key = response.json()["task_ids"][0]
    url = "/api/tasks/" + key
    assert client.get("/api/overview").json()["counts"] == {"queued": 1}
    task = client.get(url).json()
    assert task["seq"] == 1 and task["events"][0]["seq"] == 1
    assert task["progress"] == {
        "next": {"when": "admission", "target": "plan"},
        "recent": [],
        "more": False,
    }
    assert client.get("/api/tasks").json()["items"][0]["id"] == key
    command = {"kind": "change", "req_no": 1, "command_id": str(uuid4()), "text": "加彩色粒子"}
    for _ in range(2):
        assert client.post(url + "/commands", json=command).json()["req_no"] == 2
    assert client.post(url + "/commands", json={**command, "text": "different"}).status_code == 409
    cancel = {"kind": "cancel", "command_id": str(uuid4()), "req_no": 2}
    assert client.post(url + "/commands", json=cancel).json()["task_status"] == "cancelled"
    assert client.get(url).json()["progress"]["next"] is None
    events = client.get(url + "/events?after=1").json()
    assert [e["seq"] for e in events] == [2, 3]
    res = client.get(url + "/stream?after=0", headers={"Last-Event-ID": "1"})
    assert res.headers["content-type"].startswith("text/event-stream")
    assert "event: closed" in res.text
    assert [
        json.loads(line[6:]) for line in res.text.splitlines() if line.startswith('data: {"seq"')
    ] == events
    assert client.get(url + "/stream?after=400").status_code == 409
    assert client.get("/api/tasks/" + str(uuid4())).status_code == 404


def test_progress_matches_workflow_and_confirmation():
    batch = Batch(mode="staged", gates=["plan"])
    task = Task(status="queued", phase="prototype", stage="plan", resume_data={})
    assert next_on_success(task, batch) == {"when": "success", "target": "waiting_approval"}
    task.status = "waiting_approval"
    task.resume_data = {"gate_thread": "gate", "next_stage": "assets"}
    assert next_on_success(task, batch) == {"when": "confirmation", "target": "assets"}
    task.status = "queued"
    task.resume_data["approved"] = "ok"
    assert next_on_success(task, batch) == {"when": "approved", "target": "assets"}
    for status in ("paused", "needs_review", "shelved", "delivered", "cancelled", "failed"):
        task.status = status
        assert next_on_success(task, batch) is None
    task.resume_data = {}
    task.status = "running"
    task.stage = "judge"
    assert next_on_success(task, batch) is None
    task.stage = "test"
    assert next_on_success(task, batch)["target"] == "judge"
    task.phase = "polish"
    assert next_on_success(task, batch)["target"] == "package"
    task.stage = "verify"
    assert next_on_success(task, batch)["target"] == "delivered"


def test_progress_history_is_scoped_bounded_and_does_not_expose_tool_data(client, sessions, ideas):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
        for _ in range(31):
            run = claim_step(db, "test-worker")
            db.get(Run, run.run_id).result = {"outcome": "ready", "private": "not-for-ui"}
            set_paused(db, key, uuid4(), 1, paused=True)
            set_paused(db, key, uuid4(), 1, paused=False)
        (other,) = start_idea_batch(db, uuid4(), ideas[1:2])
    response = client.get(f"/api/tasks/{key}")
    progress = response.json()["progress"]
    assert progress["more"] and len(progress["recent"]) == 30
    assert all(row["status"] == "obsolete" for row in progress["recent"])
    assert progress["recent"][0]["id"] == str(run.run_id)
    assert not any(name in response.text for name in ("not-for-ui", "checkpoint_id"))
    assert not client.get(f"/api/tasks/{other}").json()["progress"]["recent"]


def test_events_by_attempt_keep_task_cursor_and_isolation(client, sessions, ideas):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
        old = claim_step(db, "worker-1")
        task = db.get(Task, key)
        _event(db, task, "model.streaming", run_id=old.run_id, characters=123)
        set_paused(db, key, uuid4(), 1, paused=True)
        set_paused(db, key, uuid4(), 1, paused=False)
        new = claim_step(db, "worker-2")
        assert old.step_no == new.step_no and old.req_no == new.req_no
        _event(db, task, "operation.unknown", run_id=old.run_id, reason="待核对")
        _event(db, task, "model.streaming", run_id=new.run_id, characters=456)
        (other,) = start_idea_batch(db, uuid4(), ideas[1:2])
    url = f"/api/tasks/{key}/events"
    events = client.get(url).json()
    pages = {str(c.run_id): [e for e in events if e["run_id"] == str(c.run_id)] for c in (old, new)}
    for run_id, expected in pages.items():
        page = client.get(url, params={"run_id": run_id, "limit": 1}).json()
        assert page == expected[:1]
        tail = client.get(url, params={"run_id": run_id, "after": page[-1]["seq"]}).json()
        assert page + tail == expected
        assert client.get(f"/api/tasks/{other}/events?run_id={run_id}").json() == []
    assert pages[str(old.run_id)][-1]["kind"] == "operation.unknown"
    assert client.get(url + "?run_id=oops").status_code == 422


def test_policy_and_invalid_inputs(client, ideas):
    data = {"batch_id": str(uuid4()), "idea_ids": [str(ideas[0])]}
    for origin in ["null", "http://127.0.0.1:8700", "https://foreign.example"]:
        assert client.post("/api/batches", json=data, headers={"Origin": origin}).status_code == 403
    for extra in [
        {"mode": "staged"},
        {"selection_limit": 0},
        {"idea_ids": []},
        {"budget": -5},
        {"secret": "no"},
    ]:
        assert client.post("/api/batches", json={**data, **extra}).status_code == 422
    assert client.get("/api/tasks").json()["items"] == []
    assert "api_key" not in client.get("/api/overview").text
