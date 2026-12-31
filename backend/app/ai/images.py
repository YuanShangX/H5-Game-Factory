"""Single-request image adapter. Only inline image bytes, no arbitrary download URLs."""

import asyncio
import base64
import json
from uuid import UUID

import httpx2 as httpx

from app.ai.transport import SystemTransport, network_cause, response_code
from app.config import Settings, local_provider
from app.errors import AppError


async def request_image(
    settings: Settings, operation: UUID, description: str, *, transport=None
) -> tuple[bytes, str | None]:
    if not settings.image_configured:
        raise AppError(409, "image_unconfigured", "需要配置图片服务、单价与使用许可")
    return await generate_one(settings, operation, description, transport=transport)


async def generate_one(
    settings: Settings,
    operation: UUID,
    description: str,
    *,
    transport=None,
    diagnostic: bool = False,
) -> tuple[bytes, str | None]:
    """Shared wire protocol for a reserved production operation or an explicitly approved probe."""
    if not (settings.image_base_url and settings.image_api_key and settings.image_model):
        raise AppError(422, "image_connection", "请填写图片服务地址、密钥和模型")
    if transport is None and (settings.image_transport or settings.llm_transport) == "curl":
        transport = SystemTransport(settings.llm_timeout)
    headers = {
        "Authorization": "Bearer " + settings.image_api_key.get_secret_value(),
        "Idempotency-Key": str(operation),
    }
    payload = {"model": settings.image_model, "prompt": description, "n": 1, "size": "1024x1024"}
    try:
        async with (
            asyncio.timeout(settings.llm_timeout),
            httpx.AsyncClient(
                timeout=settings.llm_timeout,
                transport=transport,
                follow_redirects=False,
                trust_env=not local_provider(settings.image_base_url),
            ) as client,
            client.stream(
                "POST",
                settings.image_base_url + "/images/generations",
                headers=headers,
                json=payload,
            ) as response,
        ):
            if diagnostic and not response.is_success:
                # Only a connection probe reads the error envelope. An already rejected
                # production call must not turn into an uncertain charge on a slow read.
                raise AppError(
                    502,
                    "image_probe",
                    "图片服务未完成测试",
                    details={
                        "upstream_status": response.status_code,
                        "provider_code": await response_code(response),
                    },
                )
            if response.status_code in {400, 401, 403, 422, 429}:
                raise AppError(
                    502,
                    "image_rejected",
                    "图片请求被服务拒绝，请核对配置和参数",
                    details={"upstream_status": response.status_code},
                )
            response.raise_for_status()
            body = bytearray()
            async for block in response.aiter_bytes():
                body.extend(block)
                if len(body) > 24_000_000:
                    raise ValueError("image too large")
            data = base64.b64decode(json.loads(body)["data"][0]["b64_json"], validate=True)
            return data, response.headers.get("x-request-id")
    except (
        TimeoutError,
        KeyError,
        TypeError,
        IndexError,
        RecursionError,
        ValueError,
        httpx.HTTPError,
        OSError,
    ) as ex:
        details = {}
        if isinstance(ex, httpx.HTTPStatusError):
            details["upstream_status"] = ex.response.status_code
        elif isinstance(ex, (TimeoutError, httpx.TransportError, OSError)):
            details["network"] = network_cause(ex)
        raise AppError(
            502,
            "image_unknown",
            "无法确认图片生成结果，请核对原操作，禁止直接重发",
            details=details,
        ) from None
