"""Local-only provider credentials, real network probes and durable configuration isolation."""

import asyncio
import base64
import json
import multiprocessing
import shutil
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from uuid import uuid4

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError

from app.ai.diagnostics import list_models
from app.ai.gateway import prompt
from app.ai.images import request_image
from app.config import Settings
from app.credentials import protect, unprotect
from app.db.connection import build_engine
from app.db.models import Event, Operation, Task, TaskSettings
from app.db.tasks import start_idea_batch
from app.errors import AppError
from app.harness.actions import model_call, reserve, settle
from app.harness.context import Context, Harness
from app.harness.files import fingerprint
from app.main import create_app
from app.providers import Options
from app.runtime import active_settings, location, read_runtime
from app.task_settings import for_task
from app.workflow.checkpoints import checkpoints
from app.workflow.graph import Workflow
from app.workflow.reconciliation import reconcile, recover_receipts
from app.workflow.transitions import fail_step
from app.workflow.worker import Worker
from tests.provider_server import FIRST, IMAGE, SECOND, provider_server
from tests.test_workflow import command, plan, recommend

URL = "/api/system/providers"


def config(tmp_path, base="https://provider.invalid"):
    return Settings(
        _env_file=None,
        data_root=tmp_path,
        llm_base_url=base + "/one/v1",
        llm_api_key=FIRST,
        llm_model="text-alpha",
        llm_vision_model="vision-beta",
        llm_receipt_path="receipts/",
        llm_timeout=45,
        llm_transport="httpx",
    )


def edit(view):
    book = view["book"]
    for row in book["llm"] + book["image"]:
        row.pop("key_hint", None)
    return {"book": book, "revision": view["revision"]}


def connection(view, kind="llm", **kwargs):
    profile = view["book"][kind][0]
    return {
        "revision": view["revision"],
        "connection": {
            "kind": kind,
            "id": profile["id"],
            "base_url": profile["base_url"],
            "model": profile[kind + "_model"],
            "transport": profile[kind + "_transport"],
            **kwargs,
        },
    }


def test_sealed_bytes_bound_to_purpose_and_corruption():
    data = protect(FIRST.encode(), "workspace")
    assert FIRST.encode() not in data and data != protect(FIRST.encode(), "workspace")
    assert unprotect(data, "workspace").decode() == FIRST
    for blob, purpose in [(data, "task/something"), (data[:-10], "workspace")]:
        with pytest.raises(AppError) as caught:
            unprotect(blob, purpose)
        assert caught.value.code == "vault_read"


def test_legacy_import_and_switching_require_matching_credentials(engine, tmp_path, capsys):
    initial = config(tmp_path)
    file = location(initial)
    file.parent.mkdir()
    legacy = Options.from_settings(initial).model_copy(
        update={"worker_count": 3, "llm_model": "old"}
    )
    file.write_text(legacy.model_dump_json(), encoding="utf-8")
    with TestClient(create_app(settings=initial, engine=engine)) as api:
        response = api.get(URL)
        assert response.headers["cache-control"] == "no-store"
        data = response.json()
        assert data["source"] == "legacy" and data["book"]["controls"]["worker_count"] == 3
        assert data["book"]["llm"][0]["key_hint"] == "•••• 8123"
        assert "api_key" not in response.text and FIRST not in response.text
        assert "provider.invalid" not in api.get("/api/system/settings").text
        assert api.get(URL, headers={"Origin": "null"}).status_code == 403
        update = edit(data)
        old = update["book"]["llm"][0]
        new = {
            **old,
            "name": "新服务",
            "id": str(uuid4()),
            "llm_model": "chat-2",
            "base_url": "https://other.invalid/v1/",
            "api_key": SECOND,
        }
        update["book"]["llm"].insert(0, new)
        update["book"]["image"][0].update(
            base_url="https://paint.invalid/v1",
            api_key=IMAGE,
            image_model="draw",
            image_cost="0.12",
            image_unit="CNY",
            image_usage_terms="test usage",
        )
        response = api.post(URL, json=update)
        assert response.status_code == 200, response.text
        saved = response.json()
        assert saved["source"] == "saved" and saved["configured"] and saved["image_configured"]
        assert api.post(URL, json=update).status_code == 409
        assert api.get("/api/overview").json()["model"] == "chat-2"
        # A process restart and changes to the bootstrap configuration cannot overwrite a save.
        new_base = Settings(_env_file=None, data_root=tmp_path)
        active = active_settings(new_base)
        assert active.llm_base_url == "https://other.invalid/v1"
        assert active.llm_api_key.get_secret_value() == SECOND
        assert active.image_api_key.get_secret_value() == IMAGE and active.image_cost == Decimal(
            "0.12"
        )
        assert active.worker_count == 3
        for secret in (FIRST, SECOND, IMAGE):
            assert secret not in response.text and secret not in repr(read_runtime(initial))
            assert secret.encode() not in file.read_bytes()
            assert secret.encode() not in base64.b64decode(
                json.loads(file.read_bytes())["protected"]
            )
        inactive = connection(saved, id=old["id"], base_url=old["base_url"])
        assert api.post(URL + "/models", json=inactive).json()["error"]["code"] == "confirm_key"
        switch = edit(saved)
        switch["book"]["llm"].reverse()
        assert api.post(URL, json=switch).json()["error"]["code"] == "confirm_key"
        switch["book"]["llm"][0]["confirm_key"] = True
        res = api.post(URL, json=switch)
        assert res.status_code == 200
        assert active_settings(initial).llm_api_key.get_secret_value() == FIRST
        assert active_settings(initial).llm_model == "old"
        deleting = edit(res.json())
        deleting["book"]["llm"].pop()
        assert api.post(URL, json=deleting).json()["error"]["code"] == "provider_removed"
        deleting["removed"] = [new["id"]]
        res = api.post(URL, json=deleting)
        assert res.status_code == 200 and len(res.json()["book"]["llm"]) == 1
        reset = edit(res.json())
        reset["book"]["image"][0]["clear_key"] = True
        assert not api.post(URL, json=reset).json()["image_configured"]
        assert not active_settings(initial).image_api_key
        file.write_text('{"version":2,"protected":"AQIDBA=="}')
        assert api.get(URL).json()["error"]["code"] == "vault_read"
        assert api.post(URL, json=reset).status_code == 503
    out = capsys.readouterr()
    assert all(secret not in out.out + out.err for secret in (FIRST, SECOND, IMAGE))


def test_disallow_key_reuse_across_roots_or_kinds(tmp_path, engine):
    base = config(tmp_path)
    with TestClient(create_app(settings=base, engine=engine)) as api, provider_server() as server:
        view = api.get(URL).json()
        body = connection(view, base_url=server.base, confirm_key=True)
        for path, extra in [
            ("/models", {}),
            ("/test", {"target": "text", "confirm_cost": True}),
        ]:
            resp = api.post(URL + path, json={**body, **extra})
            assert resp.status_code == 422 and resp.json()["error"]["code"] == "key_required"
        other = connection(view, "image", id=view["book"]["llm"][0]["id"], base_url=server.base)
        assert api.post(URL + "/models", json=other).status_code == 422
        changed = edit(view)
        row = changed["book"]["llm"][0]
        row.update(base_url=server.base, confirm_key=True)
        assert api.post(URL, json=changed).json()["error"]["code"] == "key_required"
        for url in [
            "http://remote.invalid/v1",
            "https://abc:q@x",
            "https://a/v1?k=" + FIRST,
            "https://a:0",
            "https://a:/",
            "https://a:70000",
            "https://a/v1/../admin",
            "https://a/#xyz",
            "https://a/%2e%2e/b",
            "https://a\\b",
            "http://127.0.0.1.x",
        ]:
            row.update(base_url=url, api_key=SECOND)
            failure = api.post(URL, json=changed)
            assert (
                failure.status_code == 422
                and FIRST not in failure.text
                and SECOND not in failure.text
            )
        row.update(base_url=server.base, api_key="secret\nheader")
        assert api.post(URL, json=changed).json()["error"]["code"] == "provider_key"
        row.update(api_key=SECOND, name=SECOND)
        assert api.post(URL, json=changed).json()["error"]["code"] == "key_in_field"
        assert not server.requests and not location(base).exists()
        assert FIRST not in api.post(URL, json={FIRST: FIRST}).text


@pytest.mark.parametrize(
    "method",
    [
        "httpx",
        pytest.param(
            "curl",
            marks=pytest.mark.skipif(not shutil.which("curl"), reason="requires system curl"),
        ),
    ],
)
def test_loopback_discovery_text_vision_and_image_are_real_calls(tmp_path, method, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    with provider_server() as service:
        base = config(tmp_path, service.base)
        with TestClient(create_app(settings=base)) as api:
            view = api.get(URL).json()
            llm = connection(view, transport=method, vision="vision-beta")
            image = connection(
                view,
                "image",
                base_url=service.base + "/paint/v1",
                api_key=IMAGE,
                model="paint-one",
                transport=method,
            )
            for body in (llm, image):
                response = api.post(URL + "/models", json=body)
                assert response.status_code == 200, response.text
                assert response.json()["models"] == ["paint-one", "text-alpha", "vision-beta"]
                assert response.json()["elapsed_ms"] >= 0
            for name, body in [("text", llm), ("vision", llm), ("image", image)]:
                probe = {**body, "target": name}
                if name == "vision":
                    # A user may test the vision model before choosing a text model.
                    probe["connection"] = {**body["connection"], "model": ""}
                refused = api.post(URL + "/test", json=probe)
                assert refused.json()["error"]["code"] == "probe_cost"
                result = api.post(URL + "/test", json={**probe, "confirm_cost": True})
                assert result.status_code == 200 and result.json()["message"], result.text
                assert not any(key in result.text for key in (FIRST, IMAGE))
            assert [(path, key, body.get("model")) for path, key, body in service.requests] == [
                ("/one/v1/models", FIRST, None),
                ("/paint/v1/models", IMAGE, None),
                ("/one/v1/chat/completions", FIRST, "text-alpha"),
                ("/one/v1/chat/completions", FIRST, "vision-beta"),
                ("/paint/v1/images/generations", IMAGE, "paint-one"),
            ]
            assert not location(base).exists()


def test_probe_errors_are_specific_sanitised_and_never_follow_redirects(tmp_path, capsys):
    with provider_server() as service, TestClient(create_app(settings=config(tmp_path))) as api:
        view = api.get(URL).json()
        for path, target, expected in [
            ("error", "models", "认证失败"),
            ("error", "text", "401"),
            ("error", "image", "401"),
            ("redirect", "models", "重定向"),
            ("redirect", "text", "重定向"),
            ("redirect", "image", "重定向"),
            ("quota", "text", "账户额度"),
            ("quota", "models", "账户额度"),
            ("quota", "image", "账户额度"),
            ("limit", "models", "频率限制"),
            ("limit", "image", "频率限制"),
            ("malformed", "image", "访问被拒绝"),
            ("oversized", "models", "请求被拒绝"),
            ("absent", "text", "模型不存在"),
            ("absent", "image", "模型不存在"),
            ("broken", "models", "格式"),
            ("empty", "models", "手动填写"),
            ("broken", "image", "b64_json"),
            ("broken", "text", "流式"),
            ("blind", "vision", "颜色"),
            ("slow", "models", "超时"),
            ("slow", "text", "超时"),
            ("slow", "image", "超时"),
        ]:
            draft = connection(
                view,
                "image" if target == "image" else "llm",
                base_url=service.base + "/" + path,
                model="text-alpha",
                vision="vision-beta",
                api_key=SECOND,
            )
            if path == "slow":
                draft["timeout"] = 0.15
            if target == "models":
                response = api.post(URL + "/models", json=draft)
            else:
                response = api.post(
                    URL + "/test", json={**draft, "confirm_cost": True, "target": target}
                )
            assert response.status_code in {502, 504}, (path, target, response.text)
            assert expected in response.json()["error"]["message"], (path, target, response.text)
            assert SECOND not in response.text and service.base not in response.text
        assert all("/leak" not in path for path, _, _ in service.requests)
    captured = capsys.readouterr()
    assert SECOND not in captured.out + captured.err


def test_model_list_size_network_errors_and_manual_formats(tmp_path):
    base = config(tmp_path)

    def fail(request):
        raise httpx.ConnectError("CERTIFICATE_VERIFY_FAILED:" + FIRST)

    with pytest.raises(AppError, match="证书") as tls:
        asyncio.run(list_models(base, "llm", transport=httpx.MockTransport(fail)))
    assert FIRST not in str(tls.value)
    with pytest.raises(AppError, match="2 MiB"):
        asyncio.run(
            list_models(
                base,
                "llm",
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(200, content=b"x" * 2_100_000)
                ),
            )
        )
    result = asyncio.run(
        list_models(
            base,
            "llm",
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, json={"models": ["manual", {"name": "test/model:free"}, "manual"]}
                )
            ),
        )
    )
    assert result["models"] == ["manual", "test/model:free"]


def _save_in_api_process(url, initial, changes):
    """An independent API process writes the encrypted file consumed by the live Worker."""
    assert "search_path=h5_test_" in url.query["options"]
    assert initial.llm_base_url.startswith("http://127.0.0.1:")
    engine = build_engine(url)
    try:
        with TestClient(create_app(settings=initial, engine=engine)) as api:
            saved = api.post(URL, json=changes)
            assert saved.status_code == 200, saved.text
    finally:
        engine.dispose()


def test_running_job_across_switch_pause_resume_new_process_and_receipts(
    engine,
    sessions,
    ideas,
    tmp_path,
):
    with provider_server() as server:
        initial = config(tmp_path, server.base)
        initial.price_currency = "CNY"
        initial.input_per_million = Decimal("3")
        initial.output_per_million = Decimal("5")
        initial.image_base_url = server.base + "/pictures/v1"
        initial.image_model = "paint-one"
        initial.image_api_key = initial.llm_api_key
        initial.image_cost = Decimal("1")
        initial.image_unit = "CNY"
        initial.image_usage_terms = "test credential"
        with sessions.begin() as db:
            (old,) = start_idea_batch(db, uuid4(), ideas[:1], currency="CNY")

        async def evaluate(ctx):
            await model_call(ctx, "choice", prompt("select", "game"))
            return await recommend(ctx)

        async def planning(ctx):
            assert ctx.settings.llm_model == "text-alpha"
            assert ctx.settings.llm_timeout == 45 and ctx.settings.step_timeout == 900
            assert ctx.settings.image_model == "paint-one" and ctx.settings.image_cost == 1
            await model_call(ctx, "design", prompt("design", "game"))
            await request_image(ctx.settings, uuid4(), "test")
            return await plan(ctx)

        def runner(saver, settings):
            harness = Harness(
                sessions, settings, {"evaluate": evaluate, "plan": planning, "assets": planning}
            )
            return Worker(Workflow(harness, saver))

        with (
            checkpoints(engine, schema=None) as saver,
            ThreadPoolExecutor(max_workers=1) as pool,
            TestClient(create_app(settings=initial, engine=engine)) as api,
        ):
            server.wait.set()
            worker = runner(saver, initial)
            done = pool.submit(asyncio.run, worker.once())
            assert server.accepted.wait(20)
            # The old HTTP call is open when the initial profile is replaced and deleted.
            changes = edit(api.get(URL).json())
            book = changes["book"]
            changes["removed"] = [book["llm"][0]["id"]]
            book["llm"][0].update(
                name="替代服务",
                id=str(uuid4()),
                base_url=server.base + "/two/v1",
                api_key=SECOND,
                llm_model="text-two",
                input_per_million="42",
            )
            book["image"][0].update(
                base_url=server.base + "/pictures-alt/v1",
                api_key=IMAGE,
                image_model="paint-two",
                image_cost="9",
            )
            book["controls"].update(llm_timeout=32, step_timeout=600)
            writer = multiprocessing.get_context("spawn").Process(
                target=_save_in_api_process, args=(engine.url, initial, changes)
            )
            writer.start()
            try:
                writer.join(timeout=25)
                assert writer.exitcode == 0 and not done.done()
                assert api.get("/api/overview").json()["model"] == "text-two"
            finally:
                server.release.set()
                if writer.is_alive():
                    writer.kill()
                    writer.join(timeout=10)
                writer.close()
            assert done.result(timeout=30)
            assert command(sessions, old, "pause")["task_status"] == "paused"
            with sessions.begin() as db:
                (new,) = start_idea_batch(db, uuid4(), ideas[1:], currency="CNY")
            # No Worker restart or polling interval is needed for an unclaimed task.
            assert asyncio.run(worker.once())
            assert command(sessions, new, "pause")["task_status"] == "paused"
            assert command(sessions, old, "resume")["task_status"] == "queued"

        restarted = Settings(_env_file=None, data_root=tmp_path)
        with checkpoints(engine, schema=None) as saver:
            worker = runner(saver, restarted)
            assert asyncio.run(worker.once())
            with sessions() as db:
                job = db.get(Task, old)
                assert job.stage == "assets", job.reason
                assert for_task(db, restarted, new).llm_model == "text-two"
                assert for_task(db, restarted, new).image_api_key.get_secret_value() == IMAGE
                assert all(
                    FIRST.encode() not in data and SECOND.encode() not in data
                    for data in db.scalars(select(TaskSettings.protected))
                )
                assert FIRST not in str(list(db.scalars(select(Event.payload))))
                amounts = list(
                    db.scalars(select(Operation.actual_cost).where(Operation.task_id == old))
                )
                assert amounts == [Decimal("0.000036")] * 2
                assert db.scalar(
                    select(Operation.actual_cost).where(Operation.task_id == new)
                ) == Decimal("0.000309")
            assert [(path, key) for path, key, _ in server.requests] == [
                ("/one/v1/chat/completions", FIRST),
                ("/two/v1/chat/completions", SECOND),
                ("/one/v1/chat/completions", FIRST),
                ("/pictures/v1/images/generations", FIRST),
            ]
            # A late operation is reconciled using the deleted account and original receipt URL.
            claim = worker.claim()
            ctx = Context.load(sessions, restarted, claim)
            vendor = f"chat:{fingerprint(initial.llm_base_url)[:16]}:text-alpha"
            ticket = reserve(ctx, "model:late", vendor, "a" * 64, Decimal(1))
            settle(ctx, ticket, "submitted", result={"request": {"unit": "CNY", "tools": []}})
            fail_step(sessions, claim, AppError(504, "timeout", "服务超时"))
        assert asyncio.run(reconcile(sessions, restarted, ticket.id))["source"] == "unconfirmed"
        assert server.requests[-1][:2] == (f"/one/v1/receipts/{ticket.id}", FIRST)
        assert command(sessions, old, "cancel")["task_status"] == "cancelled"
        assert command(sessions, new, "cancel")["task_status"] == "cancelled"
        asyncio.run(recover_receipts(sessions, restarted, remote=False))
        with sessions() as db:
            assert db.get(TaskSettings, old) is not None
            assert db.get(TaskSettings, new) is None


def test_simultaneous_editor_updates_are_serialized(tmp_path, engine):
    base = config(tmp_path)
    with TestClient(create_app(settings=base, engine=engine)) as api:
        changes = [edit(api.get(URL).json()), edit(api.get(URL).json())]
        for body, secret in zip(changes, [SECOND, IMAGE], strict=True):
            body["book"]["llm"][0]["api_key"] = secret
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda item: api.post(URL, json=item), changes))
        assert sorted(r.status_code for r in results) == [200, 409]
        winner = next(i for i, r in enumerate(results) if r.status_code == 200)
        assert active_settings(base).llm_api_key.get_secret_value() == (SECOND, IMAGE)[winner]


def test_prevent_visible_credentials_across_services_and_old_api(engine, tmp_path):
    base = config(tmp_path)
    with TestClient(create_app(settings=base, engine=engine)) as api:
        body = edit(api.get(URL).json())
        body["book"]["image"][0]["image_usage_terms"] = "copied " + FIRST
        body["book"]["llm"][0]["api_key"] = SECOND
        response = api.post(URL, json=body)
        assert response.json()["error"]["code"] == "key_in_field"
        assert FIRST not in response.text and SECOND not in response.text
        settings = api.get("/api/system/settings").json()
        response = api.post(
            "/api/system/settings",
            json={
                "revision": settings["revision"],
                "options": {**settings["options"], "llm_model": FIRST},
            },
        )
        assert response.json()["error"]["code"] == "key_in_field"
        assert FIRST not in response.text and not location(base).exists()


def test_image_alternates_are_independent_and_disabled_secrets_never_reach_tasks(engine, tmp_path):
    with provider_server() as service:
        base = config(tmp_path, service.base)
        with TestClient(create_app(settings=base, engine=engine)) as api:
            body = edit(api.get(URL).json())
            image = body["book"]["image"][0]
            image.update(
                base_url=service.base + "/paint/v1",
                api_key=IMAGE,
                image_cost="0.12",
                image_model="paint-one",
                image_usage_terms="licensed for testing",
                image_unit="CNY",
            )
            alternate = {
                **image,
                "id": str(uuid4()),
                "name": "第二家图片服务",
                "base_url": service.base + "/paint-alt/v1",
                "api_key": SECOND,
                "image_model": "paint-two",
                "image_cost": "0.25",
                "image_usage_terms": "test rights",
            }
            body["book"]["image"].append(alternate)
            saved = api.post(URL, json=body).json()
            assert len(saved["book"]["image"]) == 2
            assert active_settings(base).image_api_key.get_secret_value() == IMAGE
            inactive = connection(
                saved, "image", id=alternate["id"], base_url=alternate["base_url"]
            )
            assert api.post(URL + "/models", json=inactive).json()["error"]["code"] == "confirm_key"
            assert not service.requests
            inactive["connection"]["confirm_key"] = True
            assert api.post(URL + "/models", json=inactive).status_code == 200
            assert service.requests == [("/paint-alt/v1/models", SECOND, {})]
            switch = edit(saved)
            switch["book"]["image"].reverse()
            assert api.post(URL, json=switch).json()["error"]["code"] == "confirm_key"
            switch["book"]["image"][0]["confirm_key"] = True
            active = api.post(URL, json=switch).json()
            current = active_settings(base)
            assert current.llm_api_key.get_secret_value() == FIRST
            assert current.image_api_key.get_secret_value() == SECOND
            assert current.image_model == "paint-two" and current.image_cost == Decimal("0.25")
            assert current.image_usage_terms == "test rights"
            disable = edit(active)
            disable["book"]["image"][0]["enabled"] = False
            disabled = api.post(URL, json=disable).json()
            assert not disabled["image_configured"] and disabled["configured"]
            selected = read_runtime(base).book.selected()
            assert len(selected.image) == 1 and not selected.image[0].key
            assert not active_settings(base).image_api_key
            enable = edit(disabled)
            enable["book"]["image"][0]["enabled"] = True
            assert api.post(URL, json=enable).json()["error"]["code"] == "confirm_key"
            enable["book"]["image"][0]["confirm_key"] = True
            assert api.post(URL, json=enable).json()["image_configured"]
            assert active_settings(base).image_api_key.get_secret_value() == SECOND


def test_failed_database_commit_cannot_publish_new_settings(engine, tmp_path, sessions, ideas):
    from tests.test_receipts import submitted

    ctx, _ = submitted(sessions, ideas, tmp_path)
    base = ctx.settings
    with TestClient(create_app(settings=base, engine=engine)) as api:
        body = edit(api.get(URL).json())
        body["book"]["llm"][0]["api_key"] = SECOND

        def reject_commit(connection):
            raise SQLAlchemyError("simulated database failure")

        event.listen(engine, "commit", reject_commit)
        try:
            response = api.post(URL, json=body)
        finally:
            event.remove(engine, "commit", reject_commit)
        assert response.json()["error"]["code"] == "settings_database"
        assert not location(base).exists() and not list(location(base).parent.glob("*.pending"))
        with sessions() as db:
            assert db.get(TaskSettings, ctx.claim.task_id) is None
        assert api.post(URL, json=body).status_code == 200
        with sessions() as db:
            assert for_task(db, base, ctx.claim.task_id).llm_api_key == base.llm_api_key
        assert active_settings(base).llm_api_key.get_secret_value() == SECOND


def test_directed_first_claim_after_an_edit_only_pins_the_requested_task(
    engine, sessions, ideas, tmp_path
):
    base = config(tmp_path)
    with sessions.begin() as db:
        other, selected = start_idea_batch(db, uuid4(), ideas)
    with (
        checkpoints(engine, schema=None) as saver,
        TestClient(create_app(settings=base, engine=engine)) as api,
    ):
        worker = Worker(Workflow(Harness(sessions, base, {"evaluate": recommend}), saver))
        changes = edit(api.get(URL).json())
        changes["book"]["llm"][0].update(api_key=SECOND, llm_model="directed")
        assert api.post(URL, json=changes).status_code == 200
        claim = worker.claim(task_id=selected)
        assert claim.task_id == selected and worker.claim(task_id=selected) is None
        with sessions() as db:
            assert db.get(Task, other).status == "queued"
            assert db.get(TaskSettings, other) is None
            chosen = for_task(db, base, selected)
            assert (
                chosen.llm_model == "directed" and chosen.llm_api_key.get_secret_value() == SECOND
            )


def test_review_can_explicitly_adopt_repaired_config_only_after_reconciliation(
    engine, sessions, ideas, tmp_path
):
    base = Settings(_env_file=None, data_root=tmp_path)
    with sessions.begin() as db:
        (task_id,) = start_idea_batch(db, uuid4(), ideas[:1])
    route = f"/api/tasks/{task_id}/commands"

    async def check_model(ctx):
        ctx.gateway.model_for(False)
        return await recommend(ctx)

    with (
        checkpoints(engine, schema=None) as saver,
        TestClient(create_app(settings=base, engine=engine)) as api,
    ):
        worker = Worker(
            Workflow(Harness(sessions, base, {"evaluate": check_model, "plan": plan}), saver)
        )
        assert asyncio.run(worker.once())
        current = api.get(URL).json()
        initial = current["revision"]
        change = edit(current)
        change["book"]["llm"][0].update(
            base_url="https://provider.invalid/v1", api_key=FIRST, llm_model="new"
        )
        revision = api.post(URL, json=change).json()["revision"]
        with sessions() as db:
            assert db.get(Task, task_id).status == "needs_review"
            assert not for_task(db, base, task_id).model_configured
        message = {"command_id": str(uuid4()), "kind": "resolve", "req_no": 1, "text": "已修正配置"}
        assert api.post(route, json={**message, "settings_revision": initial}).status_code == 409
        assert api.post(route, json=message).json()["task_status"] == "queued"
        assert asyncio.run(worker.once())
        with sessions() as db:
            assert db.get(Task, task_id).status == "needs_review"
        updated = {**message, "command_id": str(uuid4()), "settings_revision": revision}
        receipt = api.post(route, json=updated)
        assert receipt.json()["task_status"] == "queued", receipt.text
        assert api.post(route, json=updated).json() == receipt.json()
        assert asyncio.run(worker.once())
        with sessions() as db:
            assert db.get(Task, task_id).stage == "plan"
            assert for_task(db, base, task_id).llm_api_key.get_secret_value() == FIRST
            assert (
                len(list(db.scalars(select(Event).where(Event.kind == "task.settings_changed"))))
                == 1
            )
        claim = worker.claim()
        ctx = Context.load(sessions, base, claim)
        ticket = reserve(ctx, "model:check", "chat:untouched:new", "a" * 64, Decimal(1))
        settle(ctx, ticket, "submitted", result={"request": {"unit": "TOK", "tools": []}})
        fail_step(sessions, claim, AppError(504, "timeout", "服务超时"))
        change = edit(api.get(URL).json())
        change["book"]["llm"][0]["api_key"] = SECOND
        latest = api.post(URL, json=change).json()["revision"]
        denied = api.post(
            route, json={**message, "command_id": str(uuid4()), "settings_revision": latest}
        )
        assert denied.json()["status"] == "rejected"
        with sessions() as db:
            assert for_task(db, base, task_id).llm_api_key.get_secret_value() == FIRST


def test_legacy_first_save_pins_old_receipt_and_does_not_touch_other_users(
    engine, sessions, ideas, tmp_path, monkeypatch
):
    from tests.test_receipts import submitted

    ctx, ticket = submitted(sessions, ideas, tmp_path)
    base = ctx.settings
    with TestClient(create_app(settings=base, engine=engine)) as api:
        view = api.get(URL).json()
        modified = edit(view)
        modified["book"]["llm"][0].update(api_key=SECOND, llm_model="updated")
        with monkeypatch.context() as m:

            def failed_write(*args, **kwargs):
                raise PermissionError("disk unavailable")

            m.setattr("app.runtime.atomic_write", failed_write)
            assert api.post(URL, json=modified).status_code == 503
        assert not location(base).exists()
        with sessions() as db:
            assert not db.get(TaskSettings, ctx.claim.task_id)
        assert api.post(URL, json=modified).status_code == 200
        assert active_settings(base).llm_api_key.get_secret_value() == SECOND
        calls = []

        def boundary(request):
            calls.append(request.headers["authorization"])
            return httpx.Response(202)

        asyncio.run(
            reconcile(
                sessions, active_settings(base), ticket.id, transport=httpx.MockTransport(boundary)
            )
        )
        assert calls == ["Bearer for-test"]
    with TestClient(
        create_app(settings=base, engine=engine), client=("192.0.2.10", 1001)
    ) as remote:
        assert remote.get(URL).status_code == 403
