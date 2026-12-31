"""Opt-in, read-only provider endpoint. Never infer a receipt URL or retry a submission."""

import asyncio
from uuid import UUID

import httpx2 as httpx

from app.ai.transport import SystemTransport
from app.config import Settings, local_provider
from app.errors import AppError
from app.harness.files import fingerprint
from app.harness.receipts import MAX_BYTES, Receipt


def endpoint(settings: Settings, provider: str):
    kind, _, suffix = provider.partition(":")
    if kind == "chat":
        base, path, key = settings.llm_base_url, settings.llm_receipt_path, settings.llm_api_key
    elif kind == "images":
        base, path, key = (
            settings.image_base_url,
            settings.image_receipt_path,
            settings.image_api_key,
        )
    else:
        return None
    if not (
        base and path and key.get_secret_value() and suffix.startswith(fingerprint(base)[:16] + ":")
    ):
        return None
    return base + "/" + path, key


async def lookup(
    settings: Settings, provider: str, operation_id: UUID, *, transport=None
) -> Receipt | None:
    target = endpoint(settings, provider)
    if not target:
        return None
    url, key = target
    timeout = min(20, settings.llm_timeout)
    method = settings.image_transport if provider.startswith("images:") else None
    if transport is None and (method or settings.llm_transport) == "curl":
        transport = SystemTransport(timeout)
    try:
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(
                timeout=timeout,
                transport=transport,
                follow_redirects=False,
                trust_env=not local_provider(url),
            ) as client,
            client.stream(
                "GET",
                url + str(operation_id),
                headers={
                    "Authorization": "Bearer " + key.get_secret_value(),
                    "Accept": "application/json",
                },
            ) as response,
        ):
            if response.status_code in {202, 204, 404}:
                return None
            if response.status_code != 200:
                raise ValueError
            blob = bytearray()
            async for part in response.aiter_bytes():
                blob.extend(part)
                if len(blob) > MAX_BYTES:
                    raise ValueError
            result = Receipt.model_validate_json(blob, strict=True)
            if result.operation_id != operation_id or not result.provider_id:
                raise ValueError
            return result
    except (TimeoutError, httpx.HTTPError, ValueError, OSError) as exc:
        raise AppError(
            502, "receipt_unverified", "供应商未返回可核验的原操作回执，已保留预留额度"
        ) from exc
