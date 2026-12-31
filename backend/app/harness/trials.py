"""One site, fresh browser contexts per device and independent scenario, evidence outside the game."""

import asyncio
import math
from dataclasses import dataclass, field
from pathlib import Path

from playwright.async_api import TimeoutError as BrowserTimeout

from app.harness.browser import browser_session, play_page
from app.harness.files import atomic_write, checked, sha
from app.harness.motion import snapshot
from app.harness.preview import isolated_site
from app.harness.rendering import observe_draws, read_draws, start_frames, stop_frames
from app.harness.replay import Driver, InputUnavailable
from app.production.spec import CORE, Device, FrozenPlan, Scenario


@dataclass
class Trial:
    root: Path
    results: dict = field(default_factory=dict)
    environment: dict = field(
        default_factory=lambda: {"offline": True, "devices": {}, "frames": []}
    )
    blockers: list = field(default_factory=list)
    media: list = field(default_factory=list)

    def frame(self, key: str, data: bytes):
        name = key + ".jpg"
        atomic_write(checked(self.root, name), data)
        return {"file": name, "digest": sha(data), "case": key}

    def fail(self, key, reason, kind="code"):
        self.blockers.append({"case": key, "reason": reason[:1000], "kind": kind})

    def save(self, key, actual, screen):
        actual["screenshot"] = screen
        outcome = "fail" if actual["failures"] else "pass"
        for error in actual["failures"]:
            self.fail(key, error)
        self.results[key] = {"actual": actual, "outcome": outcome}

    def summary(self):
        return {
            key: {
                "outcome": r["outcome"],
                "checks": r["actual"].get("checks", []),
                "failures": r["actual"]["failures"],
            }
            for key, r in self.results.items()
        }


async def _load(obs, url):
    page = obs.page
    try:
        await page.goto(url, wait_until="load", timeout=18000)
        await page.locator("canvas#game").wait_for(state="visible", timeout=6000)
        await page.wait_for_timeout(180)
        return True
    except BrowserTimeout:
        obs.failures.append("入口页面或主画布未按时加载")
        return False


async def performance(page) -> dict:
    # Measure a continuous interval independent of Playwright screenshots and video encoding.
    metrics = await page.evaluate("""async()=>{
      let d=[],prev=0;const start=performance.now();
      await new Promise(resolve=>{function next(t){if(prev)d.push(t-prev);prev=t;
       if(d.length>=70 || performance.now()-start>3500)resolve();else requestAnimationFrame(next)}
       requestAnimationFrame(next);setTimeout(resolve,4000)});
      return {frames:d,paint:performance.getEntriesByName('first-contentful-paint')[0]?.startTime??null,
       resources:performance.getEntriesByType('resource').map(r=>({name:r.name.split('/').at(-1).slice(0,130),bytes:r.decodedBodySize})).slice(0,120)};
    }""")
    frames = sorted(metrics.pop("frames"))
    return {
        "first_frame_ms": metrics["paint"],
        "p95_frame_ms": round(frames[math.ceil(len(frames) * 0.95) - 1], 2) if frames else None,
        "samples": len(frames),
        "resources": metrics["resources"],
    }


def case_key(index: int, device: Device, scenario: Scenario):
    return scenario.key if index == 0 else f"{scenario.key}__{device.name}"


async def attraction_input(page, plan, actual):
    try:
        measured = await snapshot(page, plan.attraction)
    except InputUnavailable as exc:
        actual["failures"].append(str(exc))
        return
    last = plan.scenarios[1].actions[0].path[-1]
    destination = await page.evaluate(
        """id=>{
        const d=document.getElementById(id)?.dataset;
        if(!d)return null;
        const v=[Number(d.x),Number(d.y),Number(d.z)];
        return v.every(Number.isFinite)?v:null;
    }""",
        last,
    )
    actual["motion"] = measured.model_dump(mode="json")
    if destination:
        actor = measured.bodies[plan.attraction.actor].xyz
        actual["target_xyz"] = destination
        actual["landing_error"] = round(math.dist(actor, destination), 6)


async def repeat_drag(obs, driver, url, plan, actual):
    # Exercise slow/coalesced touch events in independent runs, at normal speed.
    actual["repeat_runs"] = []
    for _ in range(2):
        if not await _load(obs, url):
            actual["failures"].append("重复拖拽时未能重新启动")
            return
        initial = await driver.play(plan.scenarios[0])
        replay = await driver.play(plan.scenarios[1])
        await attraction_input(obs.page, plan, replay)
        finished = await driver.play(plan.scenarios[2])
        faults = initial["failures"] + replay["failures"] + finished["failures"]
        actual["repeat_runs"].append(
            {
                "actions": replay["actions"],
                "motion": replay.get("motion"),
                "landing_error": replay.get("landing_error"),
                "checks": replay["checks"] + finished["checks"],
                "failures": faults,
            }
        )
        if faults:
            actual["failures"].append(
                f"相同路径重复拖拽结果不一致，实际落点偏差 {replay.get('landing_error')} 世界单位，"
                + "、".join(faults[:3])
            )


async def _group(browser, url, device, index, scenarios, trial, plan, checkpoint):
    async with play_page(browser, url, device) as obs:
        page = obs.page
        driver = await Driver.create(page, device.touch)
        spatial = plan.engine == "three" and scenarios[0].key == "load"
        if spatial:
            await observe_draws(page)
        ready = await _load(obs, url)
        if scenarios[0].key == "load" and ready:
            perf = await performance(page)
            if spatial:
                gpu = await read_draws(page)
                perf["webgl2"] = gpu
                if not gpu.get("triangles") or not gpu.get("depth_draws") or gpu.get("lost"):
                    trial.fail(
                        case_key(index, device, scenarios[0]),
                        "未观测到启用深度测试的真实 WebGL 2 三维三角形绘制",
                    )
                if gpu.get("first_draw_ms") is not None:
                    perf["first_frame_ms"] = max(perf["first_frame_ms"] or 0, gpu["first_draw_ms"])
            trial.environment["devices"][device.name] = {**device.model_dump(), **perf}
            for metric in ("first_frame_ms", "p95_frame_ms"):
                value = perf[metric]
                limit = getattr(plan.performance, metric)
                if value is None or perf["samples"] < 10:
                    trial.fail(
                        case_key(index, device, scenarios[0]), "无法可靠采集首帧和帧耗时", "review"
                    )
                    break
                if value > limit:
                    trial.fail(
                        case_key(index, device, scenarios[0]),
                        f"{metric} 实测 {value} ms 超出预算 {limit} ms",
                    )
        for scenario in scenarios:
            key = case_key(index, device, scenario)
            if checkpoint:
                await checkpoint(key)
            if ready:
                monitor = await start_frames(page) if spatial and scenario.key == "play" else None
                actual = await driver.play(scenario)
                if monitor:
                    metrics = await stop_frames(monitor)
                    if plan.attraction:
                        await attraction_input(page, plan, actual)
                    metrics["webgl2"] = await read_draws(page)
                    before = trial.environment["devices"][device.name]["webgl2"]
                    trial.environment["devices"][device.name].update(metrics)
                    if metrics["webgl2"].get("lost") or metrics["webgl2"].get(
                        "draws", 0
                    ) <= before.get("draws", 0):
                        trial.fail(key, "交互时没有持续绘制真实三维场景")
                    if metrics["active_samples"] < 10:
                        trial.fail(key, "有效交互帧不足，无法判断动态性能", "review")
                    elif metrics["active_p95_ms"] > plan.performance.p95_frame_ms:
                        trial.fail(
                            key,
                            f"交互帧间隔 P95 为 {metrics['active_p95_ms']} ms，超出 {plan.performance.p95_frame_ms} ms 预算",
                        )
            else:
                actual = {"failures": ["游戏未启动，无法操作"], "checks": [], "actions": []}
            if obs.failures:
                actual["failures"].extend(dict.fromkeys(obs.failures[:8]))
                obs.failures.clear()
            if obs.blocked:
                actual["failures"].append("游戏尝试加载包外资源")
                obs.blocked.clear()
            snap = await page.screenshot(type="jpeg", quality=83, timeout=8500)
            frame = await asyncio.to_thread(trial.frame, key, snap)
            include = scenario.key in ("play", "finish") or (
                index == 0 and scenario.key in ("load", "restart")
            )
            if plan.attraction:
                include = (
                    scenario.key == "finish"
                    or (index == 0 and scenario.key in ("load", "restart"))
                    or (index == 1 and scenario.key == "play" and not plan.attraction.particles)
                )
            if include and len(trial.environment["frames"]) < (6 if plan.attraction else 8):
                trial.environment["frames"].append(frame)
                trial.media.append(snap)
            trial.save(key, actual, frame)
        if spatial and plan.attraction and device.touch and ready:
            key = case_key(index, device, scenarios[1])
            actual = trial.results[key]["actual"]
            count = len(actual["failures"])
            await repeat_drag(obs, driver, url, plan, actual)
            actual["failures"].extend(dict.fromkeys(obs.failures[:8]))
            if obs.blocked:
                actual["failures"].append("重复拖动时尝试访问外部资源")
            for error in actual["failures"][count:]:
                trial.fail(key, error)
                trial.results[key]["outcome"] = "fail"
        trial.environment["loaded"] = sorted(set(trial.environment.get("loaded", [])) | obs.loaded)


async def run_trials(
    root: Path, digest: str, plan: FrozenPlan, evidence: Path, *, checkpoint=None
) -> Trial:
    trial = Trial(root=evidence)
    size = sum(f.stat().st_size for f in root.rglob("*") if f.is_file())
    trial.environment["resource_bytes"] = size
    if size > plan.performance.max_bytes:
        trial.fail("load", f"资源总量 {size} 字节超出方案预算 {plan.performance.max_bytes}")
    with isolated_site(root, digest) as url:
        async with browser_session() as browser:
            trial.environment["browser"] = "Chromium " + browser.version
            for index, device in enumerate(plan.devices):
                cases = plan.for_device(device)
                groups = [cases[: len(CORE)], *([s] for s in cases[len(CORE) :])]
                for scenarios in groups:
                    await _group(browser, url, device, index, scenarios, trial, plan, checkpoint)
    expected = {
        path.relative_to(root).as_posix() for path in (root / "assets").glob("*") if path.is_file()
    }
    missing = sorted(expected.difference(trial.environment.get("loaded", [])))
    if missing:
        trial.fail("load", "全部试玩期间未加载的方案素材：" + "、".join(missing))
    return trial
