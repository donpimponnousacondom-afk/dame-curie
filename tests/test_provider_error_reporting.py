import asyncio
import copy
import json
import logging
import time
from unittest.mock import AsyncMock

import aiohttp
import pytest

import error_reporting
import providers
from turn_budget import (
    ForegroundTurn,
    reset_foreground_turn,
    set_foreground_turn,
)
from providers import (
    OpenAICompatibleProvider,
    ProviderEmptyResponseError,
    ProviderIncompleteResponseError,
    ProviderRequestError,
    ProviderResponseError,
    ProviderUpstreamError,
    ProviderUsageExhaustedError,
)
from scripts.log_console.append_events import RECORD_BYTES, AppendLines, AppendParser
from scripts.log_console.console import Console
from scripts.log_console.input import MAX_PENDING_BYTES


class Response:
    def __init__(self, body=b"", status=200, *, chunks=None, headers=None, error=None):
        self.raw_body = body
        self.status = status
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self.chunks = chunks if chunks is not None else [body]
        self.content = self
        self.error = error
        self.read_chunks = 0
        self.json_calls = 0
        self.text_calls = 0
        self._body = None

    async def __aenter__(self):
        if self.error is not None:
            raise self.error
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get_encoding(self):
        return self.headers["Content-Type"].split("charset=")[-1] if "charset=" in self.headers["Content-Type"] else "utf-8"

    async def json(self, *, content_type=None):
        assert content_type is None
        self.json_calls += 1
        self._body = self.raw_body
        return json.loads(self.raw_body.decode(self.get_encoding()))

    async def text(self):
        self.text_calls += 1
        self._body = self.raw_body
        return self.raw_body.decode("utf-8")

    async def iter_any(self):
        for chunk in self.chunks:
            self.read_chunks += 1
            if chunk is None:
                await asyncio.Event().wait()
            yield chunk


class Session:
    closed = False

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def post(self, url, *, json, timeout, headers, allow_redirects):
        assert allow_redirects is False
        self.requests.append((url, copy.deepcopy(json), timeout, dict(headers)))
        return self.responses.pop(0)

    def get(self, url, *, timeout, headers, allow_redirects):
        assert allow_redirects is False
        self.requests.append((url, {}, timeout, dict(headers)))
        return self.responses.pop(0)


def provider_for(responses, **kwargs):
    provider = OpenAICompatibleProvider(
        "https://primary.example.test/v1", "synthetic-model", **kwargs
    )
    provider.available = True
    provider._session = Session(responses)
    return provider


def success():
    return Response(b'{"choices":[{"message":{"role":"assistant","content":"ok"}}]}')


@pytest.fixture(autouse=True)
def incident_state(monkeypatch):
    monkeypatch.setattr(error_reporting, "_store", None)
    monkeypatch.setattr(error_reporting, "_secrets", ())


@pytest.fixture
def private_store(tmp_path):
    return error_reporting.configure_incident_store(tmp_path / "incidents.json")


@pytest.fixture
def production_handler(private_store):
    handler = error_reporting.IncidentLoggingHandler()
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    try:
        yield private_store
    finally:
        root_logger.removeHandler(handler)
        handler.close()


@pytest.fixture
def captured(monkeypatch):
    reports = []

    def capture(source, summary, *, exception=None, details="", context=None):
        reports.append({
            "source": source, "summary": summary, "exception": exception,
            "details": details, "context": context,
        })
        return f"synthetic-incident-{len(reports)}"

    monkeypatch.setattr(providers, "capture_incident", capture)
    return reports


@pytest.fixture(autouse=True)
def retry_sleep(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(providers.asyncio, "sleep", sleep)
    return sleep


MESSAGES = [{"role": "user", "content": "synthetic private prompt not needed in diagnostics"}]


@pytest.mark.parametrize("retry_attempts", [1, 4])
@pytest.mark.parametrize("body", [
    "reason=" + "x" * 90_000 + "; missing reasoning_content in assistant continuation; END405",
    '{"error":{"message":"unknown provider for model mimo-v2.6-pro","type":"invalid_request_error","code":"model_not_found","param":"model"}}',
    "reason=" + "x" * (MAX_PENDING_BYTES + 1) + "; END405",
    "reason=" + "𠀀" * (MAX_PENDING_BYTES // 4 + 1) + "; END405",
    "reason=" + "𠀀" * 20_000 + "; END405",
], ids=["bounded-body", "model-not-found", "oversized-ascii-line", "oversized-utf8-line", "untruncated-utf8-line"])
def test_bounded_http400_body_is_private_with_exact_request_metadata(captured, caplog, retry_attempts, body):
    assert "\n" not in body
    response = Response(body.encode(), 400, headers={
        "X-Request-ID": "synthetic-request-400", "CF-Ray": "synthetic-ray",
        "Retry-After": "7", "Set-Cookie": "synthetic-response-cookie",
    })
    provider = provider_for(
        [response], retry_attempts=retry_attempts, api_key="synthetic-provider-key",
        max_tokens=8192, temperature=0.6, extra_headers={"Cookie": "synthetic-request-cookie"},
        extra_body={
            "provider": {"only": ["synthetic-upstream"], "allow_fallbacks": False},
            "reasoning": {"effort": "high"}, "stream": True,
            "stream_options": {"include_usage": True}, "tool_choice": "auto",
        },
    )
    original_options = copy.deepcopy(provider.extra_body)
    tools = [{"type": "function", "function": {"name": "synthetic_tool", "parameters": {"type": "object"}}}]
    with pytest.raises(ProviderRequestError) as caught:
        asyncio.run(provider.generate_chat_completion(MESSAGES, tools=tools))
    error = caught.value
    visible_body = body
    if len(body) > providers._PROVIDER_DIAGNOSTIC_BODY_LIMIT:
        omitted = len(body) - providers._PROVIDER_DIAGNOSTIC_BODY_LIMIT
        half = providers._PROVIDER_DIAGNOSTIC_BODY_LIMIT // 2
        visible_body = (
            body[:half]
            + f"\n[... {omitted} response characters omitted from provider diagnostics ...]\n"
            + body[-half:]
        )
        assert body not in error.incident_details
    framed_body = "\n".join(visible_body[index:index + 4096] for index in range(0, len(visible_body), 4096))
    assert str(error) == f"Provider API error: 400: {framed_body}"
    assert str(error).replace("\n", "") == "Provider API error: 400: " + visible_body.replace("\n", "")
    assert visible_body in error.incident_details
    formatted = logging.Formatter("%(message)s").format(logging.LogRecord(
        "bot", logging.ERROR, __file__, 0, "Error handling message: %s", (error,),
        (type(error), error, error.__traceback__),
    ))
    log_bytes = ("".join(f"bot-1 | {line}\n" for line in formatted.splitlines())
                 + "bot-1 | 2026-10-03 14:00:00,000 - bot - INFO - next event\n").encode("utf-8")
    assert max(len(line) for line in log_bytes.splitlines(keepends=True)) < min(MAX_PENDING_BYTES, RECORD_BYTES)
    console = Console()
    for line in console.lines.feed(log_bytes):
        console.ingest(line, 0.0)
    assert console.parser.continuity_lost is False
    assert console.history.recent()[0].first.message == "next event"
    append_lines = AppendLines()
    append_lines.pending.extend(log_bytes)
    parser = AppendParser()
    appended = []
    while append_lines.pending:
        appended.extend(parser.record(line) for line in append_lines.take())
    assert parser.continuity_lost is False
    assert appended[-1].message == "next event"
    assert error.incident_id == "synthetic-incident-1"
    assert len(captured) == len(provider._session.requests) == 1
    report = captured[0]
    assert report["exception"] is error
    details = report["details"]
    for expected in (
        '"status": 400', f'"attempt": "1/{retry_attempts}"', '"model": "synthetic-model"',
        '"max_tokens": 8192', '"temperature": 0.6', '"effort": "high"',
        "synthetic-upstream", "synthetic_tool", "synthetic-request-400", "synthetic-ray",
        "https://primary.example.test/v1/chat/completions", "ProviderRequestError",
    ):
        assert expected in details
    for excluded in (
        "Authorization", "Cookie", "synthetic-provider-key", "synthetic-request-cookie",
        "synthetic-response-cookie", MESSAGES[0]["content"],
    ):
        assert excluded not in details + str(error) + caplog.text
    assert provider._session.requests[0][1] == {
        **original_options, "model": "synthetic-model", "messages": MESSAGES,
        "temperature": 0.6, "max_tokens": 8192, "tools": tools,
    }
    assert provider.extra_body == original_options
    assert provider._session.requests[0][3] == {
        "Cookie": "synthetic-request-cookie", "Authorization": "Bearer synthetic-provider-key",
    }
    assert response.text_calls == 1


def test_invalid_encoding_http_error_keeps_cached_bytes_and_existing_decode_failure(captured):
    body = b"upstream non-UTF8 explanation: \xff" + b"x" * 405
    response = Response(body, 400)
    provider = provider_for([response], retry_attempts=1)
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(provider.generate_response(MESSAGES))
    assert isinstance(caught.value.__cause__, UnicodeDecodeError)
    assert body.decode("utf-8", errors="replace") in caught.value.incident_details
    assert '"status": 400' in caught.value.incident_details
    assert response.text_calls == 1
    assert len(captured) == len(provider._session.requests) == 1


def test_quota_body_not_echoed_and_no_retry_added(captured, retry_sleep):
    body = "insufficient_quota: private balance explanation " + "q" * 405
    provider = provider_for([Response(body.encode(), 429)], retry_attempts=5)
    with pytest.raises(ProviderUsageExhaustedError) as caught:
        asyncio.run(provider.generate_response(MESSAGES))
    assert len(provider._session.requests) == len(captured) == 1
    assert body in caught.value.incident_details
    assert str(caught.value) == f"Provider usage exhausted: HTTP 429: {body}"
    retry_sleep.assert_not_awaited()


@pytest.mark.parametrize("response_format", ["json", "sse"])
@pytest.mark.parametrize("kind", [
    "upstream", "length-text", "length-large", "length-custom", "length-native",
    "length-reasoning", "length-drain-timeout", "length-total-only",
    "length-input-total-only", "length-gemini-ambiguous", "length-zero-output",
    "reasoning-only",
    "reasoning-only-alias", "reasoning-only-details",
])
def test_http200_incomplete_response_is_typed_bounded_and_terminal(
    captured, caplog, retry_sleep, response_format, kind, monkeypatch,
):
    explanation = "private completion detail " + "x" * 405 + " complete private suffix"
    custom_call = json.dumps({"name": "wait", "arguments": {"seconds": 10, "reasoning": explanation}})
    messages = {
        "length-text": {"content": "Partial answer: " + explanation},
        "length-large": {"content": "P" * 20_000 + "TAIL"},
        "length-custom": {"content": "Before " + custom_call + " after"},
        "length-native": {"tool_calls": [{
            "index": 0, "id": "call_1", "type": "function",
            "function": {"name": "send_message", "arguments": '{"content":"' + explanation},
        }]},
        "length-reasoning": {"reasoning_content": explanation},
        "length-drain-timeout": {"content": "Partial answer before usage timeout."},
        "length-total-only": {"content": "Partial answer with total usage only."},
        "length-input-total-only": {"content": "Partial answer with input and total only."},
        "length-gemini-ambiguous": {"content": "Partial answer with ambiguous Gemini thoughts."},
        "length-zero-output": {"content": "Partial answer with zero output usage."},
        "reasoning-only": {"content": "  ", "reasoning_content": explanation},
        "reasoning-only-alias": {"content": None, "reasoning": explanation},
        "reasoning-only-details": {"content": "", "reasoning_details": [{"type": "reasoning.text", "text": explanation}]},
    }
    reported_usage = {
        "prompt_tokens": 17,
        "completion_tokens": 23,
        "total_tokens": 40,
        "completion_tokens_details": {"reasoning_tokens": 5},
    }
    reported_metadata = {}
    if kind == "length-total-only":
        reported_usage = {"total_tokens": 40}
    elif kind == "length-input-total-only":
        reported_usage = {"prompt_tokens": 17, "total_tokens": 40}
    elif kind == "length-zero-output":
        reported_usage = {"prompt_tokens": 17, "completion_tokens": 0, "total_tokens": 17}
    elif kind == "length-gemini-ambiguous":
        reported_usage = {}
        reported_metadata = {
            "promptTokenCount": 17,
            "candidatesTokenCount": 23,
            "totalTokenCount": 40,
        }
    payload = {"error": {"code": 400, "message": explanation, "metadata": {"raw": "useful upstream detail"}}}
    if kind != "upstream":
        payload = {"choices": [{
            "message" if response_format == "json" else "delta": messages[kind],
            "finish_reason": "length" if kind.startswith("length-") else "stop",
        }]}
        if kind.startswith("length-") and kind != "length-drain-timeout":
            if reported_usage:
                payload["usage"] = reported_usage
            if reported_metadata:
                payload["usageMetadata"] = reported_metadata
    if response_format == "json":
        body = b" \n" + json.dumps(payload, indent=2).encode() + b"\n "
        response = Response(body)
    else:
        prefix = b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\nevent: error\n' if kind == "upstream" else b""
        if kind.startswith("length-"):
            prefix = b"data: " + json.dumps({"choices": [{"delta": messages[kind]}]}).encode() + b"\n\n"
            payload = {"choices": [{"finish_reason": "length"}]}
        body = prefix + b"data: " + json.dumps(payload).encode() + b"\n\n"
        if kind.startswith("length-") and kind != "length-drain-timeout":
            usage_frame = {"choices": []}
            if reported_usage:
                usage_frame["usage"] = reported_usage
            if reported_metadata:
                usage_frame["usageMetadata"] = reported_metadata
            usage_trailer = b"data: " + json.dumps(usage_frame).encode() + b"\n\n"
            response = Response(
                chunks=[body, usage_trailer + b"data: [DONE]\n\n", b"unread trailing transport data"],
                headers={"Content-Type": "text/event-stream"},
            )
        elif kind == "length-drain-timeout":
            monkeypatch.setattr(providers, "_SSE_LENGTH_DRAIN_SECONDS", 0.001)

            response = Response(
                chunks=[body, None],
                headers={"Content-Type": "text/event-stream"},
            )
        else:
            if kind.startswith("reasoning-only"):
                body += b"data: [DONE]\n\n"
            response = Response(
                chunks=[body, b"unread trailing transport data"],
                headers={"Content-Type": "text/event-stream"},
            )
    provider = provider_for(
        [response, success()], retry_attempts=1 if kind == "upstream" else 5, empty_response_retries=3,
        extra_body={"provider": {"only": ["synthetic-upstream"], "allow_fallbacks": False}},
    )
    expected_error = ProviderUpstreamError if kind == "upstream" else ProviderIncompleteResponseError
    with pytest.raises(expected_error) as caught:
        asyncio.run(provider.generate_response(MESSAGES, custom_tool_calls=kind == "length-custom"))
    assert len(captured) == len(provider._session.requests) == len(provider._session.responses) == 1
    assert provider._session.requests[0][0] == "https://primary.example.test/v1/chat/completions"
    assert body.decode() in caught.value.incident_details
    assert explanation not in str(caught.value) + repr(caught.value) + caplog.text
    assert captured[0]["exception"] is caught.value
    assert "unread trailing transport data" not in captured[0]["details"]
    retry_sleep.assert_not_awaited()
    if kind == "upstream":
        assert "useful upstream detail" in captured[0]["details"]
    else:
        assert isinstance(caught.value, ProviderResponseError)
        if kind.startswith("length-"):
            assert caught.value.finish_reason == "length"
            assert caught.value.classification == "output_token_limit"
            assert str(caught.value) == "The provider stopped at the output token limit."
            assert not hasattr(caught.value, "tool_calls")
            assert not hasattr(caught.value, "assistant_message")
            if kind in {
                "length-text", "length-large", "length-custom", "length-drain-timeout",
                "length-total-only",
            }:
                assert caught.value.partial_content
            if kind == "length-text":
                assert caught.value.partial_content == messages[kind]["content"]
            if kind == "length-native":
                assert caught.value.partial_content == ""
            if kind == "length-large":
                assert len(caught.value.partial_content) == providers._MAX_PARTIAL_CONTENT_CHARS
                assert caught.value.partial_content_truncated
            if kind == "length-custom":
                assert "Before " in caught.value.partial_content
                if response_format == "sse":
                    assert " after" in caught.value.partial_content
                else:
                    assert " after" not in caught.value.partial_content
                assert "wait" not in caught.value.partial_content and "seconds" not in caught.value.partial_content
            if kind == "length-total-only":
                assert caught.value.usage == {"total_tokens": 40}
                assert caught.value.metrics.output_source == "cl100k_base"
            elif kind in {"length-input-total-only", "length-gemini-ambiguous"}:
                assert caught.value.usage == {
                    "input_tokens": 17,
                    "total_tokens": 40,
                }
                assert "output_tokens" not in caught.value.usage
            elif kind == "length-zero-output":
                assert caught.value.usage == {
                    "input_tokens": 17,
                    "output_tokens": 0,
                    "total_tokens": 17,
                }
            elif kind != "length-drain-timeout":
                assert caught.value.usage == {
                    "input_tokens": 17,
                    "output_tokens": 23,
                    "reasoning_tokens": 5,
                    "total_tokens": 40,
                }
                assert caught.value.metrics.input_tokens == 17
                assert caught.value.metrics.output_tokens == 23
                assert caught.value.metrics.output_source == "provider"
            if kind == "length-text" and response_format == "sse":
                assert '"usage_drain_complete": true' in captured[0]["details"]
            if kind == "length-drain-timeout" and response_format == "sse":
                assert caught.value.usage == {}
                assert '"usage_drain_complete": false' in captured[0]["details"]
                assert response.read_chunks == 2
        elif kind.startswith("reasoning-only"):
            assert caught.value.classification == "reasoning_only"
            assert str(caught.value) == "The provider returned reasoning without an answer."
            assert caught.value.partial_content == ""
    if response_format == "sse":
        assert response.read_chunks == (2 if kind.startswith("length-") else 1)
    else:
        assert response.json_calls == 1 and response.text_calls == 0


@pytest.mark.parametrize("size", [405, 90_000])
def test_upstream_exception_keeps_private_details_without_public_body(size):
    explanation = {"message": "private upstream explanation " + "x" * size, "metadata": {"raw": "tail"}}
    error = ProviderUpstreamError(explanation)
    if size == 405:
        assert json.loads(error.incident_details) == explanation
    else:
        assert len(error.incident_details) <= providers._PROVIDER_DIAGNOSTIC_BODY_LIMIT + 100
        assert "diagnostic characters omitted" in error.incident_details
        assert '"raw": "tail"' in error.incident_details
    assert "private upstream explanation" not in str(error) + repr(error)


@pytest.mark.parametrize("body", [b"null", b'["private nonobject body"]', b'{"unexpected":"private shape"}'])
def test_http200_wrong_shape_is_captured_before_existing_retry(body, captured, retry_sleep):
    provider = provider_for([Response(body), success()], retry_attempts=2)
    assert asyncio.run(provider.generate_response(MESSAGES)) == "ok"
    assert body.decode() in captured[0]["details"]
    assert len(captured) == 1
    assert len(provider._session.requests) == 2
    assert [call.args[0] for call in retry_sleep.await_args_list] == [5]


@pytest.mark.parametrize("tail", [b"data: {malformed private frame}\n\n", b"data: unterminated private tail"])
def test_malformed_sse_body_is_preserved_without_new_retries(tail, captured):
    provider = provider_for([
        Response(chunks=[tail], headers={"Content-Type": "text/event-stream"}),
    ], retry_attempts=1)
    with pytest.raises(ProviderResponseError) as caught:
        asyncio.run(provider.generate_response(MESSAGES))
    assert tail.decode() in caught.value.incident_details
    assert "private" not in str(caught.value)
    assert len(captured) == len(provider._session.requests) == 1


def test_timeout_then_network_recovery_keeps_all_traces_and_backoff(captured, retry_sleep):
    provider = provider_for([
        Response(error=TimeoutError("original timeout detail")),
        Response(error=aiohttp.ClientConnectionError("original network detail")),
        success(),
    ], retry_attempts=3)
    assert asyncio.run(provider.generate_response(MESSAGES)) == "ok"
    assert [call.args[0] for call in retry_sleep.await_args_list] == [5, 20]
    assert len(captured) == 1
    assert "original timeout detail" in captured[0]["details"]
    assert "original network detail" in captured[0]["details"]


def test_terminal_empty_response_uses_original_typed_error(captured):
    provider = provider_for([Response(b'{"choices":[{"message":{"content":""}}]}')], retry_attempts=1)
    with pytest.raises(ProviderEmptyResponseError) as caught:
        asyncio.run(provider.generate_response(MESSAGES))
    assert captured[0]["exception"] is caught.value
    assert "Empty response from provider" == str(caught.value)


def test_midstream_network_error_retains_received_body_and_trace(captured):
    partial = (
        b'data: {"choices":[{"delta":{"content":"'
        + b"x" * 90_000
        + b"STREAM_CAPTURE_TAIL"
        + b'"}}]}\n\n'
    )

    class BrokenStream(Response):
        async def iter_any(self):
            yield partial
            raise aiohttp.ClientPayloadError("synthetic stream connection reset")

    provider = provider_for([BrokenStream(headers={"Content-Type": "text/event-stream"})], retry_attempts=1)
    turn = ForegroundTurn(12, time.monotonic() + 600)
    token = set_foreground_turn(turn)
    try:
        with pytest.raises(RuntimeError) as caught:
            asyncio.run(provider.generate_response(MESSAGES))
    finally:
        reset_foreground_turn(token)
    assert turn.attempts == 1
    assert provider._session.requests[0][1] == {"model": "synthetic-model", "messages": MESSAGES}
    assert partial.decode() not in caught.value.incident_details
    assert "response bytes omitted from provider diagnostics" in caught.value.incident_details
    assert "STREAM_CAPTURE_TAIL" in caught.value.incident_details
    assert '"response_body_capture_truncated": true' in caught.value.incident_details
    assert "synthetic stream connection reset" in caught.value.incident_details
    assert "ClientPayloadError" in caught.value.incident_details
    assert "STREAM_CAPTURE_TAIL" not in str(caught.value)
    assert len(captured) == len(provider._session.requests) == 1


@pytest.mark.parametrize("error_type", [TimeoutError, aiohttp.ClientConnectionError])
@pytest.mark.parametrize("recovered", [True, False])
def test_production_warning_handler_groups_retries_and_terminal_wrapper(error_type, recovered, production_handler):
    errors = [error_type("first private transport cause"), error_type("second private transport cause")]
    responses = [Response(error=error) for error in errors]
    if recovered:
        responses.append(success())
    provider = provider_for(responses, retry_attempts=len(responses))
    if recovered:
        assert asyncio.run(provider.generate_response(MESSAGES)) == "ok"
    else:
        with pytest.raises(RuntimeError) as caught:
            asyncio.run(provider.generate_response(MESSAGES))
        assert caught.value.__cause__ is errors[-1]
        logging.getLogger("synthetic.outer").error(
            "Outer provider handler", exc_info=(type(caught.value), caught.value, caught.value.__traceback__),
        )
        assert caught.value.incident_id == errors[0].incident_id
    store = production_handler
    incident = store.get(0)
    assert store.get(1) is None
    assert incident.incident_id == errors[0].incident_id == errors[1].incident_id
    assert "first private transport cause" in incident.format_report()
    assert "second private transport cause" in incident.format_report()
    assert "https://primary.example.test/v1/chat/completions" in incident.details
    assert len(provider._session.requests) == len(responses)


def test_cancellation_in_next_attempt_preserves_prior_http_failure(production_handler):
    body = b"prior complete HTTP failure " + b"x" * 3000 + b" PRIOR HTTP TAIL"

    async def run():
        blocked = asyncio.Event()
        release = asyncio.Event()

        class PendingStream(Response):
            async def iter_any(self):
                yield b'data: {"choices":[{"delta":{"content":"healthy partial content"},"finish_reason":"length"}]}\n\n'
                blocked.set()
                await release.wait()

        provider = provider_for([
            Response(body, 503), PendingStream(headers={"Content-Type": "text/event-stream"}),
        ], retry_attempts=3)
        task = asyncio.create_task(provider.generate_response(MESSAGES))
        await blocked.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(provider._session.requests) == 2

    asyncio.run(run())
    report = production_handler.get(0)
    assert body.decode() in report.details
    assert '"attempt": "2/3"' in report.details
    assert "healthy partial content" not in report.details
    assert "CancelledError" not in report.format_report()
    assert production_handler.get(1) is None


@pytest.mark.parametrize("endpoint", ["chat", "models"])
def test_cancelled_non200_body_read_retains_status_without_unread_body(endpoint, production_handler):
    async def run():
        blocked = asyncio.Event()
        release = asyncio.Event()

        class PendingBody(Response):
            async def text(self):
                self.text_calls += 1
                blocked.set()
                await release.wait()
                return self.raw_body.decode()

        response = PendingBody(b"unread upstream body must not be claimed", 503)
        provider = provider_for([response], retry_attempts=3)
        request = provider.initialize() if endpoint == "models" else provider.generate_response(MESSAGES)
        task = asyncio.create_task(request)
        await blocked.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert response.text_calls == len(provider._session.requests) == 1

    asyncio.run(run())
    incident = production_handler.get(0)
    assert '"status": 503' in incident.details
    assert '"response_body_complete": false' in incident.details
    assert "unread upstream body" not in incident.format_report()
    assert "CancelledError" not in incident.format_report()
    assert production_handler.get(1) is None


@pytest.mark.parametrize("retry_attempts", [1, 4])
def test_real_store_redacts_registered_key_and_common_credentials(private_store, caplog, retry_attempts):
    key = "synthetic-private-provider-credential-12345"
    body = (
        f"upstream echoed {key}\nAuthorization: Bearer other-header-secret\n"
        "Cookie: private-session-cookie\n"
        "-----BEGIN PRIVATE KEY-----\nsynthetic-private-key-material\n-----END PRIVATE KEY-----\n"
        + "full useful explanation " + "x" * 405 + " EXACT FINAL UPSTREAM DETAIL"
    )
    response = Response(body.encode(), 400)
    provider = provider_for([response], api_key=key, retry_attempts=retry_attempts)
    with pytest.raises(ProviderRequestError) as caught:
        asyncio.run(provider.generate_response(MESSAGES))
    assert len(provider._session.requests) == response.text_calls == 1
    assert str(caught.value).startswith("Provider API error: 400: upstream echoed [REDACTED]")
    assert str(caught.value).endswith("full useful explanation " + "x" * 405 + " EXACT FINAL UPSTREAM DETAIL")
    incident = private_store.get(0)
    assert incident.incident_id == caught.value.incident_id
    assert private_store.get(1) is None
    report = incident.format_report()
    persisted = private_store.path.read_text()
    for secret in (key, "other-header-secret", "private-session-cookie", "synthetic-private-key-material"):
        assert secret not in report + persisted + str(caught.value) + repr(caught.value) + caplog.text
    assert "[REDACTED]" in report
    assert "x" * 405 + " EXACT FINAL UPSTREAM DETAIL" in report
    assert body in caught.value.incident_details
