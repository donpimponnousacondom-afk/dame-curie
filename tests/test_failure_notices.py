"""Root, 13 December 2026: she gets the exact cause of each failure in her next prompt."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from autonomy import _action_feedback_line
from bot import DameCurieBot
from error_reporting import FAILURE_NOTICE_HEADER, FailureNotices, describe_failure
from providers import ProviderRequestError, ProviderResult
from test_foreground_observability import Message, foreground_bot, measured_call  # noqa: F401 - pytest fixtures, used by name
from test_prompt_tiers import LONG_TURN, _bot, _Memory, _message
from turn_budget import current_foreground_turn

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


def test_error_replies_off_still_gives_her_the_cause(foreground_bot):
    bot, message = _with_voice_note(foreground_bot), Message()
    bot._control["error_replies"] = False
    bot._generate_response = AsyncMock(side_effect=ProviderRequestError(AUDIO_400))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    _sequence, notices = bot._failure_notices.pending("100")
    assert AUDIO_400 in notices
    assert notices.endswith("The channel got no error reply.")
    assert message.channel.sent == []


def test_a_failed_prompt_build_is_in_her_next_prompt(foreground_bot):
    bot, message = foreground_bot, Message()
    bot._failure_notices = FailureNotices()
    bot._build_messages = AsyncMock(side_effect=KeyError("channel_history"))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    _sequence, notices = bot._failure_notices.pending("100")
    assert (
        "- Your reply to message 7 failed: the harness could not build the prompt. "
        "Cause: KeyError: 'channel_history'. The channel got no error reply."
    ) in notices


def test_a_usable_reply_removes_only_the_notices_that_she_saw(
    foreground_bot, measured_call
):
    bot, message = foreground_bot, Message()
    bot._failure_notices = FailureNotices()
    bot._failure_notices.record("100", "seen failure")
    bot._failure_notices.record("200", "other channel failure")
    built = bot._build_messages

    async def build(*args, **kwargs):
        sequence, _notices = bot._failure_notices.pending("100")
        current_foreground_turn().failure_notice_sequence = sequence
        return await built(*args, **kwargs)

    async def generate(*args, **kwargs):
        bot._failure_notices.record("100", "failure during the request")
        return ProviderResult("Answer", metrics=measured_call)

    bot._build_messages = AsyncMock(side_effect=build)
    bot._generate_response = AsyncMock(side_effect=generate)
    bot._dispatch_tool_calls = AsyncMock(return_value=("Answer", [], []))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    _sequence, notices = bot._failure_notices.pending("100")
    assert "seen failure" not in notices
    assert "- failure during the request" in notices
    assert "- other channel failure" in bot._failure_notices.pending("200")[1]


def test_a_failed_request_keeps_the_notices(foreground_bot):
    bot, message = foreground_bot, Message()
    bot._failure_notices = FailureNotices()
    bot._failure_notices.record("100", "older failure")
    bot._generate_response = AsyncMock(side_effect=ProviderRequestError(AUDIO_400))
    asyncio.run(DameCurieBot._handle_message(bot, message))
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
        {"role": "system", "content": "dynamic " + "d" * 120_000},
        {"role": "system", "content": block},
        {"role": "user", "content": "hello"},
    ]
    budget_bot = SimpleNamespace(_control={"prompt_context_budget": 96_000})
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


def test_a_failed_autonomy_action_shows_its_error_in_the_next_tick():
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
