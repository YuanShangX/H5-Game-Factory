"""Record a separate, deterministic 3D run without altering the live timing measurements."""

import asyncio
from pathlib import Path
from typing import Protocol
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.models import Build, Plan
from app.errors import AppError
from app.harness.browser import browser_session
from app.harness.files import atomic_write, checked, fingerprint, manifest, sha
from app.harness.motion import Recording, compare_motion, record_motion, validate_motion
from app.harness.replay import InputUnavailable
from app.harness.trials import Trial
from app.production.brief import encode
from app.production.builds import preview_path
from app.production.spec import FrozenPlan


class MotionContext(Protocol):
    """A leased production step or a read-only replay of a released build."""

    @property
    def sessions(self) -> sessionmaker[Session]: ...

    @property
    def settings(self) -> Settings: ...

    @property
    def game_id(self) -> UUID: ...

    @property
    def candidate(self) -> Build | None: ...

    def check(self) -> None: ...

    def emit(self, kind: str, **payload) -> None: ...


def _baseline(ctx: MotionContext, plan: FrozenPlan, candidate: Build):
    if plan.motion_base is None:
        return None
    root = ctx.settings.data_root
    with ctx.sessions() as db:
        build = db.get(Build, plan.motion_base)
        if (
            not build
            or build.game_id != ctx.game_id
            or not build.boot_ok
            or build.id == candidate.id
        ):
            raise AppError(409, "motion_baseline", "固定轨迹对比缺少原始可玩版本")
        prior = FrozenPlan.model_validate(db.get(Plan, build.plan_id).body)
    if (
        not prior.attraction
        or prior.attraction.model_dump(exclude={"particles"})
        != plan.attraction.model_dump(exclude={"particles"})
        or prior.devices != plan.devices
        or prior.scenarios[:2] != plan.scenarios[:2]
    ):
        raise AppError(409, "motion_contract", "场景、输入、种子或容差不一致，不能沿用原始轨迹")
    if build.kind == "zip":
        from app.production.releases import cached_site, load_product

        source = load_product(ctx.sessions, root, build.id)
        return build, prior, cached_site(root, source), fingerprint(source.files)
    return build, prior, preview_path(root, build), build.digest


def persist(folder: Path, key: str, recording: Recording, build: Build, device, plan: FrozenPlan):
    frames = {}
    for name, image in recording.frames.items():
        filename = f"{key}-{name}.png"
        atomic_write(checked(folder, filename), image)
        frames[name] = {
            "file": filename,
            "case": key + "-" + name,
            "digest": sha(image),
            "ms": recording.frame_times[name],
        }
    full = {
        **recording.data(),
        "build_id": str(build.id),
        "digest": build.digest,
        "device": device.model_dump(),
        "version": build.version_no,
        "frames": frames,
        "contract": plan.attraction.model_dump(),
    }
    data = encode(full).encode()
    atomic_write(checked(folder, key + ".json"), data)
    first = recording.samples[0][1]
    last = recording.samples[-1][1]
    return {
        "build_id": full["build_id"],
        "version": build.version_no,
        "digest": build.digest,
        "file": key + ".json",
        "trace_digest": sha(data),
        "frames": frames,
        "device": device.name,
        "seed": first.seed,
        "samples": len(recording.samples),
        "inputs": len(recording.inputs),
        "camera_shift": recording.camera_shift,
        "changed_pixels": recording.camera_changed,
        "initial_mass": first.mass,
        "final_mass": last.mass,
        "absorbed": last.absorbed,
        "launched": last.launched,
        "speed": last.speed,
        "peak_particles": max(s.particles for t, s in recording.samples),
        "final_particles": last.particles,
    }


async def measure(ctx: MotionContext, trial: Trial, folder: Path, digest: str, plan: FrozenPlan):
    if not plan.attraction:
        return
    candidate = ctx.candidate
    if not candidate or candidate.game_id != ctx.game_id:
        raise AppError(409, "motion_candidate", "三维轨迹缺少当前游戏的待测版本")
    device = next(d for d in plan.devices if not d.touch)
    await asyncio.to_thread(
        ctx.emit,
        "trial.motion",
        summary="固定输入时间线，核对视角、牵引与喷射轨迹",
        device=device.name,
    )
    try:
        baseline = await asyncio.to_thread(_baseline, ctx, plan, candidate)
        async with browser_session() as browser:
            previous = None
            if baseline:
                old, prior, source, old_digest = baseline
                previous = await record_motion(browser, source, old_digest, prior, device)
                if await asyncio.to_thread(lambda: fingerprint(manifest(source))) != old_digest:
                    raise AppError(409, "motion_changed", "轨迹比较期间基线内容发生变化")
                trial.environment["baseline"] = await asyncio.to_thread(
                    persist, trial.root, "baseline", previous, old, device, prior
                )
                for error in validate_motion(previous, prior.attraction):
                    trial.fail("play", "基线轨迹：" + error, "review")
            await asyncio.to_thread(ctx.check)
            current = await record_motion(
                browser, folder, digest, plan, device, path=previous.path if previous else None
            )
            trial.environment["motion"] = await asyncio.to_thread(
                persist, trial.root, "motion", current, candidate, device, plan
            )
            for error in validate_motion(current, plan.attraction):
                trial.fail("play", error)
            if previous:
                metrics, issues = await asyncio.to_thread(
                    compare_motion, previous, current, plan.attraction
                )
                trial.environment["comparison"] = {
                    **metrics,
                    "baseline": str(old.id),
                    "version": old.version_no,
                    "position_tolerance": plan.attraction.position_tolerance,
                    "speed_tolerance": plan.attraction.speed_tolerance,
                }
                for error in issues:
                    trial.fail("play", error)
            extra = ["alternate", "flight_700"]
            if plan.attraction.particles:
                counts = {t: s.particles for t, s in current.samples}
                frames = [
                    k
                    for k, t in current.frame_times.items()
                    if k.startswith("pull_") and counts.get(t, 0)
                ]
                if frames:
                    extra.append(max(frames, key=lambda k: counts[current.frame_times[k]]))
                else:
                    trial.fail("play", "缺少能够复核粒子效果的牵引关键帧", "review")
            while len(trial.media) + len(extra) > 8:
                trial.media.pop()
                trial.environment["frames"].pop()
            for key in extra:
                trial.environment["frames"].append(trial.environment["motion"]["frames"][key])
                trial.media.append(current.frames[key])
    except InputUnavailable as exc:
        trial.fail("play", str(exc))
    except AppError as exc:
        if exc.code in {"obsolete_step", "browser_interrupted"}:
            raise
        trial.fail("play", exc.message, "review")
