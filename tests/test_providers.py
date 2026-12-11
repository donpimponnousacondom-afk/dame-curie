import asyncio
import copy
import json
from unittest.mock import AsyncMock

import pytest

from providers import (
    OpenAICompatibleProvider,
    ProviderIncompleteResponseError,
    ProviderRequestError,
    _is_content_policy_block,
)


@pytest.fixture(autouse=True)
def no_provider_retry_wait(monkeypatch):
    monkeypatch.setattr("providers.asyncio.sleep", AsyncMock())


class _FakeAsyncStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def iter_any(self):
        for chunk in self._chunks:
            yield chunk


def _sse_chunks_for(body):
    if not isinstance(body, dict):
        return []
    choices = body.get("choices") or []
    if not choices:
        return []
    message = choices[0].get("message") or {}
    delta = {"role": message.get("role", "assistant")}
    if "content" in message:
        delta["content"] = message.get("content") or ""
    if message.get("reasoning_content"):
        delta["reasoning_content"] = message["reasoning_content"]
    if message.get("reasoning_details"):
        delta["reasoning_details"] = message["reasoning_details"]
    if message.get("tool_calls"):
        delta["tool_calls"] = [
            {"index": i, **tc} for i, tc in enumerate(message["tool_calls"])
        ]
    frame = {"choices": [{"index": 0, "delta": delta, "finish_reason": "stop"}]}
    return [f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode("utf-8")]


class FakeResponse:
    status = 200
    headers = {}

    def __init__(self):
        self.content = _FakeAsyncStream(_sse_chunks_for(self._json_body()))

    def _json_body(self):
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, *, content_type=None):
        return self._json_body()

    async def text(self):
        return ""


class FakeToolCallResponse(FakeResponse):
    def _json_body(self):
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": "1"}],
                    }
                }
            ]
        }


class FakeReasoningOnlyResponse(FakeResponse):
    def _json_body(self):
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_details": [{"type": "reasoning.text", "text": "pong"}],
                    }
                }
            ]
        }


class FakeEmptyResponse(FakeResponse):
    """HTTP 200 with a valid assistant envelope but no usable output."""

    def _json_body(self):
        return {"choices": [{"message": {"role": "assistant", "content": ""}}]}


class FakeErrorResponse(FakeResponse):
    def __init__(self, status, text):
        self.status = status
        self._text = text
        self.content = _FakeAsyncStream([])

    async def text(self):
        return self._text


class FakeSession:
    def __init__(self, response=None):
        self.payloads = []
        self.urls = []
        self.closed = False
        self.response = response or FakeResponse()

    def post(self, url, json=None, timeout=None, headers=None, *, allow_redirects):
        assert allow_redirects is False
        self.urls.append(url)
        self.payloads.append(copy.deepcopy(json))
        return self.response


class FakeSequenceSession(FakeSession):
    def __init__(self, responses):
        super().__init__()
        self.responses = list(responses)

    def post(self, url, json=None, timeout=None, headers=None, *, allow_redirects):
        assert allow_redirects is False
        self.urls.append(url)
        self.payloads.append(copy.deepcopy(json))
        return self.responses.pop(0)


def test_append_tool_call_arguments_accepts_dict():
    """GLM-style providers send arguments as an object, not a JSON string."""
    from providers import _append_tool_call_arguments, _extract_partial_explanation

    slot = {"function": {"name": "send_message", "arguments": ""}}
    _append_tool_call_arguments(
        slot,
        {"explanation": "replying", "content": "hello"},
    )
    args = slot["function"]["arguments"]
    assert isinstance(args, str)
    parsed = json.loads(args)
    assert parsed["content"] == "hello"
    assert _extract_partial_explanation(args) == "replying"
    assert _extract_partial_explanation(parsed) == "replying"


@pytest.mark.parametrize("streaming", [{}, {"stream": True}])
def test_generate_response_returns_native_tool_calls(streaming):
    """generate_response now supports native tool_calls instead of rejecting them."""
    provider = OpenAICompatibleProvider("http://example.test", "base-model", 10, 0.5, extra_body=streaming)
    provider.available = True
    provider._session = FakeSession(FakeToolCallResponse())

    async def run():
        content = await provider.generate_response([{"role": "user", "content": "hi"}])
        # Content may be empty when the model only emits tool_calls
        assert content == ""
        assert len(provider._last_tool_calls) == 1
        assert provider._last_tool_calls[0]["id"] == "1"
        assert content.tool_calls == provider._last_tool_calls

    asyncio.run(run())


@pytest.mark.parametrize("model", ["deepseek-v4-flash", "deepseek/deepseek-v4.1-flash:nitro", "grok-4.6", "unknown/new-model"])
@pytest.mark.parametrize("streaming", [{}, {"stream": True}])
def test_reasoning_only_response_is_terminal(model, streaming):
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1", model, 10, 0.5,
        retry_attempts=5, empty_response_retries=3, extra_body=streaming,
    )
    provider.available = True
    session = FakeSequenceSession([FakeReasoningOnlyResponse(), FakeResponse()])
    provider._session = session

    with pytest.raises(ProviderIncompleteResponseError):
        asyncio.run(provider.generate_chat_completion([{"role": "user", "content": "hi"}]))

    assert session.urls == ["http://primary.test/v1/chat/completions"]
    assert len(session.payloads) == len(session.responses) == 1


@pytest.mark.parametrize("model", ["deepseek-v4-flash", "grok-4.6"])
@pytest.mark.parametrize("answer", [
    {"content": "answer"},
    {"content": None, "tool_calls": [{
        "id": "call_1", "type": "function",
        "function": {"name": "lookup", "arguments": '{"query":"synthetic"}'},
    }]},
])
def test_reasoning_with_answer_or_native_tool_calls_is_preserved(model, answer):
    provider = OpenAICompatibleProvider("http://example.test", model, 10, 0.5, extra_body={"stream": True})
    provider.available = True
    response = FakeReasoningOnlyResponse()
    response.content = _FakeAsyncStream(_sse_chunks_for({"choices": [{"message": {
        "role": "assistant", "reasoning_content": "private scratchpad", **answer,
    }}]}))
    session = FakeSession(response)
    provider._session = session

    message = asyncio.run(provider.generate_chat_completion([{"role": "user", "content": "hi"}]))

    assert (message.get("content") or "") == (answer.get("content") or "")
    assert message.get("tool_calls") == answer.get("tool_calls")
    assert message["reasoning_content"] == "private scratchpad"
    assert len(session.payloads) == 1


@pytest.mark.parametrize("source", ["user", "tool"])
@pytest.mark.parametrize("mime,part", [("image/png", "image_url"), ("video/mp4", "video_url"), ("audio/mpeg", "input_audio")])
def test_media_unsupported_everywhere_raises_visible_error(mime, part, source):
    provider = OpenAICompatibleProvider("http://primary.test/v1", "text-only-model", enable_audio_input=True)
    provider.available = True
    provider._session = session = FakeSequenceSession([
        FakeErrorResponse(404, '{"error":{"message":"No endpoints found that support this media"}}'),
        FakeResponse(),
    ])
    messages = [{"role": "user", "content": "what is this"}]
    media = [{"b64": "img", "mime_type": mime}]
    if source == "tool":
        messages += [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "see_image", "arguments": "{}"}}
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "Tool see_image: Attached image"},
        ]
        media = [{"b64": "img", "mime_type": mime, "source": "tool"}]
    original = copy.deepcopy((messages, media))

    with pytest.raises(ProviderRequestError, match="No endpoints found that support this media"):
        asyncio.run(provider.generate_chat_completion(messages, media=media))

    assert len(session.payloads) == 1
    sent = session.payloads[0]["messages"]
    if source == "tool":
        # Tool media follows the tool results in its own user message.
        assert sent[0]["content"] == "what is this"
        assert sent[-1]["role"] == "user"
        assert sent[-1]["content"][0]["text"].startswith("Media returned by your tool calls in this turn")
        assert sent[-1]["content"][1]["type"] == part
        assert len(sent) == len(messages) + 1
    else:
        assert sent[0]["content"][0] == {"type": "text", "text": "what is this"}
        assert sent[0]["content"][1]["type"] == part
    assert (messages, media) == original
    assert len(session.responses) == 1


GEMINI_PROMPT_BLOCK = (
    "The prompt could not be submitted. The prompt contains sensitive words that "
    "violate Google's (https://policies.google.com/terms/generative-ai/use-policy). "
    "Try rephrasing the prompt. If you think this was an error, "
    "(https://ai.google.dev/gemini-api/docs/troubleshooting)."
)


def test_content_policy_http_error_detected_without_false_positives():
    assert _is_content_policy_block(400, GEMINI_PROMPT_BLOCK)
    assert _is_content_policy_block(400, '{"blockReason":"PROHIBITED_CONTENT"}')
    # Adjacent 400s that have their own handlers must not be swallowed here.
    assert not _is_content_policy_block(400, "maximum context length is 8192 tokens")
    assert not _is_content_policy_block(400, "DEGRADED function cannot be invoked")
    assert not _is_content_policy_block(400, "unknown variant `image_url`")
    assert not _is_content_policy_block(429, GEMINI_PROMPT_BLOCK)


def test_policy_block_fails_over_once_and_never_returns_the_notice():
    provider = OpenAICompatibleProvider(
        base_url="http://primary.test",
        model="gemini-3.7-flash-low",
        max_tokens=256,
        temperature=0.7,
        retry_attempts=3,
    )
    provider.available = True

    calls = []

    class _BlockedResponse(FakeResponse):
        def _json_body(self):
            return {
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": GEMINI_PROMPT_BLOCK,
                        },
                        "finish_reason": "stop",
                    }
                ]
            }

    class _AnswerResponse(FakeResponse):
        def _json_body(self):
            return {
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "real answer"},
                        "finish_reason": "stop",
                    }
                ]
            }

    class PolicyBlockSession(FakeSession):
        def post(self, url, json=None, timeout=None, headers=None, *, allow_redirects):
            assert allow_redirects is False
            calls.append(url)
            self.urls.append(url)
            self.payloads.append(copy.deepcopy(json))
            return _BlockedResponse() if "primary.test" in url else _AnswerResponse()

    provider._session = PolicyBlockSession()

    async def run():
        return await provider.generate_chat_completion(
            [{"role": "user", "content": "something spicy"}]
        )

    with pytest.raises(ProviderRequestError, match="Prompt was blocked by the provider's content policy"):
        asyncio.run(run())

    assert calls == ["http://primary.test/chat/completions"]
    assert provider._session.payloads == [{
        "model": "gemini-3.7-flash-low", "max_tokens": 256, "temperature": 0.7,
        "messages": [{"role": "user", "content": "something spicy"}],
    }]


def test_audio_attaches_as_input_audio_when_enabled():
    provider = OpenAICompatibleProvider(
        "http://example.test", "omni-model", 10, 0.5, enable_audio_input=True
    )
    provider.available = True
    session = FakeSession()
    provider._session = session

    async def run():
        await provider.generate_chat_completion(
            [{"role": "user", "content": "[User attached media]"}],
            media=[{"b64": "AAA", "mime_type": "audio/mpeg"}],
        )

    asyncio.run(run())
    parts = session.payloads[0]["messages"][0]["content"]
    audio = [p for p in parts if isinstance(p, dict) and p.get("type") == "input_audio"]
    assert audio == [
        {"type": "input_audio", "input_audio": {"data": "AAA", "format": "mp3"}}
    ]


@pytest.mark.parametrize("blob,mime", [(b"\xff\xd8\xfftest", "image/jpeg"), (b"GIF89atest", "image/gif"), (b"RIFF1234WEBPtest", "image/webp")])
def test_legacy_images_keep_actual_raster_mime(blob, mime):
    import base64

    provider = OpenAICompatibleProvider("http://example.test", "vision-model", 10, 0.5)
    provider.available = True
    provider._session = session = FakeSession()
    encoded = base64.b64encode(blob).decode()
    asyncio.run(provider.generate_chat_completion([{"role": "user", "content": "inspect"}], images=[encoded]))
    image = session.payloads[0]["messages"][0]["content"][-1]["image_url"]
    assert image["url"] == f"data:{mime};base64,{encoded}"
