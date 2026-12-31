"""Read-only model discovery and opt-in calls through the actual production adapters."""

import asyncio
import io
import json
import secrets
import time
from typing import Literal
from uuid import uuid4

import httpx2 as httpx
from PIL import Image

from app.ai.gateway import Gateway, prompt
from app.ai.images import generate_one
from app.ai.transport import SystemTransport, network_cause, response_code
from app.config import Settings, local_provider
from app.errors import AppError
from app.production.media import decode_image
from app.providers import Kind

Probe = Literal["text", "vision", "image"]
_MAX_LIST = 2 * 1024 * 1024
_NETWORK = {
    "timeout": "请求超时，请检查服务负载、网络和请求超时设置",
    "tls": "TLS 握手或证书校验失败，请核对域名、证书和系统代理",
    "dns": "域名解析失败，请检查 Base URL 和 DNS",
    "proxy": "代理连接失败，请检查系统代理或网络设置",
    "curl": "找不到系统 curl，请检查安装或改选 HTTPX",
    "connection": "连接失败，请检查 Base URL、端口、网络和传输方式",
}
_STATUS = {
    400: "请求被拒绝，请核对模型名称及接口参数兼容性",
    401: "认证失败，请检查 API Key 是否正确或已过期",
    402: "服务余额不足，请核对账户与计费状态",
    403: "访问被拒绝，请检查账户权限、模型授权和 IP 限制",
    404: "未找到接口或模型，请检查 Base URL 的版本路径和模型名称",
    405: "服务不支持此请求方式，请检查接口路径",
    407: "代理要求认证，请检查代理配置",
    408: "供应商处理超时，请检查服务状态",
    413: "供应商不接受此大小的请求",
    415: "供应商不支持此请求格式",
    422: "参数校验失败，请检查模型名称和接口兼容性",
    429: "请求受限，请核对速率限制和可用额度",
}
_PROVIDER_CODES = {
    "invalid_api_key": "API Key 无效，请检查密钥和所属供应商",
    "invalid_model": "模型不可用，请检查模型名称和访问权限",
    "model_not_found": "模型不存在或当前密钥无访问权限",
    "insufficient_quota": "账户额度不足，请检查用量和计费状态",
    "rate_limit_exceeded": "已达到请求频率限制，请稍后再试",
    "unsupported_parameter": "模型不支持请求参数，请检查流式输出及接口兼容性",
}


def _failure(*, status: int | None = None, network: str = "", code: str | None = None) -> AppError:
    if status:
        if 300 <= status < 400:
            reason = "服务要求重定向，已阻止转发密钥，请填写最终 API 根地址"
        elif code in _PROVIDER_CODES:
            reason = _PROVIDER_CODES[code]
        elif status >= 500:
            reason = "供应商或上游网关异常，请稍后检查服务状态"
        else:
            reason = _STATUS.get(status, "服务拒绝了该请求，请核对接口兼容性")
        return AppError(
            502, "provider_http", f"HTTP {status} · {reason}", details={"upstream_status": status}
        )
    return AppError(
        504 if network == "timeout" else 502,
        "provider_network",
        _NETWORK.get(network, _NETWORK["connection"]),
    )


def _model_names(data, key: str) -> list[str]:
    if isinstance(data, dict):
        data = data.get("data", data.get("models"))
    if not isinstance(data, list):
        raise ValueError
    result = set()
    for row in data:
        value = (row.get("id") or row.get("name")) if isinstance(row, dict) else row
        if not isinstance(value, str):
            continue
        value = value.strip()
        if not 1 <= len(value) <= 256 or not value.isprintable():
            continue
        if key == value or len(key) >= 6 and key in value or value.lower().startswith("bearer "):
            continue
        result.add(value)
    if not result:
        raise AppError(502, "models_empty", "服务没有返回可用的模型名称，可以手动填写")
    return sorted(result, key=lambda s: (s.casefold(), s))


async def list_models(settings: Settings, kind: Kind, *, transport=None) -> dict:
    base = getattr(settings, kind + "_base_url")
    key = getattr(settings, kind + "_api_key").get_secret_value()
    if not base or not key:
        raise AppError(422, "provider_incomplete", "请先填写 Base URL 和 API Key")
    timeout = min(15, settings.llm_timeout)
    method = getattr(settings, kind + "_transport") or settings.llm_transport
    if transport is None and method == "curl":
        transport = SystemTransport(timeout)
    started = time.monotonic()
    try:
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(
                transport=transport,
                timeout=timeout,
                follow_redirects=False,
                trust_env=not local_provider(base),
            ) as client,
            client.stream(
                "GET",
                base + "/models",
                headers={"Authorization": "Bearer " + key, "Accept": "application/json"},
            ) as response,
        ):
            if response.status_code != 200:
                raise _failure(status=response.status_code, code=await response_code(response))
            body = bytearray()
            async for part in response.aiter_bytes():
                body.extend(part)
                if len(body) > _MAX_LIST:
                    raise AppError(502, "models_size", "模型列表超过 2 MiB，可以手动填写")
            models = _model_names(json.loads(body), key)
    except (TimeoutError, OSError, httpx.HTTPError) as exc:
        raise _failure(network=network_cause(exc)) from None
    except (TypeError, ValueError, RecursionError):
        raise AppError(
            502, "models_format", "模型列表格式无效，请检查 /models 接口或手动填写"
        ) from None
    return {"models": models, "elapsed_ms": round((time.monotonic() - started) * 1000)}


def _swatch() -> tuple[bytes, str]:
    colour = secrets.choice(["red", "green", "blue"])
    file = io.BytesIO()
    Image.new("RGB", (64, 64), colour).save(file, "PNG")
    return file.getvalue(), colour


async def _chat(settings: Settings, vision: bool, transport) -> str:
    images = []
    question = "Reply with just the word OK."
    if vision:
        swatch, colour = _swatch()
        images = [swatch]
        question = "Which colour fills the image? Reply with exactly one word: red, green or blue."
    result = await Gateway(settings, transport=transport).complete(
        prompt("You are testing a chat connection.", question, images),
        operation_id=uuid4(),
        max_tokens=128,
    )
    if vision and result.text.strip(" .。!！\n").casefold() != colour:
        raise AppError(502, "vision_mismatch", "接口已响应，但没有正确识别测试图片的颜色")
    note = "视觉模型已正确识别测试图" if vision else "文本模型已返回完整的流式响应"
    if result.input_tokens is None or result.output_tokens is None:
        note += "。未返回用量，生产任务将需要核对费用"
    return note


async def test_connection(settings: Settings, target: Probe, *, transport=None) -> dict:
    started = time.monotonic()
    try:
        if target == "image":
            data, _ = await generate_one(
                settings,
                uuid4(),
                "Draw a blue square on a white background.",
                transport=transport,
                diagnostic=True,
            )
            await asyncio.to_thread(decode_image, data)
            message = "已生成并解码一张测试图片，未加入素材库"
        else:
            message = await _chat(settings, target == "vision", transport)
    except AppError as exc:
        details = exc.details or {}
        if status := details.get("upstream_status"):
            raise _failure(status=status, code=details.get("provider_code")) from None
        if network := details.get("network"):
            raise _failure(network=network) from None
        if exc.code == "model_timeout":
            raise _failure(network="timeout") from None
        if exc.code == "image_unknown":
            raise AppError(
                502, "image_protocol", "图片接口需返回有效的 data[0].b64_json，未自动重试"
            ) from None
        if exc.code in {"model_invalid", "model_incomplete"}:
            raise AppError(
                502, "chat_protocol", "响应缺失、被截断或格式异常，请确认支持流式 Chat Completions"
            ) from None
        raise
    except (TimeoutError, OSError, httpx.HTTPError) as exc:
        raise _failure(network=network_cause(exc)) from None
    return {"message": message, "elapsed_ms": round((time.monotonic() - started) * 1000)}
