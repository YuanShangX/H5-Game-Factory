"""Fast archive invariants and a real browser round trip using only a small test fixture."""

import asyncio
import io
import json
import zipfile
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.db.models import Build, Game, Operation, Plan, Release, Requirement, Task
from app.db.models import TestRun as Report
from app.db.tasks import start_idea_batch
from app.errors import AppError
from app.harness.archive import ArchiveError, pack, read_archive, unpack, validate_names
from app.harness.context import Harness
from app.harness.files import manifest, sha
from app.harness.tools import Editor
from app.main import create_app
from app.production import handlers
from app.production.packaging import validate_output
from app.production.planning import freeze
from app.production.spec import Blueprint, FrozenPlan
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.worker import Worker
from tests.replay_delivery import read_downloads, replay_one
from tests.test_planning import specimen
from tests.test_trials import JS
from tests.verify_acceptance import verified, verify_replay


@pytest.fixture
def site(tmp_path):
    root = tmp_path / "site"
    (root / "assets").mkdir(parents=True)
    for name in ("index.html", "game.js", "game.css", "assets/cat.png"):
        (root / name).write_bytes(name.encode())
    return root, manifest(root)


def test_real_closed_pack_is_reproducible(site, tmp_path):
    folder, hashes = site
    a = pack(folder, hashes)
    assert pack(folder, hashes) == a
    path = tmp_path / "game.zip"
    path.write_bytes(a)
    assert read_archive(path, sha(a)) == a
    with pytest.raises(ArchiveError):
        read_archive(path, "0" * 64)
    target = tmp_path / "clean"
    assert unpack(a, target, hashes) == [] and manifest(target) == hashes
    with pytest.raises(FileExistsError):
        unpack(a, target, hashes)
    short = {k: v for k, v in hashes.items() if k != "assets/cat.png"}
    assert unpack(pack(folder, short), tmp_path / "missing", hashes) == ["assets/cat.png"]
    with pytest.raises(ArchiveError):
        unpack(a[:200], tmp_path / "broken", hashes)
    (folder / "game.js").write_bytes(b"altered")
    with pytest.raises(ArchiveError):
        pack(folder, hashes)


@pytest.mark.parametrize("name", ["assets/dotlesspng", "assets/catXwav", "assets/nested/png"])
def test_manifest_requires_a_literal_extension(site, name):
    _, hashes = site
    validate_names({**hashes, "assets/level-up_2.wav": sha(b"audio")})
    with pytest.raises(ArchiveError):
        validate_names({**hashes, name: sha(b"invalid")})


@pytest.mark.parametrize(
    "entry",
    [
        "../escape",
        ".env",
        "C:/tmp",
        "Index.html",
        "assets/../game.js",
        "assets\\cat.png",
        "tests/secret.ts",
        "game.js.map",
        "game.js",
        "symlink",
        "duplicate",
    ],
)
def test_reject_unexpected_archive_entries(site, tmp_path, entry):
    _, hashes = site
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        if entry == "duplicate":
            z.writestr("game.js", "game.js")
            with pytest.warns(UserWarning):
                z.writestr("game.js", "game.js")
        elif entry == "symlink":
            ref = zipfile.ZipInfo("game.js")
            ref.external_attr = 0o120777 << 16
            z.writestr(ref, "game.js")
        else:
            z.writestr(entry, "changed")
    with pytest.raises(ArchiveError):
        unpack(raw.getvalue(), tmp_path / "verify", hashes)
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize(
    "content",
    [
        "__GAME_TEST__",
        "/api/tasks",
        "H5_DB_PASSWORD",
        "private-test-value",
        "//# sourceMappingURL=dev.map",
    ],
)
def test_private_output_rejected(content):
    ctx = SimpleNamespace(settings=Settings(_env_file=None, llm_api_key="private-test-value"))
    with pytest.raises(AppError):
        validate_output(ctx, {"game.js": repr(content)})


def release_fixture(sessions, engine, ideas, tmp_path, monkeypatch):
    settings = Settings(_env_file=None, data_root=tmp_path)
    with sessions.begin() as db:
        (tid,) = start_idea_batch(db, uuid4(), ideas[:1])
        t = db.get(Task, tid)
        t.stage = "plan"
        t.phase = "polish"
        t.admitted_at = datetime.now(UTC)

    async def test_plan(ctx):
        return freeze(ctx, Blueprint.model_validate(specimen()))

    async def code(self, messages):
        self.project.write("src/main.ts", JS)
        return self.finish("test game")

    async def review(ctx, plan, trial):
        assert trial.media and not trial.blockers, trial.blockers
        trial.environment["visual"] = {"outcome": "pass", "observation": "test-only"}

    monkeypatch.setattr(Editor, "run", code)
    monkeypatch.setattr("app.production.testing.visual", review)
    with checkpoints(engine, schema=None) as saver:
        worker = Worker(
            Workflow(Harness(sessions, settings, {**handlers(), "plan": test_plan}), saver)
        )
        for stage in ["assets", "develop", "test", "package", "verify", "verify"]:
            assert asyncio.run(worker.once())
            with sessions() as db:
                t = db.get(Task, tid)
                assert t.stage == stage and t.status in {"queued", "delivered"}, (
                    t.stage,
                    t.status,
                    t.reason,
                )
                b = db.get(Build, t.candidate_build_id) if t.candidate_build_id else None
                if stage == "verify" and t.status == "queued":
                    with TestClient(create_app(settings=settings, engine=engine)) as api:
                        assert api.get("/api/releases").json()["items"] == []
                        assert api.get(f"/api/releases/{b.id}/download").status_code == 404
                        assert api.get(f"/api/tasks/{tid}/builds/{b.id}/preview").status_code == 404
        assert t.status == "delivered"
    return settings, t, b


def test_replay_requires_complete_unambiguous_downloads(tmp_path):
    index = tmp_path / "downloads.json"
    row = dict(
        build_id=str(uuid4()),
        filename="示例.zip",
        sha256="a" * 64,
        bytes=10,
        files=3,
        report=str(uuid4()),
    )
    second = {**row, "build_id": str(uuid4()), "report": str(uuid4()), "filename": "next.zip"}
    index.write_text(json.dumps({"downloads": [row, second]}))
    assert read_downloads(index) == [row, second]
    for contents, reason in [
        ([], "downloads"),
        ([{}], "build_id"),
        ([{**row, "bytes": True}], "bytes"),
        ([{**row, "filename": "../outside.zip"}], "filename"),
        ([{**row, "sha256": "invalid"}], "sha256"),
        ([row, row], "构建编号"),
        ([row, {**second, "filename": row["filename"]}], "文件名"),
        ([row, {**second, "report": row["report"]}], "报告编号"),
    ]:
        index.write_text(json.dumps({"downloads": contents}))
        with pytest.raises(ValueError, match=reason):
            read_downloads(index)
    index.write_bytes(b"{")
    with pytest.raises(ValueError, match="JSON"):
        read_downloads(index)


def test_replay_frozen_cases_without_new_task_or_release(
    sessions, engine, ideas, tmp_path, monkeypatch
):
    settings, task, build = release_fixture(sessions, engine, ideas, tmp_path, monkeypatch)
    delivery = tmp_path / "delivery"
    output = tmp_path / "independent"
    delivery.mkdir()
    output.mkdir()
    raw = read_archive(tmp_path / build.path, build.digest)
    archive = delivery / "金币.zip"

    def state():
        with sessions() as db:
            return (
                db.get(Task, task.id).event_seq,
                db.get(Release, build.id).test_run_id,
                *(
                    db.scalar(select(func.count()).select_from(table))
                    for table in (Task, Release, Operation, Report)
                ),
            )

    before = state()
    with sessions() as db:
        expected = db.get(Report, before[1]).environment["archive"]["files"]
        cases = dict(FrozenPlan.model_validate(db.get(Plan, build.plan_id).body).cases())
    item = dict(
        build_id=str(build.id),
        filename=archive.name,
        sha256=build.digest,
        bytes=len(raw),
        files=len(expected),
        report=str(before[1]),
    )

    def run(row):
        return asyncio.run(replay_one(sessions, settings, delivery, output, row))

    archive.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(ArchiveError, match="SHA-256"):
        run(item)
    archive.write_bytes(raw)
    with pytest.raises(ValueError, match="报告编号"):
        run({**item, "report": str(uuid4())})
    assert not list(output.iterdir())

    result = run(item)
    assert result["cases"] == 12 and result["zip_sha256"] == build.digest
    folder = output / item["build_id"]
    record = json.loads(verified(folder, "replay.json", result["replay_sha256"]))
    assert record["plan_id"] == str(build.plan_id) and record["visual_review_run"] is False
    verify_replay(folder, item, record, cases)
    with pytest.raises(ValueError, match="复跑用例"):
        verify_replay(folder, item, record, {k: v for k, v in cases.items() if k != "play"})
    with pytest.raises(ValueError, match="play 的 actions"):
        verify_replay(folder, item, record, {**cases, "play": {**cases["play"], "actions": []}})
    (folder / "play.jpg").write_bytes(b"altered")
    with pytest.raises(ValueError, match="play.jpg"):
        verify_replay(folder, item, record, cases)
    (folder / "replay.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="replay.json"):
        verified(folder, "replay.json", result["replay_sha256"])
    assert read_archive(tmp_path / build.path, build.digest) == archive.read_bytes() == raw
    assert state() == before


def test_pack_verify_release_play_continue(sessions, engine, ideas, tmp_path, monkeypatch):
    settings, t, b = release_fixture(sessions, engine, ideas, tmp_path, monkeypatch)
    with sessions() as db:
        r = db.get(Release, b.id)
        game = db.get(Game, t.game_id)
        assert game.accepted_build_id == game.playable_build_id == b.id
        reports = list(db.scalars(select(Report).order_by(Report.sealed_at)))
        assert [x.scope for x in reports] == ["polish", "package"]
        assert reports[0].id == b.source_test_run_id != r.test_run_id == reports[1].id
        assert reports[1].environment["archive"]["fresh"]
    with TestClient(create_app(settings=settings, engine=engine)) as api:
        path = f"/api/tasks/{t.id}/reports"
        assert len(api.get(path).json()) == 2
        for report in reports:
            (item,) = api.get(path, params={"run_id": str(report.run_id)}).json()
            assert item["id"] == str(report.id) and item["run_id"] == str(report.run_id)
        assert api.get(path, params={"run_id": str(b.run_id)}).json() == []
        assert api.get(f"/api/tasks/{uuid4()}/reports?run_id={reports[0].run_id}").json() == []
        listing = api.get("/api/releases?latest=true")
        assert listing.status_code == 200, listing.text
        row = listing.json()["items"][0]
        assert row["id"] == str(b.id) and row["local_opens"] == 0
        library = f"/api/releases/{b.id}"
        base = f"/api/tasks/{t.id}/builds/{b.id}"
        raw = api.get(library + "/download")
        assert sha(raw.content) == b.digest and raw.headers["x-content-sha256"] == b.digest
        assert api.get(base + "/details").json()["diff"]
        play = {"request_id": str(uuid4())}
        url = api.post(library + "/play", json=play).json()["url"]
        assert api.post(library + "/play", json=play).json()["url"] == url
        assert api.get(base + "/preview").json()["url"] == url
        cached = tmp_path / "games" / str(t.game_id) / "cache" / str(b.id) / b.digest / "game.js"
        original = cached.read_bytes()
        cached.write_bytes(b"altered")
        assert api.get(base + "/preview").status_code == 200
        assert (
            cached.read_bytes() == original
            and len(list(cached.parent.parent.glob("invalid-*"))) == 1
        )
        assert api.get("/api/releases").json()["items"][0]["local_opens"] == 1
        params = {
            "batch_id": str(uuid4()),
            "instruction": "调整操作提示",
            "locked": ["计分不可改动"],
            "mode": "staged",
            "gates": ["plan"],
        }
        reply = api.post(base + "/continue", json=params)
        assert reply.status_code == 200, reply.text
        assert api.post(base + "/continue", json=params).json() == reply.json()
        assert (
            api.post(base + "/continue", json={**params, "instruction": "不同指令"}).status_code
            == 409
        )
        assert (
            api.post(base + "/continue", json={**params, "batch_id": str(uuid4())}).status_code
            == 409
        )
        with sessions() as db:
            task = db.get(Task, UUID(reply.json()["id"]))
            assert (
                task.game_id == game.id
                and task.stage == "plan"
                and task.phase == "polish"
                and task.admitted_at
            )
            req = db.get(Requirement, (task.id, 1))
            assert req.base_build_id == b.id and req.constraints_json == params["locked"]
            assert db.get(Game, game.id).accepted_build_id == b.id
        archive = tmp_path / b.path
        archive.write_bytes(b"bad")
        assert api.get(library + "/download").status_code == 409
        assert api.get(base + "/preview").status_code == 409
        archive.write_bytes(raw.content)
        (tmp_path / reports[1].report_path).write_bytes(b"changed")
        assert api.get(library + "/download").status_code == 409
