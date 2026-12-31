"""Independent synthetic traces for failure detection; real samples audited separately."""

import asyncio
import io
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image
from pydantic import ValidationError

from app.errors import AppError
from app.harness.browser import browser_session
from app.harness.motion import (
    Body,
    Recording,
    Snapshot,
    compare_motion,
    diff_pixels,
    motion_frame,
    validate_motion,
)
from app.harness.replay import InputUnavailable
from app.harness.trials import Trial
from app.production.planning import preserve_play
from app.production.spatial import measure
from app.production.spec import DEVICES, Attraction, Blueprint, FrozenPlan
from tests.test_planning import specimen


def attraction(particles=False):
    return Attraction(
        seed=123,
        actor="hole",
        bodies=["car", "tower"],
        camera="view",
        mass="mass",
        speed="speed",
        absorbed="in",
        launched="out",
        position_tolerance=0.2,
        speed_tolerance=0.1,
        particles=particles,
        lifetime_ms=350,
    )


def blueprint():
    raw = specimen()
    raw.update(engine="three", attraction=attraction())
    scenes = raw["scenarios"]
    scenes[1]["actions"] = [
        dict(op="drag", target="hole", path=["street"], duration_ms=800, hold_ms=40)
    ]
    camera = deepcopy(scenes[3])
    camera["key"] = "view"
    camera["actions"][0]["target"] = "view"
    scenes.append(camera)
    return FrozenPlan(**raw, schema_version=1, devices=list(DEVICES), constraints=[])


def image(color):
    stream = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(stream, format="PNG")
    return stream.getvalue()


def test_motion_needs_a_candidate_from_the_current_game(tmp_path):
    for candidate in (None, SimpleNamespace(game_id=uuid4())):
        ctx = SimpleNamespace(candidate=candidate, game_id=uuid4())
        with pytest.raises(AppError, match="当前游戏的待测版本"):
            asyncio.run(measure(ctx, Trial(tmp_path), tmp_path, "test", blueprint()))
    assert not list(tmp_path.iterdir())


def example(particles=False):
    stationary = Body(xyz=(1, 2, 3), state="free")
    trace = Recording(path=[(2, 3), (7, 4)], camera_shift=30, camera_changed=5200)
    times = [0, 40, 240, 800, 1000, 2600]
    for index, (t, state) in enumerate(
        zip(
            times, ["free", "pulling", "swallowed", "launched", "launched", "launched"], strict=True
        )
    ):
        launched = index >= 3
        trace.samples.append(
            (
                t,
                Snapshot(
                    seed=123,
                    particles=12 if particles and index == 2 else 0,
                    mass=5 if index >= 2 else 2,
                    speed=20 if launched else 0,
                    absorbed=int(index >= 2),
                    launched=int(launched),
                    bodies={
                        "hole": Body(xyz=(min(index, 3), 0, 0), state="actor"),
                        "car": Body(xyz=(index, max(index - 3, 0), 1), state=state),
                        "tower": stationary,
                    },
                ),
            )
        )
    trace.inputs = [
        dict(ms=0, kind="touchStart"),
        dict(ms=240, kind="touchMove"),
        dict(ms=800, kind="touchEnd"),
    ]
    trace.frames = {
        "initial": image("black"),
        "pull_40": image("blue" if particles else "black"),
        "flight_1800": image("white"),
    }
    trace.frame_times = {"initial": 0, "pull_40": 240, "flight_1800": 2600}
    return trace


def test_fixed_motion_and_particles():
    before, after = example(), example(True)
    assert not validate_motion(before, attraction())
    assert not validate_motion(after, attraction(True))
    measured, errors = compare_motion(before, after, attraction(True))
    assert not errors and measured["max_position_error"] == 0
    assert measured["changed_pixels"] == {"initial": 0, "pull_40": 1024, "flight_1800": 0}


def test_comparison_frames_ignore_looping_css_but_retain_canvas_pixels():
    async def capture():
        async with browser_session() as browser:
            page = await browser.new_page(viewport={"width": 180, "height": 100})
            await page.set_content("""<style>
              @keyframes drift { to { transform: translateX(80px) } }
              #hint::before { content: ''; position: absolute; width: 20px; height: 20px;
                background: red; animation: drift 1000s steps(2, end) infinite; }
            </style><div id="hint"></div><canvas width="100" height="80"></canvas>""")
            phases, fixed = [], []
            for phase in (0, 600000):
                await page.evaluate("ms => document.getAnimations()[0].currentTime = ms", phase)
                phases.append(await page.screenshot())
                fixed.append(await motion_frame(page))
            assert diff_pixels(*phases) == 800
            assert diff_pixels(*fixed) == 0
            await page.evaluate(
                "document.querySelector('canvas').getContext('2d').fillRect(5,40,8,8)"
            )
            assert diff_pixels(fixed[-1], await motion_frame(page)) == 64

    asyncio.run(capture())


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("mass", 3, "质量"),
        ("seed", 13, "种子"),
        ("speed", 30, "初速"),
        ("launched", 2, "状态"),
        ("absorbed", 2, "状态"),
        ("xyz", (0, 0, 0), "轨迹偏差"),
        ("state", "free", "物体状态"),
    ],
)
def test_unrequested_physics_change_cannot_pass(field, value, reason):
    before, after = example(), example(True)
    state = after.samples[3][1]
    setattr(state.bodies["car"] if field in ("xyz", "state") else state, field, value)
    _, errors = compare_motion(before, after, attraction(True))
    assert any(reason in error for error in errors)


@pytest.mark.parametrize(
    "mistake",
    [
        "counter",
        "afterglow",
        "too_long",
        "start",
        "no_flight",
        "early",
        "camera",
        "no_pull",
        "seed",
    ],
)
def test_false_positive_or_timing_fault_is_rejected(mistake):
    before, after = example(), example(True)
    if mistake == "counter":
        after.frames["pull_40"] = before.frames["pull_40"]
    if mistake == "afterglow":
        after.frames["flight_1800"] = image("red")
    if mistake == "too_long":
        after.samples[4][1].particles = 1
    if mistake == "start":
        after.samples[0][1].particles = 6
    if mistake == "no_flight":
        for _, s in after.samples[3:]:
            s.bodies["car"].xyz = (2, 0, 0)
    if mistake == "early":
        after.samples[1][1].launched = 1
    if mistake == "camera":
        after.camera_shift = 0
    if mistake == "no_pull":
        after.samples[1][1].bodies["car"].state = "free"
    if mistake == "seed":
        after.samples[-1][1].seed += 1
    if mistake in ("counter", "afterglow"):
        assert compare_motion(before, after, attraction(True))[1]
    else:
        assert validate_motion(after, attraction(True))


@pytest.mark.parametrize("where", ["clock", "pointer", "frame", "path"])
def test_different_input_is_never_a_valid_comparison(where):
    actual = example(True)
    if where == "clock":
        actual.samples[1] = (41, actual.samples[1][1])
    if where == "pointer":
        actual.inputs[1]["ms"] += 1
    if where == "frame":
        actual.frame_times["pull_40"] += 1
    if where == "path":
        actual.path[1] = (9, 4)
    with pytest.raises(InputUnavailable):
        compare_motion(example(), actual, attraction(True))


def test_locked_change_retains_all_criteria_and_only_updates_particles():
    old = blueprint()
    draft = Blueprint.model_validate(old.model_dump(include=set(Blueprint.model_fields)))
    draft.scenarios[1].checks[0].value = "9"
    draft.attraction.seed = 321
    draft.attraction.speed_tolerance = 0.25
    draft.rules = ["abc", "xyz"]
    draft.performance.max_bytes += 1000
    revised = preserve_play(old, draft, particles=True)
    assert revised.attraction == attraction(True)
    assert revised.scenarios == old.scenarios and revised.performance == old.performance
    assert revised.rules == old.rules
    assert old.attraction.particles is False
    draft.engine = "canvas2d"
    with pytest.raises(ValueError):
        preserve_play(old, draft)
    with pytest.raises(ValidationError):
        FrozenPlan(
            **specimen(),
            schema_version=1,
            devices=list(DEVICES),
            constraints=[],
            motion_base=uuid4(),
        )
    with pytest.raises(ValidationError):
        Body(xyz=(0, float("inf"), 0), state="free")
    with pytest.raises(ValidationError):
        Body(xyz=(0, 1, 0), state="unsupported")
