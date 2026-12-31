"""Real test driver and report sealing. The tiny fixture intentionally exercises failure cases."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select, text

from app.config import Settings
from app.db.models import Task
from app.db.models import TestResult as Outcome
from app.db.models import TestRun as Report
from app.db.tasks import start_idea_batch
from app.errors import AppError
from app.harness import replay
from app.harness.browser import play_page
from app.harness.context import Harness
from app.harness.replay import compare, trajectory
from app.harness.tools import Editor
from app.main import create_app
from app.production import handlers
from app.production.evidence import verify_report
from app.production.planning import freeze
from app.production.spec import Action, Blueprint, Probe
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.worker import Worker
from tests.test_planning import specimen


def test_only_browser_network_change_on_local_site_interrupts_the_step():
    listeners = {}
    closed = []
    url = "http://127.0.0.1:8100/private/index.html"
    page = SimpleNamespace(on=listeners.__setitem__, set_default_timeout=lambda _: None)

    async def new_page():
        return page

    async def route(*args):
        pass

    async def close():
        closed.append(True)

    async def context(**kwargs):
        return SimpleNamespace(new_page=new_page, route=route, close=close)

    async def check():
        browser = SimpleNamespace(new_context=context)
        device = SimpleNamespace(width=320, height=568, touch=True)
        message = "net::ERR_NETWORK_CHANGED"
        async with play_page(browser, url, device) as obs:
            listeners["requestfailed"](
                SimpleNamespace(url="https://other.invalid/", failure=message)
            )
            listeners["requestfailed"](SimpleNamespace(url=url, failure="net::ERR_ABORTED"))
            listeners["response"](SimpleNamespace(url=url, status=404))
            listeners["console"](SimpleNamespace(type="error", text=message))
            assert "404" in obs.failures[0] and obs.failures[1] == message
        with pytest.raises(AppError, match="网络切换") as error:
            async with play_page(browser, url, device):
                listeners["requestfailed"](SimpleNamespace(url=url, failure=message))
        assert error.value.code == "browser_interrupted" and len(closed) == 2

    asyncio.run(check())


@pytest.mark.parametrize("value", [None, "", "abc", "nan", "inf"])
def test_delta_must_be_observable(value):
    probe = Probe(kind="delta", target="score", value="1")
    s = {"score": {"exists": True, "text": "0"}}
    assert not compare(probe, s, {"score": {"exists": True, "text": value}})[0]
    assert compare(probe, s, {"score": {"exists": True, "text": "1"}}) == (True, 1)


def test_trajectory_preserves_waypoints_and_boundaries():
    result = list(trajectory([(0, 0), (40, 0), (40, 60)], 1000))
    assert (400, 40, 0) in result and result[-1] == (1000, 40, 60)
    Action(op="wait", target="game", path=[], hold_ms=0, duration_ms=91500)
    with pytest.raises(ValidationError):
        Action(op="drag_tap", target="cat", path=["bed"], hold_ms=0, duration_ms=500)


@pytest.mark.parametrize(
    "duration, stall_ms, latency_ms, burst_ms",
    [
        (1500, 0, 0, 0),
        (1500, 180, 0, 0),
        (1500, 0, 75, 0),
        (1500, 0, 120, 0),
        (1500, 0, 0, 55),
        (300, 0, 0, 0),
        (300, 0, 15, 0),
        (7000, 0, 75, 0),
    ],
)
def test_busy_browser_preserves_drag_timing(monkeypatch, duration, stall_ms, latency_ms, burst_ms):
    # An acknowledgement after 85% of the path can arrive after the original end time.
    # Use a private clock for this driver only, leaving the asyncio event loop alone.
    now = 0.0
    coordinates = {"start": 0, "waypoint": 90, "end": 100}

    async def advance(seconds):
        nonlocal now
        now += seconds

    async def observe_anchors(page, ids):
        return {k: {"visible": True, "x": coordinates[k], "y": 0} for k in ids}

    async def contact(kind, x, y):
        if kind == "touchMove":
            delay = stall_ms if x == 85 and stall_ms else latency_ms
            if 88 <= x < 94:
                delay += burst_ms
            await advance(delay / 1000)

    async def wait(ms):
        await advance(ms / 1000)

    monkeypatch.setattr(replay, "time", SimpleNamespace(perf_counter=lambda: now))
    monkeypatch.setattr(replay, "asyncio", SimpleNamespace(sleep=advance))
    monkeypatch.setattr(replay, "observe", observe_anchors)
    driver = replay.Driver(SimpleNamespace(wait_for_timeout=wait), None)
    monkeypatch.setattr(driver, "contact", contact)
    path = ["end"] if duration == 300 and latency_ms else ["waypoint", "end"]
    action = Action(op="drag", target="start", path=path, hold_ms=120, duration_ms=duration)
    log = []
    asyncio.run(driver.perform(action, log))
    (gesture,) = log
    times = {x: ms for ms, x, y in gesture["points"]}
    if "waypoint" in path:
        assert 0 < times[90] < times[100]
    else:
        # Two 15 ms round trips do not fit in the last 25 ms before release.
        assert list(times)[-2:] == [83.33, 100]
        assert gesture["coalesced"] == 1 and gesture["schedule_shift_ms"] == 0
    assert len(times) == len(gesture["points"])
    if latency_ms:
        assert gesture["coalesced"] > 0
        assert duration <= gesture["move_ms"] <= duration + 2 * latency_ms
    else:
        if burst_ms:
            assert times[100] - times[91.67] == 125
        else:
            assert times[100] - times[90] == duration // 10
        assert gesture["elapsed_ms"] == duration + action.hold_ms + gesture["schedule_shift_ms"]
        assert bool(gesture["schedule_shift_ms"]) == bool(stall_ms or burst_ms)


JS = """const app=document.querySelector('#app');app.innerHTML='<canvas id="game"></canvas><b id="score">0</b><button id="coin">collect</button><button id="restart" hidden>restart</button>';
const score=document.getElementById('score'),restart=document.getElementById('restart');
document.querySelector('#coin').onclick=()=>{score.textContent=String(Number(score.textContent)+1);restart.hidden=false;};
restart.onclick=()=>{score.textContent='0';restart.hidden=true};"""


def scenario_flow(sessions, engine, ideas, settings, monkeypatch, broken=False):
    with sessions.begin() as db:
        (key,) = start_idea_batch(db, uuid4(), ideas[:1])
        task = db.get(Task, key)
        task.stage = "plan"
        task.admitted_at = datetime.now(UTC)

    async def fake_plan(ctx):
        spec = specimen()
        spec["performance"].update(first_frame_ms=10000, p95_frame_ms=150)
        return freeze(ctx, Blueprint.model_validate(spec))

    async def fake_code(self, messages):
        self.project.write("src/main.ts", JS.replace("+1)", "+2)") if broken else JS)
        return self.finish("fixture")

    monkeypatch.setattr(Editor, "run", fake_code)
    with checkpoints(engine, schema=None) as saver:
        worker = Worker(
            Workflow(Harness(sessions, settings, {**handlers(), "plan": fake_plan}), saver)
        )
        for _ in range(6 if broken else 4):
            assert asyncio.run(worker.once())
        assert not asyncio.run(worker.once())
    return key


def test_inconclusive_visual_keeps_evidence_and_blocks_advance(
    sessions, engine, ideas, tmp_path, monkeypatch
):
    settings = Settings(_env_file=None, data_root=tmp_path)
    key = scenario_flow(sessions, engine, ideas, settings, monkeypatch)
    with sessions() as db:
        task = db.get(Task, key)
        assert task.status == "needs_review" and task.stage == "test", task.reason
        report = db.scalar(select(Report))
        assert report.sealed_at and report.blockers[0]["kind"] == "review", report.blockers
        assert db.scalar(text("SELECT count(*) FROM passed_tests")) == 0
        records = list(db.scalars(select(Outcome)))
        assert len(records) == 12 and all(r.outcome == "pass" for r in records)
        verify_report(tmp_path, task.game_id, report, records)
    with TestClient(create_app(settings=settings, engine=engine)) as client:
        prefix = f"/api/tasks/{key}/reports"
        assert client.get(prefix).json()[0]["passed"] is False
        assert client.get(f"/api/tasks/{uuid4()}/reports/{report.id}").status_code == 404
        assert len(client.get(prefix + "/" + str(report.id)).json()) == 12
        url = f"{prefix}/{report.id}/play"
        trace = client.get(url + "/trace").json()
        assert trace["actual"]["actions"][0]["input"] == "touch"
        assert client.get(url + "/frame").content.startswith(b"\xff\xd8")
        frame = tmp_path / "games" / str(task.game_id) / "evidence" / str(report.id) / "play.jpg"
        frame.write_bytes(b"changed")
        assert client.get(url + "/frame").status_code == 409
        with pytest.raises(AppError):
            verify_report(tmp_path, task.game_id, report, records)


def test_same_failure_after_real_rebuild_stops_for_review(
    sessions, engine, ideas, tmp_path, monkeypatch
):
    settings = Settings(_env_file=None, data_root=tmp_path)
    key = scenario_flow(sessions, engine, ideas, settings, monkeypatch, broken=True)
    with sessions() as db:
        task = db.get(Task, key)
        assert task.status == "needs_review" and "无新进展" in task.reason, task.reason
        reports = list(db.scalars(select(Report)))
        assert len(reports) == 2 and reports[0].build_id != reports[1].build_id
        assert all(row.blockers[0]["case"] == "play" for row in reports)
        assert db.scalar(text("SELECT count(*) FROM passed_tests")) == 0
