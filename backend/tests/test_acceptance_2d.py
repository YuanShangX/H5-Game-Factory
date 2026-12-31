"""Read-only audit of actual A05 and A08–10 evidence, independent of game code."""

import json
import os
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select, text

from app.config import get_settings
from app.db.connection import build_engine, session_factory
from app.db.models import Build, BuildAsset, Plan
from app.db.models import TestResult as Result
from app.db.models import TestRun as Report
from app.harness.files import sha
from app.production.evidence import verify_report
from app.production.spec import FrozenPlan


@pytest.mark.skipif(not os.getenv("H5_AUDIT_FAULT"), reason="requires preserved fault evidence")
def test_captured_scoring_and_overlap_repair():
    root = Path(os.environ["H5_AUDIT_FAULT"])
    index = json.loads((root / "acceptance.json").read_text(encoding="utf8"))
    builds = []
    for key, score, overlap in [("before", "2", True), ("after", "1", False)]:
        folder = root / "games" / index["game"] / "evidence" / index[key]
        report = json.loads((folder / "report.json").read_bytes())
        builds.append(report["build_id"])
        assert bool(report["blockers"]) == overlap
        for name, digest in report["cases"].items():
            case_raw = (folder / (name + ".json")).read_bytes()
            assert sha(case_raw) == digest
            record = json.loads(case_raw)
            assert record["build_id"] == report["build_id"] and record["digest"] == report["digest"]
            actual = record["actual"]
            frame = actual["screenshot"]
            assert sha((folder / frame["file"]).read_bytes()) == frame["digest"]
            if name == "play":
                assert actual["before"]["rescued"]["text"] == "0"
                assert actual["after"]["rescued"]["text"] == score
            if name == "finish__compact":
                state = actual["after"]["restart"]
                assert state["visible"] != overlap and (state["hit"] == "calm") == overlap
            if not overlap:
                assert record["outcome"] == "pass"
        assert {"play", "finish__compact", "restart__compact"} <= report["cases"].keys()
    assert builds[0] != builds[1]


@pytest.mark.skipif(not os.getenv("H5_AUDIT_CATS"), reason="requires a sealed 2D production report")
def test_complete_cat_round_and_timed_scenarios():
    settings = get_settings()
    engine = build_engine(settings.sqlalchemy_url)
    try:
        with session_factory(engine)() as db:
            report = db.get(Report, UUID(os.environ["H5_AUDIT_CATS"]))
            assert report and report.scope in {"polish", "package"}
            assert (
                db.scalar(text("SELECT id FROM passed_tests WHERE id=:id"), {"id": report.id})
                == report.id
            )
            build = db.get(Build, report.build_id)
            plan = FrozenPlan.model_validate(db.get(Plan, build.plan_id).body)
            rows = list(db.scalars(select(Result).where(Result.test_run_id == report.id)))
            assets = set(
                db.scalars(select(BuildAsset.package_path).where(BuildAsset.build_id == build.id))
            )
        assert assets and report.observed_digest == build.digest
        manifest = verify_report(settings.data_root, build.game_id, report, rows)
        env = manifest["environment"]
        assert (
            env["offline"] and env["visual"]["outcome"] == "pass" and assets <= set(env["loaded"])
        )
        assert env["resource_bytes"] <= plan.performance.max_bytes
        assert {row.case_key for row in rows} == set(dict(plan.cases()))
        folder = settings.data_root / "games" / str(build.game_id) / "evidence" / str(report.id)

        def read(name):
            case = json.loads((folder / (name + ".json")).read_bytes())
            assert case["outcome"] == "pass" and all(c["ok"] for c in case["actual"]["checks"])
            return case["actual"]

        for i, device in enumerate(plan.devices):
            suffix = "__" + device.name if i else ""
            metrics = env["devices"][device.name]
            assert metrics["first_frame_ms"] <= plan.performance.first_frame_ms
            assert metrics["p95_frame_ms"] <= plan.performance.p95_frame_ms
            for name, count in [
                ("load", "0"),
                ("play", "1"),
                ("finish", "6"),
                ("restart", "0"),
                ("timeout", "1"),
            ]:
                actual = read(name + suffix)
                assert actual["after"]["rescued"]["text"] == count
                if name == "play":
                    assert actual["before"]["rescued"]["text"] == "0"
                    assert any(
                        len(a["points"]) > 3
                        and a["input"] == ("touch" if device.touch else "mouse")
                        for a in actual["actions"]
                    )
                if name == "timeout":
                    assert actual["after"]["patience"]["text"] == "0"
                    assert sum(a["elapsed_ms"] for a in actual["actions"]) >= 90000
                if name in ("finish", "timeout"):
                    assert actual["after"]["restart"]["exposed"]
            if device.touch:
                for item in ["calm", "wand", "can"]:
                    action = read("dual_" + item + suffix)
                    assert any(
                        a.get("secondary", {}).get("target") == item and len(a["points"]) > 3
                        for a in action["actions"]
                    )
                    assert action["after"]["rescued"]["text"] == "1"
    finally:
        engine.dispose()
