"""One validated, non-retrying provider request per call. Execution belongs to Harness."""

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar
from uuid import UUID

import httpx2 as httpx
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_openai import ChatOpenAI
from langsmith import tracing_context
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAIError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.ai.transport import RequestNotSent, SystemTransport, network_cause, safe_provider_code
from app.config import Settings, local_provider
from app.errors import AppError

T = TypeVar("T", bound=BaseModel)
Delta = Callable[[str], Awaitable[None]]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, str_strip_whitespace=True)


class ToolCall(Record):
    id: str = Field(min_length=1, max_length=256)
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    args: dict[str, Any]


class Reply(Record):
    text: str
    calls: list[ToolCall]
    model: str
    provider_id: str | None
    input_tokens: int | None = Field(ge=0)
    output_tokens: int | None = Field(ge=0)

    def message(self) -> AIMessage:
        return AIMessage(content=self.text, tool_calls=[call.model_dump() for call in self.calls])

    def parse(self, schema: type[T]) -> T:
        try:
            if self.calls:
                raise ValueError
            return schema.model_validate_json(self.text, strict=True)
        except ValueError:
            raise AppError(502, "model_schema", "模型返回内容未通过结构校验") from None


def prompt(instructions: str, user: str, images: Sequence[bytes] = ()) -> list[BaseMessage]:
    if len(images) > 8 or sum(map(len, images)) > 5_000_000:
        raise AppError(413, "vision_size", "图片数量或体积超出限制")
    if not images:
        return [SystemMessage(instructions), HumanMessage(user)]
    content: list[dict] = [{"type": "text", "text": user}]
    for data in images:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            fmt = "png"
        elif data.startswith(b"\xff\xd8\xff"):
            fmt = "jpeg"
        else:
            raise AppError(422, "vision_format", "视觉输入仅支持 PNG 或 JPEG")
        url = f"data:image/{fmt};base64,{base64.b64encode(data).decode('ascii')}"
        content.append({"type": "image_url", "image_url": {"url": url}})
    return [SystemMessage(instructions), HumanMessage(content=content)]


class Gateway:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.transport = transport

    def model_for(self, vision: bool) -> str:
        if not (
            self.settings.llm_base_url and self.settings.llm_api_key.get_secret_value().strip()
        ):
            raise AppError(503, "model_unconfigured", "请先配置模型地址、名称和密钥")
        if not vision and not self.settings.llm_model.strip():
            raise AppError(503, "model_unconfigured", "请先配置模型地址、名称和密钥")
        if vision and not self.settings.llm_vision_model.strip():
            raise AppError(503, "vision_unconfigured", "请先配置视觉模型")
        return self.settings.llm_vision_model if vision else self.settings.llm_model

    async def complete(
        self,
        messages: Sequence[BaseMessage],
        *,
        schema: type[BaseModel] | None = None,
        tools: Sequence[type[BaseModel]] = (),
        tool_choice: str | None = None,
        on_delta: Delta | None = None,
        operation_id: UUID | None = None,
        max_tokens: int = 4096,
    ) -> Reply:
        if not messages or not (1 <= max_tokens <= 65536) or (tools and schema):
            raise ValueError("无效的模型请求")
        vision = any(isinstance(m, HumanMessage) and isinstance(m.content, list) for m in messages)
        model = self.model_for(vision)
        config = self.settings
        transport = self.transport
        if transport is None and config.llm_transport == "curl":
            transport = SystemTransport(config.llm_timeout)
        headers = {"Idempotency-Key": str(operation_id)} if operation_id else {}
        timeout = httpx.Timeout(config.llm_timeout, connect=min(config.llm_timeout, 20))
        try:
            async with (
                asyncio.timeout(config.llm_timeout),
                httpx.AsyncClient(
                    transport=transport,
                    timeout=timeout,
                    follow_redirects=False,
                    trust_env=not local_provider(config.llm_base_url),
                ) as client,
            ):
                with tracing_context(enabled=False):
                    chat = ChatOpenAI(
                        model=model,
                        api_key=config.llm_api_key,
                        base_url=config.llm_base_url,
                        http_async_client=client,
                        http_socket_options=(),
                        max_retries=0,
                        timeout=timeout,
                        default_headers=headers,
                        use_responses_api=False,
                        stream_usage=True,
                        max_tokens=max_tokens,
                        cache=False,
                    )
                    options = {}
                    if schema:
                        if config.llm_response_format == "json_schema":
                            details = convert_to_openai_tool(schema, strict=True)["function"]
                            options["response_format"] = {
                                "type": "json_schema",
                                "json_schema": {
                                    "name": details["name"],
                                    "strict": True,
                                    "schema": details["parameters"],
                                },
                            }
                        else:
                            messages = [
                                SystemMessage(
                                    "仅输出符合此 JSON Schema 的 JSON 对象。"
                                    + json.dumps(schema.model_json_schema(), ensure_ascii=False)
                                ),
                                *messages,
                            ]
                            options["response_format"] = {"type": "json_object"}
                    runner = chat.bind_tools(tools, tool_choice=tool_choice) if tools else chat
                    combined = None
                    finished = False
                    async for part in runner.astream(list(messages), **options):
                        if part.text and on_delta:
                            await on_delta(part.text)
                        reason = part.response_metadata.get("finish_reason")
                        if reason:
                            if reason not in ("stop", "tool_calls"):
                                raise AppError(
                                    502, "model_incomplete", "模型输出被截断或未正常结束"
                                )
                            finished = True
                        combined = part if combined is None else combined + part
                    if not finished or combined is None:
                        raise AppError(502, "model_incomplete", "模型响应缺少结束标记")
                    usage = combined.usage_metadata or {}
                    if combined.invalid_tool_calls or not (
                        combined.text.strip() or combined.tool_calls
                    ):
                        raise AppError(502, "model_invalid", "模型未提供可用内容或工具参数无效")
                    # LangChain parses incomplete JSON for interactive displays. Only a full
                    # JSON object may authorize an operation that changes a file.
                    for fragment in combined.tool_call_chunks:
                        if not isinstance(json.loads(fragment["args"]), dict):
                            raise AppError(502, "model_invalid", "工具参数必须是完整 JSON 对象")
                    calls = [
                        ToolCall(id=c["id"], name=c["name"], args=c["args"])
                        for c in combined.tool_calls
                    ]
                    allowed = {convert_to_openai_tool(t)["function"]["name"] for t in tools}
                    if (
                        any(c.name not in allowed for c in calls)
                        or len({c.id for c in calls}) != len(calls)
                        or tool_choice
                        and (not calls or any(c.name != tool_choice for c in calls))
                    ):
                        raise AppError(
                            502, "model_tool", "模型返回了未授权、重复或不符合要求的工具请求"
                        )
                    response_id = combined.response_metadata.get("id") or combined.id
                    return Reply(
                        text=combined.text,
                        calls=calls,
                        model=model,
                        provider_id=response_id
                        if response_id and not response_id.startswith("lc_")
                        else None,
                        input_tokens=usage.get("input_tokens"),
                        output_tokens=usage.get("output_tokens"),
                    )
        except (APITimeoutError, httpx.TimeoutException, TimeoutError):
            raise AppError(504, "model_timeout", "模型请求超时，需核对调用结果") from None
        except APIStatusError as exc:
            reason = {
                401: "auth",
                403: "auth",
                429: "rate_limit",
                400: "request",
                404: "request",
                422: "request",
            }.get(exc.status_code, "upstream")
            raise AppError(
                502,
                "model_" + reason,
                "模型服务未完成请求",
                details={
                    "upstream_status": exc.status_code,
                    "provider_code": safe_provider_code(exc.code) or safe_provider_code(exc.type),
                },
            ) from None
        except (httpx.TransportError, APIConnectionError) as exc:
            # Both the SDK and LangChain can wrap the transport exception.
            cause = exc
            while cause.__cause__ is not None and isinstance(cause, APIConnectionError):
                cause = cause.__cause__
            details = {"network": network_cause(exc)}
            if isinstance(cause, RequestNotSent):
                raise AppError(
                    503, "model_not_sent", "连接未建立，本次模型请求未发送", details=details
                ) from None
            raise AppError(
                503, "model_connection", "无法连接模型服务，请检查网络与服务地址", details=details
            ) from None
        except (
            ValidationError,
            OpenAIError,
            KeyError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
        ):
            raise AppError(502, "model_invalid", "模型服务响应不符合接口约定") from None
