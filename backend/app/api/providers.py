"""Local settings editor. Never return, cache or log a supplied or decrypted API key."""

import asyncio
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import Field, SecretStr

from app.ai import diagnostics
from app.ai.gateway import Record
from app.api.dependencies import sessions_for
from app.config import Settings
from app.errors import AppError
from app.providers import Name, Provider, Providers, Revision, Transport
from app.runtime import Runtime, read_runtime, save_providers
from app.workflow.pool import capacity


def local_editor(request: Request):
    if not request.client or request.client.host not in {"127.0.0.1", "::1", "testclient"}:
        raise AppError(403, "provider_local", "供应商配置仅允许从本机工作台访问")


router = APIRouter(
    prefix="/system/providers", tags=["management"], dependencies=[Depends(local_editor)]
)


class Changes(Record):
    revision: Revision
    book: Providers
    removed: set[UUID] = Field(default_factory=set, max_length=64)


class Connection(Provider):
    """Only the connection fields of an unsaved draft are needed to run a probe."""

    kind: Literal["llm", "image"]
    name: str = "连接测试"
    transport: Transport
    model: Name = ""
    vision: Name = ""


class Discovery(Record):
    revision: Revision
    connection: Connection
    timeout: Annotated[float, Field(gt=0, le=1800)] = 30

    def resolve(self, base: Settings) -> Settings:
        runtime = read_runtime(base)
        runtime.check(self.revision)
        draft = self.connection
        entries = getattr(runtime.book, draft.kind)
        prior = next((item for item in entries if item.id == draft.id), None)
        profile = draft.resolve(
            prior, switching=draft.id != entries[0].id or not entries[0].enabled
        )
        if not profile.base_url or not profile.key:
            raise AppError(422, "provider_incomplete", "请先填写 Base URL 和 API Key")
        # Start with no inherited secrets for the other service.
        settings = base.model_copy(
            update={
                "llm_base_url": "",
                "llm_api_key": SecretStr(""),
                "image_base_url": "",
                "image_api_key": SecretStr(""),
                "llm_timeout": min(self.timeout, 90 if draft.kind == "image" else 45),
                "llm_vision_model": draft.vision,
                draft.kind + "_base_url": profile.base_url,
                draft.kind + "_api_key": profile.key,
                draft.kind + "_model": draft.model,
                draft.kind + "_transport": draft.transport,
            }
        )
        return settings


class TestRequest(Discovery):
    target: diagnostics.Probe
    confirm_cost: bool = Field(default=False, strict=True)


def _view(base: Settings, runtime: Runtime) -> dict:
    settings = runtime.book.settings(base)
    return {
        "revision": runtime.revision,
        "source": runtime.source,
        "book": runtime.book.public(),
        "configured": settings.model_configured,
        "image_configured": settings.image_configured,
        "capacity": capacity(base),
    }


@router.get("")
def saved_providers(request: Request):
    base = request.app.state.settings
    return _view(base, read_runtime(base))


@router.post("")
def change_providers(request: Request, body: Changes):
    base = request.app.state.settings
    updated = save_providers(sessions_for(request), base, body.revision, body.book, body.removed)
    return _view(base, updated)


@router.post("/models")
async def models(request: Request, body: Discovery):
    settings = await asyncio.to_thread(body.resolve, request.app.state.settings)
    return await diagnostics.list_models(settings, body.connection.kind)


@router.post("/test")
async def probe(request: Request, body: TestRequest):
    if not body.confirm_cost:
        raise AppError(422, "probe_cost", "测试会向供应商实际提交一次请求，请先确认可能产生的费用")
    if (body.connection.kind == "image") != (body.target == "image"):
        raise AppError(422, "probe_kind", "连接与测试类型不匹配")
    model = body.connection.vision if body.target == "vision" else body.connection.model
    if not model:
        raise AppError(422, "probe_model", "请先填写要测试的模型名称")
    settings = await asyncio.to_thread(body.resolve, request.app.state.settings)
    return await diagnostics.test_connection(settings, body.target)
