"""Verify a local acceptance snapshot. No database credentials, model calls or writes."""

import argparse
import hashlib
import io
import json
import sys
import zipfile
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from uuid import UUID

from tests.regression import verify_regression

ROOT = Path(__file__).resolve().parents[2]
CORE = ("load", "play", "finish", "restart")


def require(ok, context):
    if not ok:
        raise ValueError(f"验收记录不一致，{context}")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verified(root, name, expected, size=None):
    require(not Path(name).anchor and ".." not in Path(name).parts, name)
    file = (root / name).resolve(strict=True)
    require(file.is_relative_to(root) and file.is_file(), name)
    raw = file.read_bytes()
    require((size is None or len(raw) == size) and digest(raw) == expected, name)
    return raw


def verify_motion(folder, report):
    env = report["environment"]
    traces = {}
    for kind in ("motion", "baseline"):
        if kind not in env:
            continue
        record = env[kind]
        filename = kind + ".json"
        require(record["file"] == filename, filename)
        trace = json.loads(verified(folder, filename, record["trace_digest"]))
        for field in ("build_id", "digest", "frames", "version"):
            require(trace[field] == record[field], f"{filename} 的 {field}")
        for field in ("inputs", "samples"):
            require(len(trace[field]) == record[field] > 0, f"{filename} 的 {field}")
        require(bool(trace["frames"]), filename)
        for frame in trace["frames"].values():
            verified(folder, frame["file"], frame["digest"])
        traces[kind] = trace
    if "motion" in traces:
        for field in ("build_id", "digest"):
            require(traces["motion"][field] == report[field], f"motion.json 的 {field}")
    if "baseline" in traces or "comparison" in env:
        require(set(traces) == {"baseline", "motion"} and "comparison" in env, "三维对照记录")
        comparison = env["comparison"]
        require(comparison["baseline"] == traces["baseline"]["build_id"], "三维基线版本")
        for field in ("inputs", "path", "frame_times"):
            require(traces["baseline"][field] == traces["motion"][field], f"三维重放的 {field}")
        require(not comparison["state_mismatch_ms"], "三维状态偏差")
        for field in ("position", "speed"):
            require(comparison[f"max_{field}_error"] <= comparison[f"{field}_tolerance"], field)


def verify_static(directory, source, scenarios):
    cases = frames = 0
    for trial in source["static_http"]:
        name = trial["evidence"]
        test = json.loads(verified(directory, name, trial["digest"]))
        folder = (directory / name).resolve().parent
        require(test["device"] == trial["device"] and test["browser"] == trial["browser"], name)
        require(test["fits"] and not test["failures"] and not test["blocked"], name)
        require(tuple(test["cases"]) == tuple(trial["cases"]) == CORE, name)
        for case, result in test["cases"].items():
            # The deployment uses extra viewports, but the same core actions and checks.
            expected = {**scenarios[case], "device": test["device"]}
            verify_interaction(f"{name} 的 {case}", expected, result)
        require(len(test["frames"]) == 2, name)
        for filename, expected in test["frames"].items():
            verified(folder, filename, expected)
        cases += len(test["cases"])
        frames += len(test["frames"])
    return cases, frames


def verify_checks(actual, label):
    require(
        not actual["failures"] and actual["checks"] and all(c["ok"] for c in actual["checks"]),
        label,
    )


def verify_environment(env, source, files, *, sealed):
    name, limits = source["filename"], source["limits"]
    require(env["offline"] and env["browser"], f"{name} 的试玩环境")
    require(
        env["resource_bytes"] == source["extracted_bytes"] <= limits["max_bytes"],
        f"{name} 的资源体积",
    )
    assets = {f for f in files if f.startswith("assets/")}
    require(
        assets <= set(env["loaded"]) and len(assets) == source["loaded_assets"],
        f"{name} 的素材加载",
    )
    require(set(env["devices"]) == set(source["measurements"]), f"{name} 的测试设备")
    for device, m in env["devices"].items():
        label = f"{name} 在 {device} 上"
        if sealed:
            expected = source["measurements"][device]
            require(all(m[k] == v for k, v in expected.items()), f"{label}的封存实测值")
        require(m["samples"] >= 10, f"{label}的帧样本数量")
        for metric in ("first_frame_ms", "p95_frame_ms"):
            require(0 < m[metric] <= limits[metric], f"{label}的 {metric}")
        if source["engine"] == "three":
            gpu = m["webgl2"]
            require(
                gpu["depth_draws"] > 0 and gpu["triangles"] > 0 and not gpu["lost"],
                f"{label}的 WebGL 2 绘制",
            )
            require(
                m["active_samples"] >= 10 and 0 < m["active_p95_ms"] <= limits["p95_frame_ms"],
                f"{label}的操作帧间隔",
            )


def verify_input(action, device, label):
    require(action["input"] == ("touch" if device["touch"] else "mouse"), f"{label} 的输入方式")
    elapsed, points, op = action["elapsed_ms"], action["points"], action["op"]
    require(type(elapsed) is int and elapsed >= 0, f"{label} 的操作耗时")
    require(("secondary" in action) == (op == "drag_tap"), f"{label} 的副指记录")
    if op == "wait":
        require(points == [] and elapsed >= action["duration_ms"], f"{label} 的等待记录")
        return
    require(points and points[0][0] == 0, f"{label} 的起点")
    previous = 0
    for ms, x, y in points:
        require(type(ms) is int and previous <= ms <= elapsed, f"{label} 的采样时间")
        require(0 <= x < device["width"] and 0 <= y < device["height"], f"{label} 的输入坐标")
        previous = ms
    require(elapsed >= action["hold_ms"], f"{label} 的按住时间")
    if op == "tap":
        require(len(points) == 1, f"{label} 的点按记录")
        return
    require(op in {"drag", "drag_tap"}, f"{label} 的动作类型")
    waypoints = len(action["path"]) - int(op == "drag_tap")
    require(len(points) > waypoints > 0, f"{label} 的拖动采样")
    # The first releases predate move_ms. Their final timestamp still includes the hold.
    require(previous >= action["hold_ms"] + action["duration_ms"], f"{label} 的拖动时长")
    if "move_ms" in action:
        require(
            action["duration_ms"] + action.get("schedule_shift_ms", 0)
            <= action["move_ms"]
            <= elapsed,
            f"{label} 的移动耗时",
        )
    if op == "drag_tap":
        second = action["secondary"]
        x, y = second["point"]
        require(
            device["touch"]
            and second["target"] == action["path"][0]
            and action["hold_ms"] <= second["time_ms"] <= points[1][0]
            and 0 <= x < device["width"]
            and 0 <= y < device["height"],
            f"{label} 的副指点按",
        )


def verify_interaction(case, expected, actual):
    device = expected["device"]
    verify_checks(actual, case)
    for field in ("actions", "checks"):
        planned = expected[field]
        recorded = actual[field]
        require(len(planned) == len(recorded), f"{case} 的 {field} 数量")
        for step, log in zip(planned, recorded, strict=True):
            require(all(log[k] == v for k, v in step.items()), f"{case} 的 {field}")
    for index, action in enumerate(actual["actions"], 1):
        verify_input(action, device, f"{case} 第 {index} 个动作")


def verify_case(folder, case, scenarios, result, env):
    require(result["outcome"] == "pass", case)
    expected, actual = scenarios[case], result["actual"]
    device = expected["device"]
    measured = env["devices"][device["name"]]
    require(all(measured[k] == v for k, v in device.items()), f"{case} 的设备")
    verify_interaction(case, expected, actual)
    if "motion" in env and device["touch"] and expected["key"] == "play":
        repeats = actual.get("repeat_runs", [])
        require(len(repeats) == 2, f"{case} 的三维触屏重复试玩")
        finish = scenarios["finish" + case.removeprefix("play")]
        replay = {**expected, "checks": expected["checks"] + finish["checks"]}
        for index, repeat in enumerate(repeats, 1):
            verify_interaction(f"{case} 第 {index} 次重复", replay, repeat)
            require(repeat["motion"]["seed"] == env["motion"]["seed"], f"{case} 的重复试玩种子")
    frame = actual["screenshot"]
    require(frame["case"] == case and frame["file"] == case + ".jpg", case)
    verified(folder, frame["file"], frame["digest"])


def verify_replay(folder, item, record, expected_cases, *, motion=False, baseline=None):
    name = item["filename"]
    require(record["scope"] == "independent_replay" and not record["visual_review_run"], name)
    require(record["build_id"] == item["build_id"] and record["digest"] == item["sha256"], name)
    require(record["original_report"] == item["report"], f"{name} 的原报告编号")
    if blockers := record["blockers"]:
        first = blockers[0]
        raise ValueError(
            f"{name} 复跑有 {len(blockers)} 个阻断项。{first['case']}，{first['reason']}。"
            f"详见 {folder.name}/replay.json"
        )
    require(expected_cases and set(record["results"]) == set(expected_cases), f"{name} 的复跑用例")
    env = record["environment"]
    require(env["offline"], f"{name} 的复跑环境")
    for case, result in record["results"].items():
        verify_case(folder, case, expected_cases, result, env)
    require(("motion" in env) == motion, f"{name} 的复跑轨迹")
    require(env.get("comparison", {}).get("baseline") == baseline, f"{name} 的对照版本")
    verify_motion(folder, record)


def verify_product(root, directory, item, source, rebuilt, replay=None):
    name, key, checksum = item["filename"], item["build_id"], item["sha256"]
    for field in (
        "task_id",
        "build_id",
        "report",
        "filename",
        "sha256",
        "git_commit",
        "cases",
        "engine",
        "bytes",
        "files",
        "visual_frames",
    ):
        require(item[field] == source[field], f"{name} 的 {field}")
    require(item["report_path"] == "data/" + source["report_path"], f"{name} 的报告路径")
    require(item["report_sha256"] == source["report_digest"], f"{name} 的报告摘要")
    paths = [
        (directory / t["evidence"]).relative_to(root).as_posix() for t in source["static_http"]
    ]
    require(item["static_http"] == paths, f"{name} 的独立站点记录")
    require(
        rebuilt["commit"] == source["git_commit"] and rebuilt["tree"] == source["git_tree"],
        f"{name} 的源码",
    )
    require(
        rebuilt["sha256"] == checksum and rebuilt["bytes"] == item["bytes"], f"{name} 的重建记录"
    )
    raw = verified(root / "交付", name, checksum, item["bytes"])
    verified(root / "data", source["archive_path"], checksum, item["bytes"])
    report = json.loads(verified(root, item["report_path"], item["report_sha256"]))
    evidence = (root / item["report_path"]).resolve().parent
    env = report["environment"]
    require(report["build_id"] == key and report["id"] == item["report"], name)
    require(report["scope"] == "package" and not report["blockers"], name)
    package = env["archive"]
    require(report["digest"] == package["sha256"] == checksum, name)
    require(package["fresh"] and not package["missing"] and package["bytes"] == len(raw), name)
    require(package["startup"]["ok"] and not package["startup"]["errors"], name)
    require(package["source_preview_id"] == source["preview"], f"{name} 的来源预览")
    require(package["source_test_run_id"] == source["preview_report"], f"{name} 的精修报告")
    require(env["visual"]["outcome"] == "pass" and not env["visual"]["issues"], name)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        files = {f.filename: digest(archive.read(f)) for f in archive.infolist()}
        require(len(files) == len(archive.infolist()) == item["files"], name)
        require(files == package["files"] == rebuilt["manifest"] and "index.html" in files, name)
        require(
            sum(f.file_size for f in archive.infolist())
            == env["resource_bytes"]
            == source["extracted_bytes"],
            name,
        )
    verify_environment(env, source, files, sealed=True)
    require(len(report["cases"]) == item["cases"] > 0, name)
    require(set(CORE).issubset(report["cases"]), f"{name} 的首局用例")
    scenarios, results = {}, {}
    for case, expected in report["cases"].items():
        result = json.loads(verified(evidence, case + ".json", expected))
        require(result["case"] == case and result["build_id"] == key, case)
        require(result["digest"] == checksum, case)
        scenarios[case] = result["expected"]
        results[case] = result
    for case, result in results.items():
        verify_case(evidence, case, scenarios, result, env)
    require(len(env["frames"]) == item["visual_frames"] > 0, name)
    require([f["case"] for f in env["frames"]] == env["visual"]["frames"], f"{name} 的视觉帧")
    for frame in env["frames"]:
        verified(evidence, frame["file"], frame["digest"])
    verify_motion(evidence, report)
    if replay:
        folder, result = replay
        require(result["filename"] == name and result["zip_sha256"] == checksum, f"{name} 的复跑包")
        require(result["cases"] == item["cases"], f"{name} 的复跑数量")
        record = json.loads(verified(folder, "replay.json", result["replay_sha256"]))
        verify_environment(record["environment"], source, files, sealed=False)
        verify_replay(
            folder,
            item,
            record,
            scenarios,
            motion="motion" in env,
            baseline=env.get("comparison", {}).get("baseline"),
        )
    return verify_static(directory, source, scenarios)


def read_local(port, path, cursor=None):
    # Use numeric loopback directly. Do not follow redirects or use HTTP proxies.
    connection = HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        headers = {} if cursor is None else {"Last-Event-ID": str(cursor)}
        connection.request("GET", "/api/" + path, headers=headers)
        response = connection.getresponse()
        require(response.status == 200, f"{path} 返回 HTTP {response.status}")
        return response.read()
    finally:
        connection.close()


def verify_live(port, item):
    task_id = str(UUID(item["task_id"]))
    build_id = str(UUID(item["build_id"]))
    raw = read_local(port, f"releases/{build_id}/download")
    require(digest(raw) == item["sha256"], item["filename"])
    base = "tasks/" + task_id

    def fetch(path):
        return json.loads(read_local(port, base + path))

    task = fetch("")
    require(task["status"] == "delivered", task_id)
    events = []
    while len(events) < task["seq"]:
        page = fetch(f"/events?after={len(events)}&limit=200")
        require(bool(page), task_id)
        for event in page:
            require(event["task_id"] == task_id and event["seq"] == len(events) + 1, task_id)
            events.append(event)
    require(len(events) == task["seq"] > 0 and events[-100:] == task["events"], task_id)
    for cursor in {0, max(0, len(events) - 407)}:
        stream = read_local(port, base + "/stream?after=0", cursor).decode("utf-8")
        require(stream.endswith("event: closed\ndata: {}\n\n"), task_id)
        replay = []
        for chunk in stream.split("\n\n"):
            if chunk.startswith("id: "):
                seq, data = chunk.split("\n", 1)
                require(seq == f"id: {cursor + len(replay) + 1}", task_id)
                replay.append(json.loads(data.removeprefix("data: ")))
        require(replay == events[cursor:], task_id)
    reports = fetch("/reports")
    require(
        any(
            r["id"] == item["report"] and r["build_id"] == build_id and r["passed"] for r in reports
        ),
        task_id,
    )
    runs = {}
    for event in events:
        if event["run_id"]:
            runs.setdefault(event["run_id"], []).append(event)
    require(all(r["run_id"] in runs for r in reports), task_id)
    for run, expected in runs.items():
        for start in range(0, len(expected), 100):
            cursor = expected[start - 1]["seq"] if start else 0
            part = fetch(f"/events?run_id={UUID(run)}&after={cursor}&limit=101")
            require(part == expected[start : start + 101], run)
        if any(r["run_id"] == run for r in reports) or expected[0]["payload"].get("stage") in {
            "test",
            "verify",
        }:
            require(
                fetch(f"/reports?run_id={UUID(run)}") == [r for r in reports if r["run_id"] == run],
                run,
            )
    require(fetch("")["seq"] == len(events), "复核期间任务有新活动，请稍后重试")
    return f"，{len(events)} 条事件，{len(runs)} 次执行"


def by_build(rows, expected, label):
    entries = {row["build_id"]: row for row in rows}
    require(len(entries) == len(rows) and set(entries) == expected, label)
    return entries


def verify_accounting(snapshot, production):
    totals = snapshot["production_totals"]
    require(all(totals[k] == v for k, v in production["totals"].items()), "生产合计")
    require(snapshot["db"] == production["db"], "数据库快照")
    batches = production["batch_accounting"]
    require(snapshot["accounting"] == batches, "批次用量")
    require(sum(b["confirmed"] for b in batches) == totals["confirmed_tok"], "已确认用量")
    require(sum(b["reserved"] for b in batches) == totals["reserved_tok"], "批次预留")
    pending = [op for p in production["products"] for op in p["unresolved"]]
    require(snapshot["outstanding"] == pending, "待核对操作")
    require(sum(op["reserved"] for op in pending) == totals["reserved_tok"], "待核对用量")


def audit(index, port=None):
    index = index.resolve(strict=True)
    require(index.is_relative_to(ROOT), index.name)
    snapshot = json.loads(index.read_bytes())
    require(snapshot["status"] == "accepted_locally", index.name)

    def read_record(record):
        return verified(ROOT, record["path"], record["sha256"], record["bytes"])

    collection = (ROOT / snapshot["regression"]["path"]).with_name("collected.txt")
    retain = {
        collection,
        index.parent / "products.json",
        index.parent / "rebuild.json",
        index.parent / "downloads.json",
        ROOT / "交付/SHA256SUMS.txt",
    }
    # Validate all archived screenshots without keeping every PNG in memory.
    seen, records = set(), {}
    for record in snapshot["evidence"]:
        path = ROOT / record["path"]
        require(path not in seen, f"重复证据，{path}")
        seen.add(path)
        raw = read_record(record)
        if path in retain:
            records[path] = raw
    require(records.keys() == retain, f"缺少证据，{sorted(retain - records.keys())}")
    passed, skipped = verify_regression(snapshot, records[collection], read_record)
    print(f"回归检查通过，{passed} 项通过，{skipped} 项跳过。")
    production = json.loads(records[index.parent / "products.json"])
    verify_accounting(snapshot, production)
    products = snapshot["products"]
    totals = snapshot["production_totals"]
    keys = {p["build_id"] for p in products}
    require(len(keys) == len(products) == totals["packages"] > 0, "成品数量")
    sources = by_build(production["products"], keys, "生产清单")
    rebuild = by_build(
        json.loads(records[index.parent / "rebuild.json"])["products"], keys, "重建清单"
    )
    downloads = by_build(
        json.loads(records[index.parent / "downloads.json"])["downloads"], keys, "下载清单"
    )
    sums = records[ROOT / "交付/SHA256SUMS.txt"].decode("utf-8-sig").splitlines()
    require(
        sorted(sums) == sorted(f"{p['sha256']}  {p['filename']}" for p in products),
        "SHA256SUMS.txt",
    )
    replays = {}
    if replay := snapshot.get("independent_replay"):
        result = json.loads(read_record(replay))
        require(not result["errors"] and result["cases"] == totals["package_cases"], "独立复跑合计")
        directory = (ROOT / replay["path"]).parent
        for build, row in by_build(result["products"], keys, "复跑清单").items():
            replays[build] = (directory / str(UUID(build)), row)
    static = frames = 0
    for product in products:
        key = product["build_id"]
        for field in ("filename", "sha256", "report", "bytes", "files"):
            require(downloads[key][field] == product[field], f"{key} 的下载记录与 {field} 不符")
        cases, shots = verify_product(
            ROOT, index.parent, product, sources[key], rebuild[key], replays.get(key)
        )
        static += cases
        frames += shots
        live = verify_live(port, product) if port is not None else ""
        print(f"{product['filename']}  {product['files']} 个文件，{product['cases']} 项用例{live}")
    for field, total in [
        ("cases", "package_cases"),
        ("bytes", "bytes"),
        ("files", "files"),
        ("visual_frames", "visual_frames"),
    ]:
        require(sum(p[field] for p in products) == totals[total], total)
    require(static == totals["static_cases"], "静态部署用例")
    require(frames == totals["static_screenshots"], "静态部署截图")
    require(totals["case_screenshots"] == totals["package_cases"], "正式包用例截图")
    if replays:
        print(f"独立复跑证据通过，{totals['package_cases']} 项用例，未重复调用视觉模型。")
    print(f"复核通过，共 {len(products)} 个正式包，另有 {static} 项独立部署记录。")


def main():
    parser = argparse.ArgumentParser(description="只读复核本机验收快照和交付文件")
    parser.add_argument("index", type=Path, help="验收目录下的 acceptance.json")
    parser.add_argument("--port", type=int, help="可选，同时检查此本机端口的下载内容和事件回放")
    args = parser.parse_args()
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("端口应在 1 至 65535 之间")
    try:
        audit(args.index, args.port)
    except (
        OSError,
        HTTPException,
        ValueError,
        LookupError,
        TypeError,
        AttributeError,
        zipfile.BadZipFile,
    ) as exc:
        print(f"复核失败，{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
