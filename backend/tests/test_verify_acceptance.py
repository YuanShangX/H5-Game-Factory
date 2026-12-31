"""Exercise the standalone, read-only checks without needing a production workspace."""

import json

import pytest

from tests.regression import collected_names, read_junit, verify_regression
from tests.verify_acceptance import (
    by_build,
    digest,
    verified,
    verify_case,
    verify_checks,
    verify_environment,
    verify_input,
    verify_motion,
)

COLLECTION = b"tests/test_game.py::TestScene::test_play[x::y]\r\ntests/test_game.py::test_live\r\n"
JUNIT = b"""<testsuites>
<testsuite tests="2" errors="0" failures="0" skipped="1" time="1.25" timestamp="2026-12-29T10:00:00">
  <testcase classname="tests.test_game.TestScene" name="test_play[x::y]"/>
  <testcase classname="tests.test_game" name="test_live"><skipped message="opt-in"/></testcase>
</testsuite></testsuites>"""


def test_regression_replay_does_not_inflate_counts():
    summary, passed = read_junit(JUNIT, "main.xml")
    assert passed == {"tests.test_game.TestScene.test_play[x::y]"}
    assert summary["skipped_reasons"] == {"tests.test_game.test_live": "opt-in"}
    snapshot = {
        "regression": {"path": "main.xml", **summary},
        "additional_runs": [{"path": "again.xml", **summary}],
        "additional_unique_checks": [],
        "passed_distinct_tests": 1,
    }
    assert verify_regression(snapshot, COLLECTION, lambda _: JUNIT) == (1, 1)
    with pytest.raises(ValueError, match="test_missing"):
        verify_regression(
            snapshot, COLLECTION.replace(b"test_live", b"test_missing"), lambda _: JUNIT
        )
    snapshot["regression"]["skipped_reasons"] = {}
    with pytest.raises(ValueError, match="skipped_reasons"):
        verify_regression(snapshot, COLLECTION, lambda _: JUNIT)


def test_extra_run_cannot_mask_missing_case_in_primary_report():
    short = JUNIT.replace(b'tests="2"', b'tests="1"').replace(b'skipped="1"', b'skipped="0"')
    short = b"\n".join(line for line in short.splitlines() if b"test_live" not in line)
    snapshot = {
        "regression": {"path": "main.xml", **read_junit(short, "main.xml")[0]},
        "additional_runs": [{"path": "again.xml", **read_junit(JUNIT, "again.xml")[0]}],
        "additional_unique_checks": [],
        "passed_distinct_tests": 1,
    }

    def report(record):
        return short if record["path"] == "main.xml" else JUNIT

    with pytest.raises(ValueError, match="主报告.*test_live"):
        verify_regression(snapshot, COLLECTION, report)
    with pytest.raises(ValueError, match="清单外.*test_live"):
        verify_regression(snapshot, COLLECTION.splitlines()[0], report)


@pytest.mark.parametrize(
    "document",
    [
        JUNIT[:-5],
        JUNIT.replace(b'tests="2"', b'tests="3"'),
        JUNIT.replace(b'<skipped message="opt-in"/>', b"<failure/>"),
        JUNIT.replace(b'<skipped message="opt-in"/>', b"<error/>"),
        JUNIT.replace(b'.TestScene" name="test_play[x::y]', b'" name="test_live'),
    ],
)
def test_regression_rejects_incomplete_or_failed_report(document):
    with pytest.raises(ValueError, match="report.xml"):
        read_junit(document, "report.xml")


def test_duplicate_and_missing_evidence_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="重复"):
        collected_names(COLLECTION * 2)
    with pytest.raises(ValueError, match="正式包"):
        by_build([{"build_id": "one"}] * 2, {"one"}, "正式包")
    with pytest.raises(ValueError, match="play"):
        verify_checks({"failures": [], "checks": []}, "play")
    with pytest.raises(ValueError, match="outside"):
        verified(tmp_path, "../outside", digest(b""))


def test_replay_has_independent_measurements_and_the_original_budgets():
    source = {
        "filename": "example.zip",
        "engine": "three",
        "extracted_bytes": 1024,
        "limits": {"max_bytes": 2048, "first_frame_ms": 500, "p95_frame_ms": 40},
        "loaded_assets": 1,
        "measurements": {"phone": {"first_frame_ms": 110}},
    }
    device = {
        "first_frame_ms": 140,
        "p95_frame_ms": 18,
        "samples": 70,
        "active_samples": 48,
        "active_p95_ms": 40,
        "webgl2": {"depth_draws": 2, "triangles": 25, "lost": False},
    }
    files = {"index.html", "assets/icon.png"}
    env = {
        "devices": {"phone": device},
        "offline": True,
        "loaded": list(files),
        "resource_bytes": 1024,
        "browser": "Chromium",
    }
    verify_environment(env, source, files, sealed=False)
    with pytest.raises(ValueError, match="封存实测值"):
        verify_environment(env, source, files, sealed=True)
    with pytest.raises(ValueError, match="素材加载"):
        verify_environment({**env, "loaded": ["index.html"]}, source, files, sealed=False)
    device["active_p95_ms"] = 40.1
    with pytest.raises(ValueError, match="操作帧间隔"):
        verify_environment(env, source, files, sealed=False)
    device["webgl2"]["lost"] = True
    with pytest.raises(ValueError, match="WebGL 2"):
        verify_environment(env, source, files, sealed=False)


def test_input_requires_actual_times_in_view_and_a_recorded_second_finger():
    device = {"touch": True, "width": 320, "height": 568}
    drag = {
        "op": "drag_tap",
        "path": ["button", "finish"],
        "input": "touch",
        "points": [[0, 40, 100], [180, 80, 100], [375, 110, 100]],
        "secondary": {"target": "button", "point": [20, 15], "time_ms": 155},
        "duration_ms": 200,
        "hold_ms": 100,
        "move_ms": 220,
        "elapsed_ms": 390,
        "schedule_shift_ms": 20,
    }
    verify_input(drag, device, "play")
    for change, reason in [
        ({"points": [[0, 40, 100], [390, 80, 100], [375, 110, 100]]}, "采样时间"),
        ({"points": [[0, 40, 100], [375, 320, 100]]}, "输入坐标"),
        ({"points": [[0, 40, 100], [299, 80, 100]]}, "拖动时长"),
        ({"points": [[0, 40, 100]]}, "拖动采样"),
        ({"move_ms": 210}, "移动耗时"),
        ({"secondary": {**drag["secondary"], "time_ms": 250}}, "副指点按"),
        ({"secondary": {**drag["secondary"], "target": "other"}}, "副指点按"),
    ]:
        with pytest.raises(ValueError, match=reason):
            verify_input({**drag, **change}, device, "play")
    del drag["secondary"]
    with pytest.raises(ValueError, match="副指记录"):
        verify_input(drag, device, "play")
    wait = {"op": "wait", "input": "touch", "duration_ms": 90000, "elapsed_ms": 90001, "points": []}
    verify_input(wait, device, "expiry")
    with pytest.raises(ValueError, match="等待记录"):
        verify_input({**wait, "elapsed_ms": 89999}, device, "expiry")


def test_motion_repeats_must_cover_drag_and_finish_on_the_same_device(tmp_path):
    device = {"name": "compact", "touch": True, "width": 320, "height": 568}
    env = {"devices": {"compact": device}, "motion": {"seed": 51}}
    drag = {"op": "drag", "path": ["end"], "duration_ms": 50, "hold_ms": 0}
    score, finish = {"target": "score"}, {"target": "restart"}
    scenarios = {
        "play__compact": {"device": device, "key": "play", "actions": [drag], "checks": [score]},
        "finish__compact": {"device": device, "key": "finish", "checks": [finish]},
    }
    data = {
        "checks": [{**score, "ok": True}],
        "failures": [],
        "actions": [
            {**drag, "input": "touch", "points": [[0, 1, 2], [52, 7, 8]], "elapsed_ms": 55}
        ],
    }
    repeat = {**data, "checks": data["checks"] + [{**finish, "ok": True}], "motion": {"seed": 51}}
    frame = {"file": "play__compact.jpg", "digest": digest(b"frame"), "case": "play__compact"}
    (tmp_path / frame["file"]).write_bytes(b"frame")

    def check(repeats):
        actual = {**data, "repeat_runs": repeats, "screenshot": frame}
        result = {"actual": actual, "outcome": "pass"}
        verify_case(tmp_path, frame["case"], scenarios, result, env)

    check([repeat, repeat])
    with pytest.raises(ValueError, match="重复试玩"):
        check([repeat])
    with pytest.raises(ValueError, match="checks"):
        check([repeat, {**repeat, "checks": data["checks"]}])
    with pytest.raises(ValueError, match="种子"):
        check([{**repeat, "motion": {"seed": 52}}, repeat])


def _motion_copy(tmp_path):
    env = {
        "comparison": {
            "baseline": "prior",
            "state_mismatch_ms": [],
            "max_position_error": 0.05,
            "position_tolerance": 0.05,
            "max_speed_error": 0,
            "speed_tolerance": 0.03,
        }
    }
    for version, kind, build in [(1, "baseline", "prior"), (2, "motion", "actual")]:
        image = tmp_path / f"{kind}-pull.png"
        image.write_bytes(kind.encode())
        path = tmp_path / f"{kind}.json"
        trace = {
            "build_id": build,
            "version": version,
            "digest": digest(build.encode()),
            "frames": {"pull": {"file": image.name, "digest": digest(image.read_bytes())}},
            "inputs": [{"ms": 4}],
            "samples": [{"ms": 6}],
            "path": [[0, 1]],
            "frame_times": [6],
        }
        path.write_bytes(json.dumps(trace).encode())
        env[kind] = {
            **trace,
            "samples": 1,
            "inputs": 1,
            "file": path.name,
            "trace_digest": digest(path.read_bytes()),
        }
    return {"environment": env, "build_id": "actual", "digest": digest(b"actual")}


def test_both_motion_traces_and_all_frames_are_bound(tmp_path):
    report = _motion_copy(tmp_path)
    verify_motion(tmp_path, report)
    for path in tmp_path.iterdir():
        original = path.read_bytes()
        path.write_bytes(original[:-1])
        with pytest.raises(ValueError, match=path.name):
            verify_motion(tmp_path, report)
        path.write_bytes(original)
    verify_motion(tmp_path, report)
    with pytest.raises(ValueError, match="build_id"):
        verify_motion(tmp_path, {**report, "build_id": "other"})
    report["environment"]["comparison"]["max_position_error"] = 0.051
    with pytest.raises(ValueError, match="position"):
        verify_motion(tmp_path, report)
