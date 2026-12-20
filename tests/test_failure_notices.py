"""Root, 13 December 2026: she gets the exact cause of each failure in her next prompt."""

import asyncio
import logging
import time
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import bot_tools
from autonomy import AutonomyEngine, _action_feedback_line
from bot import DameCurieBot, ToolCircuitBreaker
from error_reporting import (
    FAILURE_NOTICE_HEADER,
    TURN_FAILURE_HEADER,
    FailureNotices,
    describe_failure,
)
from provider_telemetry import CallMetrics
from providers import ProviderRequestError, ProviderResult
from test_foreground_observability import Message, tool_call
from test_foreground_observability import foreground_bot, measured_call  # noqa: F401 - pytest fixtures, used by name
from test_prompt_tiers import LONG_TURN, _bot, _Memory, _message
from turn_budget import (
    ForegroundTurn,
    current_foreground_turn,
    reset_foreground_turn,
    set_foreground_turn,
)

AUDIO_400 = (
    'Provider API error: 400: {"error":{"code":null,"message":"input_audio content part requires '
    '`input_audio`, `audio_url`, or `file_id`","param":"input_audio","type":"invalid_request_error"}}'
)
VOICE = {"b64": "AAAA", "mime_type": "audio/ogg", "filename": "voice-message.ogg"}


def _with_voice_note(bot):
    bot._failure_notices = FailureNotices()
    bot._extract_media = AsyncMock(return_value=([], [dict(VOICE)]))
    bot._message_carries_media = lambda message: True
    bot._current_binary_media = lambda media: [
        item for item in media if item.get("b64")
    ]
    return bot


def test_the_audio_rejection_reaches_her_next_prompt_with_its_cause(foreground_bot):
    bot, message = _with_voice_note(foreground_bot), Message()
    bot._generate_response = AsyncMock(side_effect=ProviderRequestError(AUDIO_400))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    _sequence, notices = bot._failure_notices.pending("100")
    assert notices.startswith(FAILURE_NOTICE_HEADER)
    assert (
        "- Your reply to message 7 failed: an error stopped the turn. "
        f"Cause: ProviderRequestError: {AUDIO_400}. "
        "The request carried this media: voice-message.ogg (audio/ogg). "
        "The channel got an error reply."
    ) in notices
    assert len(message.channel.sent) == 1
    # The next prompt in that channel carries the notice and marks it as shown.
    prompt_bot = _bot(_Memory())
    prompt_bot._failure_notices = bot._failure_notices
    next_message = _message()
    next_message.channel.id = 100
    turn = ForegroundTurn(None, time.monotonic() + 60)

    async def build():
        token = set_foreground_turn(turn)
        try:
            return await DameCurieBot._build_messages(
                prompt_bot, next_message, LONG_TURN
            )
        finally:
            reset_foreground_turn(token)

    messages = asyncio.run(build())
    assert {"role": "system", "content": notices} in messages
    assert turn.failure_notice_sequence == _sequence


def test_a_refused_error_reply_is_not_claimed(foreground_bot):
    bot, message = _with_voice_note(foreground_bot), Message()
    bot._generate_response = AsyncMock(side_effect=ProviderRequestError(AUDIO_400))

    async def refuse(content=None, **kwargs):
        raise discord.Forbidden(
            SimpleNamespace(status=403, reason="synthetic"), "not allowed"
        )

    message.channel.send = refuse
    asyncio.run(DameCurieBot._handle_message(bot, message))
    _sequence, notices = bot._failure_notices.pending("100")
    assert AUDIO_400 in notices
    assert notices.endswith("The channel got no error reply.")


def test_error_replies_off_still_gives_her_the_cause(foreground_bot):
    bot, message = _with_voice_note(foreground_bot), Message()
    bot._control["error_replies"] = False
    bot._generate_response = AsyncMock(side_effect=ProviderRequestError(AUDIO_400))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    _sequence, notices = bot._failure_notices.pending("100")
    assert AUDIO_400 in notices
    assert notices.endswith("The channel got no error reply.")
    assert message.channel.sent == []


def test_a_failed_prompt_build_is_kept_for_her_next_prompt(foreground_bot):
    bot, message = _with_voice_note(foreground_bot), Message()
    bot._build_messages = AsyncMock(side_effect=KeyError("channel_history"))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    _sequence, notices = bot._failure_notices.pending("100")
    assert (
        "- Your reply to message 7 failed: the harness could not build the prompt. "
        "Cause: KeyError: 'channel_history'. "
        "The request carried this media: voice-message.ogg (audio/ogg). "
        "The channel got no error reply."
    ) in notices


def test_the_turn_deadline_names_the_request_media(foreground_bot, caplog):
    bot, message = _with_voice_note(foreground_bot), Message()
    bot._control["turn_deadline_seconds"] = 1

    async def slow(*args, **kwargs):
        await asyncio.sleep(5)

    bot._generate_response = AsyncMock(side_effect=slow)
    with caplog.at_level(logging.WARNING):
        asyncio.run(DameCurieBot._handle_message(bot, message))
    assert "Foreground turn deadline of 1 seconds expired in channel 100" in caplog.text
    _sequence, notices = bot._failure_notices.pending("100")
    assert notices.endswith(
        "- Your reply to message 7 failed: the foreground turn deadline of 1 seconds expired. "
        "The request carried this media: voice-message.ogg (audio/ogg). "
        "The channel got an error reply."
    )


def test_the_turn_deadline_names_the_media_of_a_late_edit(foreground_bot):
    bot, message = _with_voice_note(foreground_bot), Message()
    bot._control["turn_deadline_seconds"] = 1
    edited = {"b64": "BBBB", "mime_type": "audio/mpeg", "filename": "edited.mp3"}

    async def refresh(
        context, message, content, media, active_media, summary, messages
    ):
        return message, content, [edited], [edited], summary, messages

    async def slow(*args, **kwargs):
        await asyncio.sleep(5)

    bot._apply_inflight_refresh = refresh
    bot._generate_response = AsyncMock(side_effect=slow)
    asyncio.run(DameCurieBot._handle_message(bot, message))
    notices = bot._failure_notices.pending("100")[1]
    assert "The request carried this media: edited.mp3 (audio/mpeg)." in notices
    assert "voice-message.ogg" not in notices


def test_a_failed_error_reply_after_an_empty_answer_gives_one_notice(
    foreground_bot, measured_call
):
    bot, message = foreground_bot, Message()
    bot._failure_notices = FailureNotices()
    bot._generate_response = AsyncMock(
        return_value=ProviderResult("", metrics=measured_call)
    )

    async def broken(content=None, **kwargs):
        raise discord.HTTPException(
            SimpleNamespace(status=500, reason="synthetic"), "server error"
        )

    message.channel.send = broken
    asyncio.run(DameCurieBot._handle_message(bot, message))
    _sequence, notices = bot._failure_notices.pending("100")
    assert notices.count("- Your reply to message 7 failed") == 1
    assert notices.endswith(
        "failed: the provider answered with no visible text and no tool calls. "
        "The channel got no error reply."
    )


def test_a_usable_reply_removes_only_the_notices_that_she_saw(
    foreground_bot, measured_call
):
    bot, message = foreground_bot, Message()
    bot._failure_notices = FailureNotices()
    bot._failure_notices.record("100", "seen failure")
    bot._failure_notices.record("200", "other channel failure")
    built = bot._build_messages

    async def build(*args, **kwargs):
        sequence, block = bot._failure_notices.pending("100")
        current_foreground_turn().failure_notice_sequence = sequence
        return [{"role": "system", "content": block}, *(await built(*args, **kwargs))]

    async def generate(*args, **kwargs):
        bot._failure_notices.record("100", "failure during the request")
        return ProviderResult("Answer", metrics=measured_call)

    bot._build_messages = AsyncMock(side_effect=build)
    bot._generate_response = AsyncMock(side_effect=generate)
    bot._dispatch_tool_calls = AsyncMock(return_value=("Answer", [], []))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    sent = bot._generate_response.call_args.args[0]
    assert sent[0]["content"].endswith("- seen failure")
    _sequence, notices = bot._failure_notices.pending("100")
    assert "seen failure" not in notices
    assert "- failure during the request" in notices
    assert "- other channel failure" in bot._failure_notices.pending("200")[1]


def test_a_failed_request_keeps_the_notices(foreground_bot):
    bot, message = foreground_bot, Message()
    bot._failure_notices = FailureNotices()
    bot._failure_notices.record("100", "older failure")
    built = bot._build_messages

    async def build(*args, **kwargs):
        sequence, block = bot._failure_notices.pending("100")
        current_foreground_turn().failure_notice_sequence = sequence
        return [{"role": "system", "content": block}, *(await built(*args, **kwargs))]

    bot._build_messages = AsyncMock(side_effect=build)
    bot._generate_response = AsyncMock(side_effect=ProviderRequestError(AUDIO_400))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert bot._generate_response.call_args.args[0][0]["content"].endswith(
        "- older failure"
    )
    _sequence, notices = bot._failure_notices.pending("100")
    assert "- older failure" in notices
    assert AUDIO_400 in notices


def test_the_notices_are_in_her_prompt():
    bot = _bot(_Memory())
    bot._failure_notices = FailureNotices()
    bot._failure_notices.record("123", "Your reply to message 1 failed: boom.")
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), LONG_TURN))
    assert {
        "role": "system",
        "content": FAILURE_NOTICE_HEADER + "\n- Your reply to message 1 failed: boom.",
    } in messages


def test_the_prompt_budget_does_not_trim_the_notices():
    notices = FailureNotices()
    notices.record("1", "Your reply to message 1 failed: " + "x" * 600)
    _sequence, block = notices.pending("1")
    messages = [
        {"role": "system", "content": "static"},
        {"role": "system", "content": "dynamic " + "123" * 40_000},
        {"role": "system", "content": block},
        {"role": "user", "content": "hello"},
    ]
    budget_bot = SimpleNamespace(_control={"prompt_context_tokens": 18_000})
    out = DameCurieBot._apply_prompt_budget(budget_bot, messages)
    assert len(out[1]["content"]) < 120_000
    assert out[2]["content"] == block


def test_a_long_cause_keeps_its_start_and_end_and_states_the_omission():
    notices = FailureNotices()
    notices.record("1", "start " + "m" * 2000 + " end")
    _sequence, block = notices.pending("1")
    line = block.split("\n")[1]
    assert line.startswith("- start ")
    assert line.endswith(" end")
    assert "characters omitted" in line
    assert len(line) <= 770


def test_repeats_are_counted_and_the_limit_is_stated():
    notices = FailureNotices()
    notices.record("1", "same")
    notices.record("1", "same")
    assert notices.pending("1")[1].endswith("- same (this happened 2 times)")
    for index in range(9):
        notices.record("1", f"failure {index}")
    block = notices.pending("1")[1]
    assert (
        "- 2 older failure notice(s) were dropped because of the limit of 8." in block
    )
    assert "- same" not in block
    assert "- failure 8" in block


def test_the_cause_names_the_chain_and_hides_credentials():
    try:
        try:
            raise ConnectionResetError("peer reset")
        except ConnectionResetError as exc:
            raise RuntimeError("Provider request failed api_key=sk-live-123") from exc
    except RuntimeError as exc:
        text = describe_failure(exc)
    assert text == (
        "RuntimeError: Provider request failed api_key=[REDACTED] "
        "<- caused by ConnectionResetError: peer reset"
    )
    assert describe_failure(TimeoutError()) == "TimeoutError (no message)"


def test_a_header_in_one_cause_does_not_hide_the_rest_of_the_chain():
    try:
        try:
            raise ConnectionResetError("peer reset")
        except ConnectionResetError as exc:
            raise RuntimeError(
                "Rejected Authorization: Bearer secret\nretry later"
            ) from exc
    except RuntimeError as exc:
        text = describe_failure(exc)
    assert text == (
        "RuntimeError: Rejected Authorization: [REDACTED] retry later "
        "<- caused by ConnectionResetError: peer reset"
    )


def test_a_long_chain_keeps_every_exception():
    error = ValueError("first")
    for index, kind in enumerate((KeyError, OSError, RuntimeError, TypeError)):
        try:
            raise kind(f"level {index}") from error
        except kind as exc:
            error = exc
    assert describe_failure(error) == (
        "TypeError: level 3 <- caused by RuntimeError: level 2 <- caused by OSError: level 1 "
        "<- caused by KeyError: 'level 0' <- caused by ValueError: first"
    )


def test_an_acknowledgement_keeps_the_occurrences_that_came_later():
    notices = FailureNotices()
    notices.record("1", "same")
    shown, _block = notices.pending("1")
    notices.record("1", "same")
    notices.acknowledge("1", shown)
    assert notices.pending("1")[1].endswith("- same")
    for index in range(9):
        notices.record("2", f"failure {index}")
    notices.acknowledge("2", 0)
    assert "- 1 older failure notice(s) were dropped" in notices.pending("2")[1]


def test_autonomy_action_errors_are_redacted():
    line = _action_feedback_line(
        {
            "action_kind": "run_tool",
            "tool_called": "fetch",
            "result": "error",
            "error": "denied api_key=sk-live-123",
        }
    )
    assert line.endswith("ran fetch:  -> error (denied api_key=[REDACTED])")


def test_the_action_feedback_line_shows_its_error():
    line = _action_feedback_line(
        {
            "action_kind": "post_channel",
            "target": "#general",
            "content_summary": "hello",
            "result": "error",
            "error": "Missing Permissions\n(403)",
        }
    )
    assert line.endswith(
        "post_channel to #general: hello -> error (Missing Permissions (403))"
    )


def test_repeats_are_bounded_and_say_at_least():
    notices = FailureNotices()
    for _index in range(150):
        notices.record("1", "same")
    assert notices.pending("1")[1].endswith("- same (this happened at least 100 times)")
    assert len(notices._channels["1"][0].sequences) == 100


def test_a_drop_after_the_prompt_was_built_survives_its_acknowledgement():
    notices = FailureNotices()
    for index in range(8):
        notices.record("1", f"failure {index}")
    shown, block = notices.pending("1")
    assert "dropped" not in block
    notices.record("1", "failure 8")
    notices.acknowledge("1", shown)
    block = notices.pending("1")[1]
    assert "- 1 older failure notice(s) were dropped" in block
    assert block.endswith("- failure 8")


def test_the_planner_tool_feedback_is_redacted():
    feedback = AutonomyEngine._tool_loop_feedback(
        [
            {
                "kind": "run_tool",
                "tool_called": "fetch",
                "result": "error",
                "error": "denied api_key=sk-live-123",
            }
        ]
    )
    assert "- fetch FAILED: denied api_key=[REDACTED]" in feedback
    assert "sk-live-123" not in feedback


def test_a_reply_parent_that_cannot_be_fetched_is_named():
    async def refuse(message_id):
        raise discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
        )

    message = SimpleNamespace(
        reference=SimpleNamespace(message_id=5, resolved=None),
        channel=SimpleNamespace(fetch_message=refuse),
        flags=None,
    )
    bot = SimpleNamespace(_reply_parent=lambda current: None)
    line = asyncio.run(DameCurieBot._ensure_reply_chain_resolved(bot, message))
    assert line == (
        "The harness could not fetch reply parent 5 (NotFound: 404 Not Found (error code: 0): "
        "Unknown Message). Its text and attachments could not be checked."
    )


def _sent_messages(bot):
    return bot._generate_response.await_args.args[0]


def test_her_request_names_the_missing_reply_parent(foreground_bot, measured_call):
    bot, message = foreground_bot, Message()
    line = "The harness could not fetch reply parent 5 (NotFound: gone). Its text and attachments could not be checked."
    bot._ensure_reply_chain_resolved = AsyncMock(return_value=line)
    bot._generate_response = AsyncMock(
        return_value=ProviderResult("ok", metrics=measured_call)
    )
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert {
        "role": "system",
        "content": f"{TURN_FAILURE_HEADER}\n- {line}",
    } in _sent_messages(bot)


@pytest.mark.parametrize(
    "line",
    [
        "What did Hazel say this week?",
        "We talked last night.",
        "Do not search for it. It is an old conversation.",
        "What did you call our new model?",
        "Search for python.org.",
    ],
)
def test_chat_waits_for_the_model_to_request_search(
    foreground_bot: SimpleNamespace, measured_call: CallMetrics, line: str
) -> None:
    """The first provider call gets no unsolicited search results."""
    bot = foreground_bot
    search = bot_tools.WebSearchTool(bot)
    search.execute = AsyncMock(return_value="unrelated search result")
    bot.tools = {"web_search": search}
    bot._generate_response = AsyncMock(
        return_value=ProviderResult("Reply", metrics=measured_call)
    )
    asyncio.run(DameCurieBot._handle_message(bot, Message(), line))
    search.execute.assert_not_awaited()
    assert "unrelated search result" not in str(_sent_messages(bot))


@pytest.mark.parametrize("failure", [False, True])
def test_model_can_request_one_web_search(
    foreground_bot: SimpleNamespace, measured_call: CallMetrics, monkeypatch: pytest.MonkeyPatch,
    failure: bool,
) -> None:
    """Pass one model-selected query through the real schema, dispatcher and search tool."""
    bot = foreground_bot
    for name in ("_build_openai_tools", "_select_tool_protocol", "_native_tools_enabled", "_dispatch_tool_calls"):
        setattr(bot, name, MethodType(getattr(DameCurieBot, name), bot))
    bot._tool_breaker = ToolCircuitBreaker()
    bot.memory.store_web_results = AsyncMock(return_value=1)
    bot.tools = {"web_search": bot_tools.WebSearchTool(bot)}
    service = Mock()
    if failure:
        error = RuntimeError("Authorization: Bearer sk-live-123")
        error.__cause__ = TimeoutError()
        service.return_value.text.side_effect = error
    else:
        service.return_value.text.return_value = [
            {"title": "Official reference", "href": "https://example.org/ref", "body": "Python syntax."}
        ]
    monkeypatch.setattr(bot_tools, "_DDGS_AVAILABLE", True)
    monkeypatch.setattr(bot_tools, "_DDGS", service)
    requested = tool_call("web_search", query="Python language reference")
    bot._generate_response = AsyncMock(
        side_effect=[
            ProviderResult("", tool_calls=[requested], metrics=measured_call),
            ProviderResult("Found it.", metrics=measured_call),
        ]
    )
    asyncio.run(DameCurieBot._handle_message(bot, Message(), "Look this up: python.org"))
    service.return_value.text.assert_called_once_with(
        "Python language reference", max_results=5, backend="auto"
    )
    first, second = bot._generate_response.await_args_list
    assert [item["function"]["name"] for item in first.kwargs["tools"]] == ["web_search"]
    assert "Official reference" not in str(first.args[0])
    result = next(item for item in second.args[0] if item["role"] == "tool")
    assert result["tool_call_id"] == requested["id"]
    if failure:
        bot.memory.store_web_results.assert_not_awaited()
        assert "sk-live-123" not in result["content"]
        assert (
            "Error searching: RuntimeError: Authorization: [REDACTED] "
            "<- caused by TimeoutError (no message)"
        ) in result["content"]
    else:
        bot.memory.store_web_results.assert_awaited_once()
        assert "Official reference" in result["content"]


@pytest.mark.parametrize("images", [True, False])
def test_youtube_frames_and_transcript_survive_without_a_web_lookup(
    foreground_bot: SimpleNamespace, measured_call: CallMetrics, images: bool,
) -> None:
    """Keep the text, and send permitted images only as media, even with an inline tool result."""
    bot = foreground_bot
    bot.config.ENABLE_IMAGE_INPUT = images
    video = "A transcript. __IMAGE_B64__YWJj__END_IMAGE_B64__"
    bot.tools = {
        "youtube": SimpleNamespace(execute=AsyncMock(return_value=video)),
        "web_search": SimpleNamespace(execute=AsyncMock(return_value="unwanted web lookup")),
    }
    bot._reply_parent = lambda message: None
    bot._generate_response = AsyncMock(return_value=ProviderResult("Reply", metrics=measured_call))
    turn = ForegroundTurn(None, time.monotonic() + 60)
    token = set_foreground_turn(turn)
    try:
        asyncio.run(DameCurieBot._handle_message_inner(bot, Message(), "This week https://youtu.be/abc"))
    finally:
        reset_foreground_turn(token)
    bot.tools["web_search"].execute.assert_not_awaited()
    assert {
        "role": "system",
        "content": (
            "YouTube tool was auto-invoked for the link(s) above. "
            "Use this data (transcript, timestamps, frames) to answer; "
            "do not just describe a thumbnail.\n\nTool youtube (auto): A transcript."
        ),
    } in _sent_messages(bot)
    expected = [("youtube_tool", "YWJj")] if images else []
    assert [(item["source"], item["b64"]) for item in turn.request_media] == expected
    assert bot._generate_response.await_args.kwargs["media"] == turn.request_media


def test_a_failed_automatic_youtube_lookup_is_named(foreground_bot, measured_call):
    bot, message = foreground_bot, Message()
    bot.tools = {
        "youtube": SimpleNamespace(execute=AsyncMock(side_effect=TimeoutError()))
    }
    bot._reply_parent = lambda current: None
    bot._generate_response = AsyncMock(
        return_value=ProviderResult("ok", metrics=measured_call)
    )
    asyncio.run(
        DameCurieBot._handle_message(
            bot, message, "watch https://youtu.be/abc?api_key=sk-live-123"
        )
    )
    assert {
        "role": "system",
        "content": f"{TURN_FAILURE_HEADER}\n- Automatic YouTube lookup of "
        "https://youtu.be/abc?api_key=[REDACTED] failed "
        "(TimeoutError (no message)). No result was retrieved for this link.",
    } in _sent_messages(bot)


def test_the_prompt_budget_does_not_trim_the_turn_failures():
    # The real layout: the turn failures follow the live input, then the tool rounds.
    block = f"{TURN_FAILURE_HEADER}\n- failed lookup"

    def round_(call_id):
        call = {
            "id": call_id,
            "type": "function",
            "function": {"name": "web_search", "arguments": "{}"},
        }
        return [
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call_id, "content": "123" * 20_000},
        ]

    messages = [
        {"role": "system", "content": "static"},
        {"role": "system", "content": "dynamic " + "d" * 60_000},
        {"role": "user", "content": "hello"},
        {"role": "system", "content": block},
        *round_("one"),
        *round_("two"),
    ]
    budget_bot = SimpleNamespace(_control={"prompt_context_tokens": 18_000})
    out = DameCurieBot._apply_prompt_budget(budget_bot, messages)
    assert {"role": "system", "content": block} in out
    assert not any(item.get("tool_call_id") == "one" for item in out)


def test_a_failed_media_extraction_does_not_skip_the_reply_parent(
    foreground_bot, measured_call
):
    bot, message = foreground_bot, Message()
    line = "The harness could not fetch reply parent 5 (NotFound: gone). Its text and attachments could not be checked."
    bot._ensure_reply_chain_resolved = AsyncMock(return_value=line)
    bot._extract_media = AsyncMock(side_effect=RuntimeError("media down"))
    bot._generate_response = AsyncMock(
        return_value=ProviderResult("ok", metrics=measured_call)
    )
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert {
        "role": "system",
        "content": f"{TURN_FAILURE_HEADER}\n- {line}",
    } in _sent_messages(bot)


def test_a_long_turn_failure_keeps_its_start_and_end(
    foreground_bot: SimpleNamespace, measured_call: CallMetrics
) -> None:
    """A long failure still identifies the cause at both ends."""
    bot, message = foreground_bot, Message()
    bot._ensure_reply_chain_resolved = AsyncMock(
        return_value="Reply fetch failed: " + "x" * 5000 + " END"
    )
    bot._generate_response = AsyncMock(
        return_value=ProviderResult("ok", metrics=measured_call)
    )
    asyncio.run(DameCurieBot._handle_message(bot, message))
    block = next(
        item["content"]
        for item in _sent_messages(bot)
        if str(item.get("content")).startswith(TURN_FAILURE_HEADER)
    )
    assert "characters omitted" in block
    assert "\n- Reply fetch failed: xxx" in block
    assert block.endswith(" END")
    assert len(block) < len(TURN_FAILURE_HEADER) + 800
