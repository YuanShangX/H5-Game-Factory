"""Translate a validated, frozen action into real browser input and observe the visible UI."""

import asyncio
import math
import time
from collections import deque
from dataclasses import dataclass
from statistics import median

from playwright.async_api import CDPSession, Page

from app.production.spec import Action, Probe, Scenario

SAMPLE_MS = 25

# These reads are not inserted into the product. Actors may expose transparent accessibility
# targets for canvas objects. Buttons must also pass a hit test, including after a resize.
READ = """ids=>Object.fromEntries(ids.map(id=>{
 const el=document.getElementById(id);
 if(!el)return [id,{exists:false,visible:false,text:null}];
 const r=el.getBoundingClientRect(), x=r.left+r.width/2,y=r.top+r.height/2;
 const style=getComputedStyle(el), hit=document.elementFromPoint(x,y);
 const button=el.matches('button,input,a,[role="button"]');
 const inView=r.width>0&&r.height>0&&x>=0&&x<innerWidth&&y>=0&&y<innerHeight;
 const exposed=el.contains(hit);
 const clipped=r.left < -1||r.top < -1||r.right>innerWidth+1||r.bottom>innerHeight+1;
 const visible=inView && style.display!=='none' && style.visibility!=='hidden' &&
  (!button || (exposed && !clipped && Number(style.opacity)>0 && !el.disabled));
 return [id,{exists:true,visible,button,exposed,clipped,x:Math.round(x*100)/100,y:Math.round(y*100)/100,
  hit:hit?(hit.id||hit.tagName).slice(0,64):null,text:(el.innerText??el.textContent??'').trim().slice(0,240)}];
}))"""


async def observe(page: Page, ids) -> dict:
    return await page.evaluate(READ, sorted(set(ids)))


def compare(check: Probe, before: dict, after: dict) -> tuple[bool, object]:
    old = before[check.target]
    now = after[check.target]
    value = now["text"]
    if check.kind == "visible":
        return now["visible"], now["visible"]
    if check.kind == "hidden":
        return not now["visible"], not now["visible"]
    if not now["exists"]:
        return False, None
    if check.kind == "text":
        return value == check.value, value
    if check.kind == "contains":
        return check.value in value, value
    if check.kind == "changed":
        return old["exists"] and old["text"] != value, value
    try:
        number = float(value)
        if check.kind == "delta":
            number -= float(old["text"])
        expected = float(check.value)
        if not math.isfinite(number):
            return False, value
        if check.kind == "at_least":
            return number >= expected, number
        return math.isclose(number, expected, abs_tol=1e-7), number
    except (ValueError, TypeError):
        return False, value


class InputUnavailable(ValueError):
    """A player could not reach the required element."""


def point(state: dict, anchor: str) -> tuple[float, float]:
    row = state[anchor]
    if not row["visible"]:
        hit = row.get("hit") or "不可见"
        raise InputUnavailable(f"{anchor} 无法命中，中心位置为 {hit}")
    return row["x"], row["y"]


def trajectory(points: list[tuple[float, float]], duration: int):
    distances = [math.dist(a, b) for a, b in zip(points, points[1:], strict=False)]
    length = sum(distances)
    elapsed = 0.0
    for start, end, distance in zip(points[:-1], points[1:], distances, strict=True):
        span = duration * distance / length if length else duration / len(distances)
        count = max(1, round(span / SAMPLE_MS))
        for index in range(1, count + 1):
            t = index / count
            if index == count:
                yield round(elapsed + span), *end
                continue
            yield (
                round(elapsed + t * span),
                start[0] + (end[0] - start[0]) * t,
                start[1] + (end[1] - start[1]) * t,
            )
        elapsed += span


def approach_sample(samples: list[tuple[int, float, float]], duration: int) -> int | None:
    """Keep a sample at the start of the final approach, without inventing a dwell."""
    window = min(duration / 10, SAMPLE_MS * 5)
    for index, (ms, _, _) in enumerate(samples):
        if 2 * SAMPLE_MS <= duration - ms <= window:
            return index
    return None


@dataclass
class Driver:
    page: Page
    cdp: CDPSession | None

    @classmethod
    async def create(cls, page: Page, touch: bool):
        return cls(page, await page.context.new_cdp_session(page) if touch else None)

    async def contact(self, kind: str, x: float, y: float):
        if self.cdp:
            points = (
                []
                if kind == "touchEnd"
                else [{"x": x, "y": y, "id": 1, "force": 0.7, "radiusX": 2, "radiusY": 2}]
            )
            await self.cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
        elif kind == "touchStart":
            await self.page.mouse.move(x, y)
            await self.page.mouse.down()
        elif kind == "touchMove":
            await self.page.mouse.move(x, y)
        else:
            await self.page.mouse.up()

    async def _move(
        self, path: list[tuple[float, float]], duration: int, start: float, record: dict
    ):
        move = time.perf_counter()
        schedule = move
        latencies: deque[float] = deque(maxlen=5)
        samples = list(trajectory(path, duration))
        approach = approach_sample(samples, duration)
        for index, (deadline, x, y) in enumerate(samples):
            due = schedule + deadline / 1000
            now = time.perf_counter()
            if now < due:
                await asyncio.sleep(due - now)
                now = time.perf_counter()
            # Keep the last approach if the renderer can still deliver at least
            # two moves in this window. Slow renderers must still coalesce.
            typical = median(latencies) if latencies else 0
            reserve = index == approach and 2 * typical <= (duration - deadline) / 1000
            if now - due >= max(3 * SAMPLE_MS / 1000, 2 * typical):
                schedule += now - due
            if not reserve and (x, y) not in path[1:] and index + 1 < len(samples):
                next_due = schedule + samples[index + 1][0] / 1000
                # Dispatching a final optional sample and then the endpoint costs
                # two round trips before release. Do not turn a flick into a hold.
                budget = 2 * typical if index + 2 == len(samples) else 0
                if next_due <= now + budget:
                    continue
            sent = time.perf_counter()
            await self.contact("touchMove", x, y)
            acknowledged = time.perf_counter()
            latencies.append(acknowledged - sent)
            if reserve:
                # A burst of small delays must not turn the last part of a
                # drag into an immediate release. Rebase once, not per frame.
                schedule = max(schedule, acknowledged - deadline / 1000)
            record["points"].append(
                [round((acknowledged - start) * 1000), round(x, 2), round(y, 2)]
            )
        if samples:
            record["move_ms"] = round((time.perf_counter() - move) * 1000)
            record["schedule_shift_ms"] = round((schedule - move) * 1000)
            record["coalesced"] = len(samples) + 1 - len(record["points"])

    async def perform(self, action: Action, log: list):
        record = {**action.model_dump(), "input": "touch" if self.cdp else "mouse", "points": []}
        log.append(record)
        start = time.perf_counter()
        if action.op == "wait":
            await self.page.wait_for_timeout(action.duration_ms)
        else:
            ids = [action.target, *action.path]
            state = await observe(self.page, ids)
            path = [point(state, anchor) for anchor in ids]
            secondary = path.pop(1) if action.op == "drag_tap" else None
            x, y = path[0]
            await self.contact("touchStart", x, y)
            start = time.perf_counter()
            record["points"].append([0, x, y])
            try:
                if action.hold_ms:
                    await self.page.wait_for_timeout(action.hold_ms)
                if secondary:
                    if not self.cdp:
                        raise InputUnavailable("该场景要求两根手指")
                    main = {"x": x, "y": y, "id": 1}
                    other = {"x": secondary[0], "y": secondary[1], "id": 2}
                    await self.cdp.send(
                        "Input.dispatchTouchEvent",
                        {"type": "touchStart", "touchPoints": [main, other]},
                    )
                    await self.page.wait_for_timeout(55)
                    await self.cdp.send(
                        "Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": [other]}
                    )
                    record["secondary"] = {
                        "target": action.path[0],
                        "point": secondary,
                        "time_ms": round((time.perf_counter() - start) * 1000),
                    }
                if len(path) > 1:
                    await self._move(path, action.duration_ms, start, record)
            finally:
                await self.contact("touchEnd", *path[-1])
        record["elapsed_ms"] = round((time.perf_counter() - start) * 1000)
        await self.page.wait_for_timeout(75)

    async def play(self, scenario: Scenario) -> dict:
        ids = [probe.target for probe in scenario.checks]
        before = await observe(self.page, ids)
        events = []
        failures = []
        try:
            for action in scenario.actions:
                await self.perform(action, events)
        except InputUnavailable as exc:
            failures.append(str(exc))
        if any(c.target in {"result", "restart"} and c.kind == "visible" for c in scenario.checks):
            # Read the final rendered dialog, not an intermediate frame of its entrance.
            # Do not fast-forward animations or change the game's clock.
            await self.page.evaluate("""async()=>{
              const panel=document.getElementById('result')||document.getElementById('restart');
              if(!panel)return;
              const finite=panel.getAnimations({subtree:true}).filter(a=>
                a.playState==='running'&&Number.isFinite(a.effect?.getComputedTiming().endTime));
              if(finite.length)await Promise.race([Promise.allSettled(finite.map(a=>a.finished)),
                new Promise(resolve=>setTimeout(resolve,1200))]);
            }""")
        after = await observe(self.page, ids)
        checks = []
        for probe in scenario.checks:
            ok, actual = compare(probe, before, after)
            checks.append({**probe.model_dump(), "ok": ok, "observed": actual})
            if not ok:
                old = before[probe.target].get("text")
                row = after[probe.target]
                failures.append(
                    f"{probe.target} 应为 {probe.kind} {probe.value}，实测 {old} → {row.get('text')}，读数 {actual}，中心命中 {row.get('hit')}"
                )
        return {
            "before": before,
            "after": after,
            "actions": events,
            "checks": checks,
            "failures": failures,
        }
