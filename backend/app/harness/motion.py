"""Deterministic, read-only measurement of a 3D drag, attraction and release.

A second test page uses the browser clock. The normal live performance and player
acceptance runs are independent and never use this clock.
"""

import io
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from PIL import Image, ImageChops
from playwright.async_api import Browser, Page
from pydantic import Field, ValidationError, model_validator

from app.ai.gateway import Record
from app.errors import AppError
from app.harness.browser import play_page
from app.harness.preview import isolated_site
from app.harness.replay import Driver, InputUnavailable, observe, point, trajectory
from app.production.spec import Attraction, Device, FrozenPlan


class Body(Record):
    xyz: tuple[float, float, float]
    state: Literal["free", "pulling", "swallowed", "launched", "destroyed", "actor"]

    @model_validator(mode="after")
    def finite(self):
        if not all(math.isfinite(n) and abs(n) < 1e7 for n in self.xyz):
            raise ValueError("无效位置")
        return self


class Snapshot(Record):
    seed: int
    particles: int = Field(ge=0, le=100000)
    mass: float = Field(ge=0, allow_inf_nan=False)
    speed: float = Field(ge=0, allow_inf_nan=False)
    absorbed: int = Field(ge=0)
    launched: int = Field(ge=0)
    bodies: dict[str, Body]


async def snapshot(page: Page, contract: Attraction) -> Snapshot:
    data = await page.evaluate(
        """c=>{
        const get=id=>document.getElementById(id);
        const value=id=>get(id)?.textContent?.trim();
        const game=get('game')?.dataset;
        const bodies=Object.fromEntries([c.actor,...c.bodies].map(id=>{
            const d=get(id)?.dataset;return [id,{xyz:[d?.x,d?.y,d?.z],state:d?.state}];
        }));
        return {seed:game?.seed,particles:game?.particles,mass:value(c.mass),speed:value(c.speed),absorbed:value(c.absorbed),launched:value(c.launched),bodies};
    }""",
        contract.model_dump(),
    )
    try:
        return Snapshot.model_validate(data)
    except ValidationError as exc:
        fields = [".".join(map(str, e["loc"])) for e in exc.errors(include_input=False)[:10]]
        raise InputUnavailable("三维只读数据缺失或无效：" + "、".join(fields)) from None


@dataclass
class Recording:
    path: list[tuple[float, float]]
    samples: list[tuple[int, Snapshot]] = field(default_factory=list)
    frames: dict[str, bytes] = field(default_factory=dict)
    camera_shift: float = 0
    camera_changed: int = 0
    clock_ms: int = 0
    inputs: list[dict] = field(default_factory=list)
    frame_times: dict[str, int] = field(default_factory=dict)

    def data(self):
        return {
            "path": self.path,
            "inputs": self.inputs,
            "frame_times": self.frame_times,
            "samples": [{"ms": t, **r.model_dump(mode="json")} for t, r in self.samples],
            "max_camera_shift_px": self.camera_shift,
            "view_change_px": self.camera_changed,
        }


def diff_pixels(first: bytes, second: bytes) -> int:
    with Image.open(io.BytesIO(first)) as a, Image.open(io.BytesIO(second)) as b:
        if a.size != b.size:
            raise AppError(409, "motion_image_size", "对比截图尺寸不相同")
        image = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
        r, g, blue = image.split()
        histogram = ImageChops.lighter(ImageChops.lighter(r, g), blue).histogram()
        return sum(histogram[20:])


async def motion_frame(page: Page) -> bytes:
    # The JS clock does not control compositor animations. Normalize them only in
    # this isolated comparison, leaving real-time input and performance untouched.
    return await page.screenshot(type="png", timeout=10000, animations="disabled")


async def _clocked_input(driver, action):
    if action.op == "wait":
        await driver.page.clock.run_for(action.duration_ms)
        return
    if action.op != "tap":
        raise InputUnavailable("三维定时观察要求 load 只使用点击或等待，拖拽须在 play 中")
    x, y = point(await observe(driver.page, [action.target]), action.target)
    await driver.contact("touchStart", x, y)
    await driver.page.clock.run_for(max(1, action.hold_ms))
    await driver.contact("touchEnd", x, y)
    await driver.page.clock.run_for(96)


async def record_motion(
    browser: Browser, folder: Path, digest: str, plan: FrozenPlan, device: Device, *, path=None
) -> Recording:
    spec = plan.attraction
    action = plan.scenarios[1].actions[0]
    beginning = datetime(2025, 1, 1, tzinfo=UTC)
    with isolated_site(folder, digest) as url:
        async with play_page(browser, url, device) as obs:
            page = obs.page
            await page.clock.install(time=beginning)
            await page.clock.pause_at(beginning + timedelta(seconds=2))
            driver = await Driver.create(page, device.touch)

            async def ready():
                await page.goto(url, wait_until="load", timeout=20000)
                await page.clock.run_for(320)
                for step in plan.scenarios[0].actions:
                    await _clocked_input(driver, step)

            await ready()
            anchors = [action.target, *action.path]
            initial = await observe(page, anchors)
            projected = [point(initial, key) for key in anchors]
            if path is not None and (
                len(projected) != len(path)
                or any(math.dist(a, b) > 1.5 for a, b in zip(projected, path, strict=True))
            ):
                raise InputUnavailable("修改后首局交互物的初始屏幕位置出现偏移，无法沿用原操作")
            result = Recording(path=path or projected)

            async def sample():
                data = await snapshot(page, spec)
                result.samples.append((result.clock_ms, data))

            async def capture(key):
                result.frames[key] = await motion_frame(page)
                result.frame_times[key] = result.clock_ms

            async def contact(kind, x, y):
                await driver.contact(kind, x, y)
                result.inputs.append({"ms": result.clock_ms, "kind": kind, "x": x, "y": y})

            async def advance(ms):
                if ms:
                    await page.clock.run_for(ms)
                    result.clock_ms += ms

            await sample()
            await capture("initial")
            x, y = result.path[0]
            await contact("touchStart", x, y)
            await advance(action.hold_ms)
            await sample()
            marks = iter([0.15, 0.4, 0.65, 0.9])
            mark = next(marks)
            for ms, x, y in trajectory(result.path, action.duration_ms):
                await advance(action.hold_ms + ms - result.clock_ms)
                await contact("touchMove", x, y)
                await sample()
                if mark and ms >= mark * action.duration_ms:
                    await capture("pull_" + str(round(mark * 100)))
                    mark = next(marks, None)
            await contact("touchEnd", x, y)
            await sample()
            released = result.clock_ms
            for elapsed in sorted({64, 200, 400, 700, 1000, spec.lifetime_ms + 200, 1800}):
                await advance(elapsed + released - result.clock_ms)
                await sample()
                if elapsed in (200, 700, 1800):
                    await capture("flight_" + str(elapsed))
            await ready()
            result.clock_ms = 0
            visible = await observe(page, [spec.camera, *anchors])
            cx, cy = point(visible, spec.camera)
            await driver.contact("touchStart", cx, cy)
            await page.clock.run_for(64)
            await driver.contact("touchEnd", cx, cy)
            await page.clock.run_for(850)
            alternate = await observe(page, anchors)
            result.camera_shift = round(
                max(math.dist(point(initial, key), point(alternate, key)) for key in anchors), 3
            )
            await capture("alternate")
            result.camera_changed = diff_pixels(
                result.frames["initial"], result.frames["alternate"]
            )
            if obs.failures or obs.blocked:
                raise InputUnavailable("三维轨迹重放发生运行错误：" + "、".join(obs.failures[:3]))
            return result


def validate_motion(record: Recording, spec: Attraction) -> list[str]:
    errors = []
    samples = [s for _, s in record.samples]
    first, last = samples[0], samples[-1]
    if any(
        s.bodies[spec.actor].state != "actor"
        or any(s.bodies[k].state == "actor" for k in spec.bodies)
        for s in samples
    ):
        errors.append("交互主体与可吞噬物的状态不符")
    if (
        math.dist(first.bodies[spec.actor].xyz, last.bodies[spec.actor].xyz) < 0.01
        and record.path[0] != record.path[-1]
    ):
        errors.append("执行拖拽后引力中心未移动")
    if first.absorbed or first.launched or first.speed:
        errors.append("首次拖动之前已有吞噬或发射记录")
    if any(s.seed != spec.seed for s in samples):
        errors.append("物理种子不符合冻结方案")
    if record.camera_shift < 8 or record.camera_changed < 1000:
        errors.append("切换视角后未观测到场景投影和画面的实质变化")
    if last.mass <= first.mass or last.absorbed <= first.absorbed:
        errors.append("吞噬后质量或累计数没有真实增长")
    if last.launched != last.absorbed or last.speed <= 0:
        errors.append("松手喷出数量或喷射速度与吞噬状态不符")
    if len({s.launched for s in samples if s.launched}) != 1 or any(
        s.launched and (s.launched != last.launched or s.speed != last.speed) for s in samples
    ):
        errors.append("同一次松手出现多轮喷射")
    for event, s in zip(record.inputs, samples[1:], strict=False):
        if event["kind"] != "touchEnd" and s.launched:
            errors.append("按住时提前喷射")
            break
    if any(s.launched and not s.speed or (not s.launched and s.speed) for s in samples):
        errors.append("喷射次数与初速不同步")
    for a, b in zip(samples, samples[1:], strict=False):
        if (
            b.mass < a.mass
            or b.absorbed < a.absorbed
            or ((b.mass > a.mass) != (b.absorbed > a.absorbed))
        ):
            errors.append("质量变化和实际吞噬次数不同步")
            break
    if not any(s.bodies[key].state == "pulling" for key in spec.bodies for s in samples):
        errors.append("没有物体经历实际牵引")
    launched = [s for s in samples if s.launched]
    if not launched or not any(
        s.bodies[key].state == "launched"
        and math.dist(s.bodies[key].xyz, launched[0].bodies[key].xyz) > 0.1
        and abs(s.bodies[key].xyz[1] - launched[0].bodies[key].xyz[1]) > 0.02
        for key in spec.bodies
        for s in launched
    ):
        errors.append("没有观察到喷出物体在三维空间的飞行")
    if spec.particles:
        if not any(s.particles > 0 for s in samples):
            errors.append("吞噬过程中未观察到粒子")
        if first.particles or last.particles:
            errors.append("初始状态或粒子寿命结束后仍有吞噬粒子")
        previous = 0
        last_emission = None
        for t, s in record.samples:
            if s.absorbed > previous:
                last_emission = t
                previous = s.absorbed
            if s.particles and (last_emission is None or t - last_emission > spec.lifetime_ms + 32):
                errors.append("没有吞噬时出现粒子或粒子超过约定寿命")
                break
    elif any(s.particles for s in samples):
        errors.append("方案尚未启用粒子，实际场景已出现吞噬粒子")
    return errors


def compare_motion(before: Recording, after: Recording, spec: Attraction) -> tuple[dict, list[str]]:
    if (
        before.path != after.path
        or before.inputs != after.inputs
        or before.frame_times != after.frame_times
        or [t for t, s in before.samples] != [t for t, s in after.samples]
    ):
        raise InputUnavailable("新旧版本没有使用同一输入时间线")
    max_shift = 0.0
    max_speed = 0.0
    mismatch = []
    for (ms, old), (_, new) in zip(before.samples, after.samples, strict=True):
        if old.bodies.keys() != new.bodies.keys():
            raise InputUnavailable("对比物体标识不一致")
        max_shift = max(
            max_shift,
            *(math.dist(body.xyz, new.bodies[key].xyz) for key, body in old.bodies.items()),
        )
        max_speed = max(max_speed, abs(old.speed - new.speed))
        if (old.mass, old.absorbed, old.launched, old.seed) != (
            new.mass,
            new.absorbed,
            new.launched,
            new.seed,
        ) or any(body.state != new.bodies[key].state for key, body in old.bodies.items()):
            mismatch.append(ms)
    errors = []
    if mismatch:
        errors.append("物体状态、种子、质量或计数发生变化，首个时点 " + str(mismatch[0]) + " ms")
    if max_shift > spec.position_tolerance:
        errors.append(f"三维轨迹偏差 {max_shift:.5f} 超出容差 {spec.position_tolerance}")
    if max_speed > spec.speed_tolerance:
        errors.append(f"喷射初速偏差 {max_speed:.5f} 超出容差 {spec.speed_tolerance}")
    diffs = {k: diff_pixels(image, after.frames[k]) for k, image in before.frames.items()}
    if spec.particles and not any(s.particles for t, s in before.samples):
        active = {t for t, s in after.samples if s.particles}
        if max(
            (
                n
                for k, n in diffs.items()
                if k.startswith("pull_") and after.frame_times.get(k) in active
            ),
            default=0,
        ) < max(24, diffs["initial"] + 16):
            errors.append("粒子没有产生可辨识的实际画面变化")
        if diffs["flight_1800"] > max(24, diffs["initial"] + 15):
            errors.append("粒子寿命结束后画面仍有额外变化")
    return {
        "max_position_error": round(max_shift, 8),
        "max_speed_error": round(max_speed, 8),
        "state_mismatch_ms": mismatch[:8],
        "changed_pixels": diffs,
    }, errors
