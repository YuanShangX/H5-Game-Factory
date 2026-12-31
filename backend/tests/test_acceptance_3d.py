"""Audit real city evidence offline and corrupt only private test copies."""

import json
import math
import os
import shutil
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.db.connection import build_engine, session_factory
from app.db.models import Build, Game, Plan, Release, Task
from app.db.models import TestResult as Result
from app.db.models import TestRun as Report
from app.errors import AppError
from app.harness.files import fingerprint, sha
from app.main import create_app
from app.production.evidence import verify_report
from app.production.releases import load_product
from app.production.spec import FrozenPlan


@pytest.mark.skipif(not os.getenv("H5_AUDIT_3D"), reason="opt-in real 3D archive audit")
def test_fixed_scene_trace_and_package(tmp_path):
    settings = get_settings()
    root = settings.data_root
    engine = build_engine(settings.sqlalchemy_url)
    try:
        sessions = session_factory(engine)
        product = load_product(sessions, root, UUID(os.environ["H5_AUDIT_3D"]))
        release = product.build
        with sessions() as db:
            task = db.get(Task, release.task_id)
            assert (
                task.status == "delivered"
                and db.get(Game, release.game_id).accepted_build_id == release.id
            )
            plan = FrozenPlan.model_validate(db.get(Plan, release.plan_id).body)
            assert plan.attraction.particles and plan.engine == "three"
            baseline = db.get(Build, plan.motion_base)
            preview = db.get(Build, release.source_preview_id)
            assert baseline.version_no == 3 and baseline.game_id == release.game_id
            assert preview.git_commit == release.git_commit != baseline.git_commit
            assert (
                "three-license.txt" in product.files
                and fingerprint(product.files) == preview.digest
            )
            assert len([n for n in product.files if n.endswith(".wav")]) == 4
            # The route through the origin includes the shop, even though it
            # stays outside the attraction range of a mass-10 hole.
            assert 3.2 + 0.045 * 8 < math.hypot(3.4, 1.55) < 3 + 0.35 * 10
            for tested, rid in [
                (preview, release.source_test_run_id),
                (release, db.get(Release, release.id).test_run_id),
            ]:
                report = db.get(Report, rid)
                rows = list(db.scalars(select(Result).where(Result.test_run_id == rid)))
                assert len(rows) == len(list(plan.cases())) == 24
                assert not report.blockers and all(r.outcome == "pass" for r in rows)
                env = verify_report(root, release.game_id, report, rows)["environment"]
                assert (
                    report.observed_digest == tested.digest
                    and env["resource_bytes"] <= plan.performance.max_bytes
                )
                assert env["visual"]["outcome"] == "pass" and len(env["visual"]["frames"]) == 8
                assert all(
                    m["webgl2"]["depth_draws"] > 0
                    and m["webgl2"]["triangles"] > 0
                    and not m["webgl2"]["lost"]
                    and m["active_samples"] >= 10
                    and m["active_p95_ms"] <= plan.performance.p95_frame_ms
                    and m["first_frame_ms"] <= plan.performance.first_frame_ms
                    for m in env["devices"].values()
                )
                assert env["comparison"]["version"] == 3
                assert not env["comparison"]["state_mismatch_ms"]
                assert env["motion"]["peak_particles"] > 0 and not env["motion"]["final_particles"]
                assert env["motion"]["camera_shift"] > 8
                folder = root / "games" / str(release.game_id) / "evidence" / str(report.id)
                actual, old = [
                    json.loads((folder / file).read_bytes())
                    for file in ("motion.json", "baseline.json")
                ]
                assert (
                    actual["inputs"] == old["inputs"]
                    and actual["path"] == old["path"]
                    and actual["frame_times"] == old["frame_times"]
                )
                assert len(actual["samples"]) > 70 and actual["inputs"][-1]["ms"] == 1880
                for a, b in zip(actual["samples"], old["samples"], strict=True):
                    for field in ("ms", "mass", "seed", "launched", "absorbed"):
                        assert a[field] == b[field]
                    assert (
                        a["seed"] == 271828
                        and abs(a["speed"] - b["speed"]) <= plan.attraction.speed_tolerance
                    )
                    for k, body in a["bodies"].items():
                        assert body["state"] == b["bodies"][k]["state"]
                        assert (
                            math.dist(body["xyz"], b["bodies"][k]["xyz"])
                            <= plan.attraction.position_tolerance
                        )
                assert actual["samples"][-1]["speed"] == 62 and actual["samples"][-1]["mass"] == 19
                assert actual["samples"][-1]["launched"] == 6
                for row in rows:
                    payload = json.loads((root / row.evidence_path).read_bytes())["actual"]
                    if row.case_key in {"play", "play__compact"}:
                        assert len(payload["repeat_runs"]) == 2 and all(
                            not r["failures"] for r in payload["repeat_runs"]
                        )
                    if row.case_key.startswith("early_center_release"):
                        assert payload["after"]["score"]["text"] == "340"
                    if row.case_key.startswith("free_route_three_stars"):
                        assert payload["after"]["destruction"]["text"] == "100"
        assert any(k.startswith("motion-pull_") for k in env["visual"]["frames"])
        copied = tmp_path / folder.relative_to(root)
        shutil.copytree(folder, copied)
        verify_report(tmp_path, release.game_id, report, rows)
        for name in [
            "baseline.json",
            "motion.json",
            "motion-pull_15.png",
            "baseline-flight_700.png",
        ]:
            f = copied / name
            data = f.read_bytes()
            f.write_bytes(data[:-1])
            with pytest.raises(AppError, match="摘要"):
                verify_report(tmp_path, release.game_id, report, rows)
            f.write_bytes(data)
        with TestClient(create_app(settings=settings, engine=engine)) as api:
            prefix = f"/api/tasks/{task.id}/reports/{report.id}/spatial"
            assert api.get(prefix + "/motion/trace").json() == actual
            assert (
                sha(api.get(prefix + "/motion/pull_15").content)
                == actual["frames"]["pull_15"]["digest"]
            )
            assert api.get(prefix + "/baseline/alternate").content.startswith(b"\x89PNG")
            assert api.get(prefix + "/motion/no-such-frame").status_code == 404
            assert (
                api.get(prefix.replace(str(task.id), str(uuid4())) + "/motion/trace").status_code
                == 404
            )
    finally:
        engine.dispose()
