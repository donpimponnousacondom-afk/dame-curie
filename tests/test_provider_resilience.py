import asyncio
import json
import logging
from unittest.mock import AsyncMock

import pytest

from providers import (
    OpenAICompatibleProvider,
    ProviderResponseError,
    ProviderUpstreamError,
    _read_sse_response,
)
from test_providers import (
    FakeResponse,
    FakeSession,
)


class StreamResponse(FakeResponse):
    def __init__(self, chunks, content_type="text/event-stream"):
        self.chunks = chunks
        self.headers = {"Content-Type": content_type}
        self.content = self
        self.json_calls = 0

    async def iter_any(self):
        for chunk in self.chunks:
            yield chunk

    async def json(self, *, content_type="application/json"):
        assert content_type is None
        self.json_calls += 1
        return json.loads(b"".join(self.chunks))


@pytest.fixture
def retry_sleep(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr("providers.asyncio.sleep", sleep)
    return sleep


CONTENT = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
DONE = b"data: [DONE]\n\n"
ERROR = {
    "error": {"code": 503, "type": "overloaded_error", "message": "Capacity exceeded"}
}
ERROR_FRAME = b"data: " + json.dumps(ERROR).encode() + b"\n\n"


@pytest.mark.parametrize("prefix", [[], [CONTENT]])
@pytest.mark.parametrize(
    "failure",
    [
        ERROR_FRAME,
        b"event: error\n" + ERROR_FRAME,
        b'event: error\ndata: {"code":503,"message":"Capacity exceeded"}\n\n',
        b"event: error\ndata: Capacity exceeded\n\n",
        b"event: error\n\n",
        b"event: error\ndata: [DONE]\n\n",
    ],
)
def test_explicit_sse_errors_never_return_partial_success(prefix, failure):
    with pytest.raises(ProviderUpstreamError):
        asyncio.run(_read_sse_response(StreamResponse(prefix + [failure, DONE])))


@pytest.mark.parametrize(
    "chunks, expected",
    [
        (
            [],
            "bytes=0 data_frames=0 choices=0 malformed_frames=0 done=False trailing_bytes=0",
        ),
        ([DONE], "data_frames=0 choices=0 malformed_frames=0 done=True"),
        ([b": keepalive\n\n"], "data_frames=0 choices=0 malformed_frames=0"),
        ([b'data: {"choices":[]}\n\n'], "data_frames=1 choices=0 malformed_frames=0"),
        (
            [b'data: {"usage":{"total_tokens":1}}\n\n'],
            "data_frames=1 choices=0 malformed_frames=0",
        ),
        ([b"data: {broken}\n\n"], "data_frames=1 choices=0 malformed_frames=1"),
    ],
)
def test_empty_stream_failure_reports_framing_counts(chunks, expected):
    with pytest.raises(ProviderResponseError, match="produced no choices") as exc:
        asyncio.run(_read_sse_response(StreamResponse(chunks)))
    assert expected in str(exc.value)


@pytest.mark.parametrize("payload", [b"null", b"[]", b'"private-prompt-secret"'])
def test_non_object_sse_json_has_typed_safe_failure(payload):
    with pytest.raises(ProviderResponseError, match="non-object JSON") as exc:
        asyncio.run(_read_sse_response(StreamResponse([b"data: " + payload + b"\n\n"])))
    assert "private-prompt-secret" not in str(exc.value)


@pytest.mark.parametrize(
    "message, category",
    [
        ("Too many concurrent requests", "concurrency_limit"),
        ("Rate limit exceeded", "rate_limit"),
        ("Insufficient credits", "quota"),
        ("Maximum context length exceeded", "context_limit"),
        ("Invalid tool function arguments", "tool_input"),
        ("Invalid input parameter", "invalid_input"),
        ("Model not found", "model_unavailable"),
        ("Server overloaded", "overload"),
        ("Unrecognized failure", "unknown"),
    ],
)
def test_upstream_error_categories_do_not_echo_free_text(message, category):
    error = ProviderUpstreamError(
        {"message": message + " Bearer private-secret", "metadata": "private-prompt"}
    )
    assert f"category={category}" in str(error)
    assert "private-secret" not in str(error)
    assert "private-prompt" not in str(error)
    assert "Bearer" not in str(error)
    assert len(str(error)) < 200


@pytest.mark.parametrize("prefix", [[], [CONTENT]])
@pytest.mark.parametrize("response_format", ["sse", "json"])
def test_explicit_upstream_error_preserved_without_native_tool_retry(
    prefix, response_format, retry_sleep, caplog
):
    provider = OpenAICompatibleProvider(
        "http://example.test", "model", 8192, 0.6, retry_attempts=2
    )
    provider.available = True
    body = {"error": {"code": 400, "message": "Invalid tool function private-secret"}}
    if response_format == "sse":
        response = StreamResponse(
            prefix + [b"data: " + json.dumps(body).encode() + b"\n\n"]
        )
    else:
        body["choices"] = [{"message": {"content": "partial"}}]
        response = StreamResponse([json.dumps(body).encode()], "application/json")
    session = FakeSession(response)
    provider._session = session
    tools = [{"type": "function", "function": {"name": "synthetic"}}]
    with pytest.raises(ProviderUpstreamError, match="category=tool_input"):
        asyncio.run(
            provider.generate_response(
                [{"role": "user", "content": "private-prompt"}], tools=tools
            )
        )
    assert len(session.payloads) == 2
    assert all(payload["tools"] == tools for payload in session.payloads)
    assert [call.args[0] for call in retry_sleep.await_args_list] == [5]
    assert "status=200" in caplog.text
    assert f"format={response_format}" in caplog.text
    assert "private-secret" not in caplog.text
    assert "private-prompt" not in caplog.text


def test_http200_unsupported_content_type_does_not_dump_body(caplog):
    provider = OpenAICompatibleProvider(
        "http://example.test", "model", 8192, 0.6, retry_attempts=1
    )
    provider.available = True
    provider._session = FakeSession(StreamResponse([b"private-secret"], "text/html"))
    with pytest.raises(ProviderResponseError, match="JSON decoding failed"):
        asyncio.run(provider.generate_response([]))
    assert "private-secret" not in caplog.text


@pytest.mark.parametrize(
    "cache_field, logged",
    [
        ('"prompt_tokens_details":{"cached_tokens":96}', "cached=96"),
        ('"prompt_cache_hit_tokens":96', "cached=96"),
        (
            '"prompt_tokens_details":{"cached_tokens":-1}',
            "cached=invalid '-1' in prompt_tokens_details.cached_tokens",
        ),
        ('"prompt_tokens_details":"x"', "cached=invalid 'x' in prompt_tokens_details"),
        ('"prompt_tokens_details":null', "cached=not in usage"),
    ],
)
@pytest.mark.parametrize("content_type", ["text/plain", "", "private-header-secret"])
def test_unrecognized_content_type_preserves_valid_sse(
    content_type, cache_field, logged, caplog
):
    caplog.set_level(logging.INFO, logger="providers")
    provider = OpenAICompatibleProvider(
        "http://example.test", "model", 8192, 0.6, retry_attempts=1, extra_body={"stream": True}
    )
    provider.available = True
    usage_frame = (
        b'data: {"usage":{"prompt_tokens":120,"completion_tokens":5,'
        + cache_field.encode()
        + b"}}\n\n"
    )
    provider._session = FakeSession(
        StreamResponse([CONTENT, usage_frame, DONE], content_type)
    )
    assert asyncio.run(provider.generate_response([])) == "hello"
    # The streamed usage frame reaches the call log.
    assert f"input=120 input_source=provider {logged}" in caplog.text


@pytest.mark.parametrize("payload", [b'{"secret-prompt":broken}', b"\xff"])
def test_malformed_json_has_safe_typed_diagnostics(payload, caplog):
    provider = OpenAICompatibleProvider(
        "http://example.test", "model", 8192, 0.6, retry_attempts=1
    )
    provider.available = True
    provider._session = FakeSession(StreamResponse([payload], "application/json"))
    with pytest.raises(ProviderResponseError, match="JSON decoding failed") as exc:
        asyncio.run(provider.generate_response([]))
    assert exc.value.__suppress_context__
    assert "secret-prompt" not in caplog.text
    assert "content_type=application/json" in caplog.text


@pytest.mark.parametrize("prefix", [b"event: error\n", b""])
def test_explicit_error_marker_is_not_overridden_by_null_error(prefix):
    body = {"type": "error", "error": None, "choices": []}
    frame = prefix + b"data: " + json.dumps(body).encode() + b"\n\n"
    with pytest.raises(ProviderUpstreamError):
        asyncio.run(_read_sse_response(StreamResponse([CONTENT, frame])))
