"""Exercise the real LangChain/SDK stack with a deterministic HTTP boundary."""

import asyncio
import json
from uuid import uuid4

import httpx2 as httpx
import pytest
from pydantic import ValidationError

from app.ai.gateway import Gateway, Record, prompt
from app.config import Settings
from app.errors import AppError


class Evaluation(Record):
    accepted: bool
    reason: str


class WriteFile(Record):
    """Write a source file."""

    path: str


def provider(handler):
    settings = Settings(
        _env_file=None,
        llm_base_url="https://provider.invalid/v1",
        llm_model="test",
        llm_api_key="credential-for-tests",
        llm_transport="httpx",
    )
    return Gateway(settings, transport=httpx.MockTransport(handler))


def sse(parts, reason="stop", *, message_id="chatcmpl-test"):
    parts = [{"role": "assistant", "content": ""}, *parts]
    records = [
        {"choices": [{"delta": delta, "index": 0, "finish_reason": None}]} for delta in parts
    ]
    if reason:
        records.append({"choices": [{"delta": {}, "index": 0, "finish_reason": reason}]})
    records.append(
        {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}}
    )
    lines = [
        "data: "
        + json.dumps(
            {
                "id": message_id,
                "model": "test",
                "object": "chat.completion.chunk",
                "created": 1,
                **r,
            }
        )
        for r in records
    ]
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text="\n\n".join([*lines, "data: [DONE]", ""]),
    )


def test_schema_and_stream_usage_and_idempotency():
    key = uuid4()

    def handler(request):
        assert request.headers["idempotency-key"] == str(key)
        assert request.headers["authorization"] == "Bearer credential-for-tests"
        body = json.loads(request.content)
        assert body["stream"] and body["stream_options"]["include_usage"]
        assert body["response_format"]["json_schema"]["strict"]
        return sse([{"content": '{"accepted":true,'}, {"content": '"reason":"可玩"}'}])

    chunks = []

    async def delta(text):
        chunks.append(text)

    result = asyncio.run(
        provider(handler).complete(
            prompt("decide", "run"), on_delta=delta, schema=Evaluation, operation_id=key
        )
    )
    assert "".join(chunks) == result.text and len(chunks) == 2
    assert result.parse(Evaluation).accepted
    assert (result.input_tokens, result.output_tokens) == (7, 3)
    assert "credential-for-tests" not in str(result)
    with pytest.raises(AppError, match="结构校验"):
        result.model_copy(update={"text": '{"accepted":"true","reason":"ok"}'}).parse(Evaluation)


def test_tool_arguments_split_across_frames():
    def handler(request):
        assert json.loads(request.content)["tools"][0]["function"]["name"] == "WriteFile"
        return sse(
            [
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "first",
                            "type": "function",
                            "function": {"name": "WriteFile", "arguments": '{"pa'},
                        }
                    ]
                },
                {"tool_calls": [{"index": 0, "function": {"arguments": 'th":"a.ts"}'}}]},
            ],
            "tool_calls",
        )

    reply = asyncio.run(provider(handler).complete(prompt("code", "write"), tools=[WriteFile]))
    assert reply.message().tool_calls[0]["args"] == {"path": "a.ts"}
    with pytest.raises(AppError) as error:
        asyncio.run(
            provider(handler).complete(
                prompt("code", "write"), tools=[WriteFile], tool_choice="SomethingElse"
            )
        )
    assert error.value.code == "model_tool"


def test_cut_off_arguments_are_never_repaired_by_client():
    def handler(request):
        return sse(
            [
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "one",
                            "type": "function",
                            "function": {"name": "WriteFile", "arguments": '{"path":"a.ts"'},
                        }
                    ]
                }
            ],
            "tool_calls",
        )

    with pytest.raises(AppError):
        asyncio.run(provider(handler).complete(prompt("code", "write"), tools=[WriteFile]))


@pytest.mark.parametrize(
    "status,code",
    [
        (401, "model_auth"),
        (403, "model_auth"),
        (429, "model_rate_limit"),
        (500, "model_upstream"),
        (0, "model_timeout"),
    ],
)
def test_provider_failures_never_retry_or_reflect_secrets(status, code):
    calls = []

    def handler(request):
        calls.append(request)
        if not status:
            raise httpx.ReadTimeout("private")
        return httpx.Response(status, json={"error": {"message": "private"}})

    with pytest.raises(AppError) as error:
        asyncio.run(provider(handler).complete(prompt("decide", "run")))
    assert len(calls) == 1 and error.value.code == code
    assert "private" not in repr(error.value) and "private" not in str(error.value.details)


@pytest.mark.parametrize("reason", [None, "length", "content_filter"])
def test_no_partial_result(reason):
    with pytest.raises(AppError) as error:
        asyncio.run(
            provider(lambda _: sse([{"content": "partial"}], reason)).complete(
                prompt("decide", "run")
            )
        )
    assert error.value.status_code == 502


def test_missing_model_and_vision_fail_before_network():
    with pytest.raises(AppError) as error:
        Gateway(Settings(_env_file=None, llm_model="")).model_for(False)
    assert error.value.code == "model_unconfigured"
    with pytest.raises(AppError) as error:
        provider(None).model_for(True)
    assert error.value.code == "vision_unconfigured"
    with pytest.raises(AppError):
        prompt("see", "this", [b"not an image"])


@pytest.mark.parametrize(
    "url",
    [
        "http://remote.invalid",
        "https://user:pass@abc",
        "https://abc?api_key=test",
        "file:///tmp",
        "https://abc/path\nsecret",
    ],
)
def test_unsafe_endpoint(url):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_base_url=url)
