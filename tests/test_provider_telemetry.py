import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from provider_telemetry import (
    OutputObservation,
    build_call_metrics,
    count_tokens,
    local_encoding,
    token_count,
)
from providers import OpenAICompatibleProvider, ProviderIncompleteResponseError
from test_provider_resilience import DONE, StreamResponse
from test_providers import (
    FakeEmptyResponse,
    FakeSequenceSession,
    FakeSession,
)


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr("providers.asyncio.sleep", sleep)
    return sleep


def json_response(message=None, **fields):
    body = {"choices": [{"message": message or {"content": "hello"}}], **fields}
    return StreamResponse([json.dumps(body).encode()], "application/json")


def sse_frame(delta=None, **fields):
    body = {"choices": [{"delta": delta}]} if delta is not None else {}
    return b"data: " + json.dumps({**body, **fields}).encode() + b"\n\n"


def provider_for(responses, *, model="model", **kwargs):
    provider = OpenAICompatibleProvider(
        "https://user:synthetic@example.test/v1?secret=synthetic",
        model,
        8192,
        0.6,
        **kwargs,
    )
    provider.available = True
    provider._session = FakeSequenceSession(responses)
    return provider


def metrics_for(response, message=None, stream=True, model="model"):
    observation = OutputObservation()
    observation.observe(message or {"content": "héllo 世界"}, 11.0)
    observation.finished_s = 14.0
    return build_call_metrics(
        response,
        {"messages": [{"role": "user", "content": "hello"}]},
        observation,
        provider="example.test",
        endpoint="primary",
        model=model,
        request_start=10.0,
        stream=stream,
        attempt=1,
    )


def test_deepseek_reports_measured_usage_before_the_local_estimate() -> None:
    """Only missing provider counts use the matching offline tokenizer."""
    from context_tokens import token_count
    from provider_telemetry import request_text

    model = "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast"
    payload = {"messages": [{"role": "user", "content": "hello"}]}
    local = metrics_for({}, model=model)
    assert local.input_source == local.output_source == "deepseek-v4.1-1214"
    assert local.input_tokens == token_count(request_text(payload))
    assert local.output_tokens == token_count("héllo 世界")
    reported = metrics_for({"usage": {"prompt_tokens": 1003, "completion_tokens": 452}}, model=model)
    assert reported.input_source == reported.output_source == "provider"
    assert (reported.input_tokens, reported.output_tokens) == (1003, 452)


def test_tokenizer_verifies_hash_even_when_disk_cache_disabled(monkeypatch):
    from pathlib import Path

    local_encoding.cache_clear()
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", "")
    monkeypatch.setattr(Path, "read_bytes", lambda self: b"corrupt synthetic asset")
    with pytest.raises(ValueError, match="hash mismatch"):
        local_encoding()
    local_encoding.cache_clear()


@pytest.mark.parametrize(
    "value, expected",
    [
        (0, 0),
        (12, 12),
        (12.0, 12),
        ("1200", 1200),
        ("1200.0", 1200),
        ("1.2e3", 1200),
        (" 12 ", 12),
    ],
)
def test_finite_integer_counts(value, expected):
    assert token_count(value) == expected


def test_reasoning_only_usage_estimates_visible_not_observed_reasoning_twice():
    metrics = metrics_for(
        {"usage": {"completion_tokens_details": {"reasoning_tokens": 7}}},
        {"content": "answer", "reasoning_content": "observed thought"},
    )
    assert metrics.output_tokens == count_tokens("answer") + 7
    assert metrics.output_source == "mixed"
    assert metrics.estimated
    assert metrics.input_source == "cl100k_base"


@pytest.mark.parametrize(
    "message",
    [
        {"content": "hello"},
        {"reasoning_content": "thinking"},
        {"reasoning": "thinking"},
        {"reasoning_details": [{"type": "reasoning.text", "text": "thinking"}]},
        {"reasoning_details": [{"type": "reasoning.summary", "summary": "thinking"}]},
        {"tool_calls": [{"function": {"name": "tool"}}]},
        {"tool_calls": [{"function": {"arguments": "{"}}]},
        {"tool_calls": [{"function": {"arguments": {}}}]},
    ],
)
def test_generated_payload_starts_ttft(message):
    observation = OutputObservation()
    observation.observe(message, 12)
    observation.observe({"content": "later"}, 15)
    assert observation.first_token_s == 12


def test_unicode_tools_stream_and_json_counts_match():
    args = json.dumps(
        {"text": "héllo 世界", "reasoning": "réfléchir"}, ensure_ascii=False
    )
    message = {
        "content": "Answer",
        "reasoning_content": "思考",
        "tool_calls": [{"function": {"name": "lookup", "arguments": args}}],
    }
    stream = StreamResponse(
        [
            sse_frame({"content": "Ans", "reasoning_content": "思"}),
            sse_frame({"content": "wer", "reasoning_content": "考"}),
            sse_frame(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {"name": "look", "arguments": args[:10]},
                        }
                    ]
                }
            ),
            sse_frame(
                {
                    "tool_calls": [
                        {"index": 0, "function": {"name": "up", "arguments": args[10:]}}
                    ]
                }
            ),
            DONE,
        ]
    )
    provider = provider_for([stream, json_response(message)])
    results = [asyncio.run(provider.generate_response([])) for _ in range(2)]
    assert (
        results[0].metrics.output_tokens
        == results[1].metrics.output_tokens
        == count_tokens("Answerlookup" + args + "思考")
    )
    assert results[0].metrics.output_bytes == results[1].metrics.output_bytes


def test_reasoning_only_is_terminal_and_custom_json_is_counted_once():
    custom = '{"name": "lookup", "arguments": {"reasoning": "test", "text": "世界"}}'
    provider = provider_for(
        [json_response({"content": None, "reasoning_content": custom}), json_response()],
        retry_attempts=5, empty_response_retries=3,
    )
    with pytest.raises(ProviderIncompleteResponseError):
        asyncio.run(provider.generate_response([], custom_tool_calls=True))
    assert len(provider._session.payloads) == len(provider._session.responses) == 1
    provider._session = FakeSession(json_response({"content": "answer", "reasoning_content": "thought"}))
    answered = asyncio.run(provider.generate_response([]))
    assert answered == "answer"
    assert answered.metrics.output_tokens == count_tokens("answerthought")
    assert answered.metrics.output_bytes == len("answerthought".encode())
    provider._session = FakeSession(
        StreamResponse([sse_frame({"content": custom}), DONE])
    )
    result = asyncio.run(provider.generate_response([], custom_tool_calls=True))
    assert result.tool_calls
    assert result.metrics.output_tokens == count_tokens(custom)
    assert result.metrics.output_bytes == len(custom.encode())


@pytest.mark.parametrize("configured", [{}, {"stream": False}, {"stream": True, "stream_options": {"include_usage": True}}])
def test_forced_json_removes_stream_options(no_wait, configured):
    provider = provider_for([FakeEmptyResponse(), json_response()], retry_attempts=2, extra_body=configured)
    result = asyncio.run(provider.generate_response([]))
    assert result.metrics.attempt == 2
    assert result.metrics.stream is False
    assert result.metrics.ttft_estimated
    assert result.metrics.output_tokens == count_tokens("hello")
    assert provider._session.payloads == [{
        "model": "model", "max_tokens": 8192, "temperature": 0.6,
        "messages": [], **configured,
    }] * 2
    assert [call.args[0] for call in no_wait.await_args_list] == [5]


@pytest.mark.parametrize("stream", [False, True])
def test_ollama_top_level_usage_survives_transport(stream):
    fields = {"prompt_eval_count": "10", "eval_count": "20"}
    response = (
        StreamResponse([sse_frame({"content": "hello"}, **fields), DONE])
        if stream
        else json_response(**fields)
    )
    result = asyncio.run(provider_for([response]).generate_response([]))
    assert result.metrics.input_tokens == 10
    assert result.metrics.output_tokens == 20
    assert result.metrics.input_source == result.metrics.output_source == "provider"
