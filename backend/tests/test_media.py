"""Real rasterization, generated PCM, service boundary and opt-in commissioning."""

import asyncio
import base64
import io
import os
import wave
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import pytest
from PIL import Image
from sqlalchemy import select

from app.ai.gateway import Gateway, Reply
from app.ai.images import request_image
from app.config import Settings, get_settings
from app.db.models import Asset, Operation, Task
from app.errors import AppError
from app.harness.context import Harness
from app.production import handlers
from app.production.assets import original, store_bytes
from app.production.media import Effect, Illustration, decode_image, draw, synthesize
from app.production.spec import Blueprint
from app.runtime import active_settings
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.worker import Worker
from tests.test_live_model import solid
from tests.test_planning import planning_task, specimen
from tests.test_workflow import command


def test_render_originals_and_verify_digest(tmp_path):
    spec = Illustration(
        shapes=[
            dict(
                kind="ellipse",
                points=[80, 80, 920, 920],
                fill="#FFCC44",
                outline="#3F1263",
                width=50,
            )
        ]
    )
    image = draw(spec, 120, 140)
    with Image.open(io.BytesIO(image)) as img:
        assert (
            img.size == (120, 140)
            and img.getpixel((0, 0))[-1] == 0
            and img.getpixel((60, 65))[0] == 255
        )
    path, digest = store_bytes(tmp_path, image, "png")
    assert store_bytes(tmp_path, image, "png") == (path, digest)
    asset = Asset(path=path, digest=digest, permitted=True, usage_terms="local")
    assert original(tmp_path, asset).read_bytes() == image
    asset.permitted = False
    with pytest.raises(AppError, match="许可"):
        original(tmp_path, asset)
    asset.permitted = True
    (tmp_path / path).write_bytes(b"broken")
    with pytest.raises(AppError, match="摘要"):
        original(tmp_path, asset)
    with pytest.raises(AppError):
        decode_image(b"bad")


def test_audio_is_repeatable():
    effect = Effect(
        layers=[
            dict(signal="noise", start_hz=600, end_hz=88, offset_ms=10, length_ms=70, volume=0.3)
        ]
    )
    sound = synthesize(effect, "test")
    assert sound == synthesize(effect, "test") and sound != synthesize(effect, "other")
    with wave.open(io.BytesIO(sound)) as wav:
        assert wav.getframerate() == 24000 and wav.getnframes() == 1920
        assert any(wav.readframes(1920))


def test_remote_image_receipt_and_error():
    config = Settings(
        _env_file=None,
        image_base_url="https://provider.invalid/v1",
        image_model="example",
        image_api_key="testing",
        image_cost=1,
        image_usage_terms="approved",
    )
    op = uuid4()

    def reply(request):
        assert request.headers["Idempotency-Key"] == str(op)
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(solid(0)).decode()}]},
            headers={"x-request-id": "ext1"},
        )

    data, ref = asyncio.run(
        request_image(config, op, "sprite", transport=httpx.MockTransport(reply))
    )
    assert ref == "ext1" and decode_image(data, (64, 64)).startswith(b"\x89PNG")
    with pytest.raises(AppError, match="禁止直接重发"):
        asyncio.run(
            request_image(
                config,
                op,
                "sprite",
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        200, json={"data": [{"url": "https://invalid.invalid"}]}
                    )
                ),
            )
        )


def assets_worker(engine, sessions, ideas, settings, items):
    from app.production.planning import freeze

    async def plan(ctx):
        return freeze(ctx, Blueprint.model_validate({**specimen(), "assets": items}))

    with sessions.begin() as db:
        key = planning_task(db, ideas[0])
    with checkpoints(engine, schema=None) as saver:
        worker = Worker(Workflow(Harness(sessions, settings, {**handlers(), "plan": plan}), saver))
        assert asyncio.run(worker.once())
        with sessions() as db:
            gate = db.get(Task, key).resume_data["gate_id"]
        assert command(sessions, key, "approve", gate_id=gate)["status"] == "applied"
        assert asyncio.run(worker.once())
        assert asyncio.run(worker.once())
    return key


def test_paid_invalid_asset_retries_only_that_design(
    engine, sessions, ideas, tmp_path, monkeypatch
):
    calls = []
    settings = Settings(
        _env_file=None,
        data_root=tmp_path,
        llm_model="test",
        llm_base_url="https://test.invalid/v1",
        llm_api_key="fixture",
    )
    valid = Illustration(
        shapes=[
            dict(
                kind="ellipse",
                points=[40, 40, 960, 960],
                fill="#FFFFFF",
                outline="#AB1234",
                width=20,
            )
        ]
    )

    async def service(self, messages, **kwargs):
        key = kwargs["operation_id"]
        calls.append(key)
        return Reply(
            text="{}" if len(calls) == 2 else valid.model_dump_json(),
            calls=[],
            model="test",
            provider_id=str(key),
            input_tokens=7,
            output_tokens=3,
        )

    monkeypatch.setattr(Gateway, "complete", service)
    items = [
        dict(key=name, description=name, method="draw", phase="prototype", width=80, height=80)
        for name in ("first", "second")
    ]
    key = assets_worker(engine, sessions, ideas, settings, items)
    with sessions() as db:
        task = db.get(Task, key)
        assert task.status == "needs_review" and "second" in task.reason, task.reason
        step = task.step_no
        assert len(calls) == 2 and db.get(Operation, calls[1]).status == "succeeded"
    assert command(sessions, key, "resolve", text="仅重新生成第二项")["task_status"] == "queued"
    with checkpoints(engine, schema=None) as saver:
        worker = Worker(Workflow(Harness(sessions, settings, handlers()), saver))
        assert asyncio.run(worker.once())
    with sessions() as db:
        task = db.get(Task, key)
        assert (task.status, task.stage, task.step_no) == ("queued", "develop", step + 1), (
            task.reason
        )
        assert len(calls) == len(set(calls)) == 3
        assert [db.get(Operation, k).op_key for k in calls] == [
            "model:asset:first",
            "model:asset:second",
            f"model:asset:second:retry:{calls[1]}",
        ]
        assert sum(db.get(Operation, k).actual_cost for k in calls) == 30


def test_only_required_licensed_assets_are_reused(engine, sessions, ideas, tmp_path):
    path, digest = store_bytes(tmp_path, solid(2), "png")
    with sessions.begin() as db:
        asset = Asset(
            path=path, digest=digest, source="fixture", usage_terms="permitted", permitted=True
        )
        db.add(asset)
        db.flush()
    spec = dict(
        key="ball",
        description="球",
        method="reuse",
        phase="prototype",
        reference=str(asset.id),
        width=96,
        height=96,
    )
    key = assets_worker(
        engine,
        sessions,
        ideas,
        Settings(_env_file=None, data_root=tmp_path),
        [spec, {**spec, "key": "other", "phase": "polish", "reference": str(uuid4())}],
    )
    with sessions() as db:
        task = db.get(Task, key)
        assert task.stage == "develop", task.reason
        assert not db.scalar(select(Operation))


@pytest.mark.skipif(os.getenv("H5_LIVE_MODEL") != "1", reason="opt-in provider calls")
def test_real_draw_and_sfx(engine, sessions, ideas, tmp_path):
    items = [
        dict(
            key="kitten",
            description="圆头橘色小猫正面头像，短耳、黑亮圆眼、奶白腮，蓝紫描边，纸艺质感",
            method="draw",
            phase="prototype",
            width=240,
            height=240,
        ),
        dict(
            key="pop",
            description="小猫成功入窝时柔和清脆的气泡音",
            method="sfx",
            phase="prototype",
            width=1,
            height=1,
        ),
    ]
    key = assets_worker(
        engine,
        sessions,
        ideas,
        active_settings(get_settings()).model_copy(update={"data_root": tmp_path}),
        items,
    )
    with sessions() as db:
        row = db.get(Task, key)
        assert row.stage == "develop", row.reason
        records = list(db.scalars(select(Asset)))
        assert len(records) == 2
        for asset in records:
            path = original(tmp_path, asset)
            if output := os.getenv("H5_SCREENSHOTS"):
                Path(output).mkdir(parents=True, exist_ok=True)
                (Path(output) / ("generated" + path.suffix)).write_bytes(path.read_bytes())
            assert asset.operation_id and path.stat().st_size > 200
