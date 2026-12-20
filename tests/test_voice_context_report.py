"""Verify the context that the voice request receives from its linked text channel."""

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot as bot_module
from bot import DameCurieBot
from context_tokens import token_prefix
from test_self_identity import _bot


@pytest.fixture
def voice_bot() -> SimpleNamespace:
    """Use the voice prompt builder with the same synthetic identity as text chat."""
    bot = _bot()
    bot.config = bot_module.Config()
    bot._vc_build_system_prompt = DameCurieBot._vc_build_system_prompt.__get__(bot)
    bot._vc_build_prompt_messages = DameCurieBot._vc_build_prompt_messages.__get__(bot)
    bot.memory.get_channel_memory = AsyncMock(return_value=[])
    return bot


def test_voice_prompt_identifies_speakers_and_marks_previews(
    voice_bot: SimpleNamespace,
) -> None:
    """A changed name keeps her ID. A namesake cannot answer for her."""
    bot = voice_bot
    bot._control.update(vc_memory_history_messages=5, vc_cross_context_enabled=True)
    bot._jailbreak_enabled = lambda guild_id: True
    bot.memory.get_channel_memory.return_value = [
        {"author": "gone", "content": "outside the window"},
        {"author": "Curie", "author_id": "2", "content": "123" * 96},
        {"author": "old name", "author_id": "1", "content": "234" * 97},
        {"author": "Curie", "author_is_bot": True, "content": "older reply"},
        {"author": "Curie", "author_is_bot": False, "content": "[voice] hi"},
        {
            "is_tool": True,
            "author": "Curie",
            "author_id": "1",
            "content": "raw command",
            "tool_name": "shell",
            "tool_result": "Tool shell: " + "345" * 97,
        },
    ]
    user = SimpleNamespace(id=2, display_name="Curie")
    facts = [{"content": "selected fact", "scope": "global", "importance": 6}]
    messages = asyncio.run(
        bot._vc_build_prompt_messages(user, None, "300", "and now?", 1.5, facts)
    )
    bot.memory.get_channel_memory.assert_awaited_once_with("300")
    report = messages[0]["content"]
    assert "Automatic speech recognition" in report
    assert "Linked text channel 300: last 5 of 6 local entries" in report
    assert "Posts shown: 4. [Tool] notes shown: 1." in report
    assert "Entries shortened to 96 tokens: 2." in report
    assert "Shared notes shown: 1." in report and "selected fact" in report
    assert "No rolling room recap" in report
    assert "Do not speak the IDs or bracket labels" in report
    assert report.endswith(bot_module.JAILBREAK_PROMPT_VC)
    assert [row["role"] for row in messages[1:]] == [
        "user",
        "assistant",
        "assistant",
        "user",
        "user",
        "user",
    ]
    assert messages[1]["content"] == "Curie(2): " + "123" * 96
    assert messages[2]["content"] == "234" * 96
    assert messages[3]["content"] == "older reply"
    assert messages[4]["content"] == "Curie: [voice] hi"
    assert messages[5]["content"] == "[Tool] [shortened]: " + token_prefix("shell: " + "345" * 97, 96)
    assert messages[-1]["content"] == "Curie(2) said (voice, 1.5s): and now?"


def test_voice_prompt_counts_only_visible_tool_notes(
    voice_bot: SimpleNamespace,
) -> None:
    """A delivery record can duplicate an answer in the same window."""
    bot = voice_bot
    bot.memory.get_channel_memory.return_value = [
        {"author_id": "1", "content": "done", "message_id": "30"},
        {
            "tool_name": "send_message",
            "tool_result": "Tool send_message: __MESSAGE_SENT__\ndone",
            "tool_message_ids": ["30"],
        },
    ]
    user = SimpleNamespace(id=2, display_name="sam")
    messages = asyncio.run(
        bot._vc_build_prompt_messages(user, None, "300", "ok", 1, [])
    )
    assert len(messages) == 3
    assert "Posts shown: 1. [Tool] notes shown: 0." in messages[0]["content"]
    assert "Duplicate deliveries omitted: 1." in messages[0]["content"]


def test_voice_prompt_reports_disabled_history(voice_bot: SimpleNamespace) -> None:
    """A disabled lookup tells us nothing about the amount of saved history."""
    bot = voice_bot
    bot._control["vc_memory_history_messages"] = 0
    bot._failure_notices.record("300", "prior text failure")
    user = SimpleNamespace(id=2, display_name="sam")
    messages = asyncio.run(
        bot._vc_build_prompt_messages(user, None, "300", "ok", 1, [])
    )
    bot.memory.get_channel_memory.assert_not_awaited()
    assert len(messages) == 2
    assert "Linked text history is off. Shared lookup is off." in messages[0]["content"]
    assert "prior text failure" not in messages[0]["content"]
    assert "prior text failure" in bot._failure_notices.pending("300")[1]


@pytest.mark.parametrize(
    ("shared", "asr_error", "cause"),
    [
        (False, None, "OperationalError: locked"),
        (True, None, "ValueError: bad expiry"),
        (False, RuntimeError("bad Riva key"), "RuntimeError: bad Riva key"),
    ],
)
def test_voice_read_failure_stops_the_request(
    voice_bot: SimpleNamespace,
    shared: bool,
    asr_error: RuntimeError | None,
    cause: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Keep the cause for the linked channel when the voice request could not start."""
    bot = voice_bot
    user = SimpleNamespace(id=2, display_name="sam")
    bot._control["vc_cross_context_enabled"] = shared
    bot._vc_context_key = DameCurieBot._vc_context_key.__get__(bot)
    bot._blacklist = set()
    bot._vc_should_ignore_user = DameCurieBot._vc_should_ignore_user.__get__(bot)
    bot._vc_active_tasks = {}
    bot._vc_gen_counter = {}
    bot._vc_generate_ai_response = AsyncMock()
    bot._is_admin = lambda uid: False
    bot.memory.get_relevant_shared_context = AsyncMock(
        side_effect=ValueError("bad expiry")
    )
    bot.memory.get_channel_memory.side_effect = sqlite3.OperationalError("locked")
    transcription = AsyncMock(return_value="hello", side_effect=asr_error)
    monkeypatch.setattr(bot_module, "_transcribe_vc_wav", transcription)
    wav = tmp_path / "voice.wav"
    wav.touch()
    asyncio.run(
        DameCurieBot._handle_vc_utterance(
            bot, None, SimpleNamespace(id=300), user, wav, 1
        )
    )
    bot._vc_generate_ai_response.assert_not_awaited()
    notice = bot._failure_notices.pending("300")[1]
    assert cause in notice and cause in caplog.text
    assert "No voice request was sent." in notice
    assert bot._failure_notices.pending("301")[1] is None


def test_incoming_call_uses_token_previews_for_recent_dm_text(voice_bot: SimpleNamespace) -> None:
    """The call decision sees the recent conversation, including a mark for a shortened turn."""
    compact, dense = "a" * 260, "春の空🪿" * 110
    voice_bot.memory.get_channel_memory.return_value = [
        {"author": "Ash", "content": compact}, {"author": "May", "content": dense}
    ]
    voice_bot._acquire_ai_slot = AsyncMock()
    voice_bot._release_ai_slot = AsyncMock()
    voice_bot._generate_response = AsyncMock(return_value="ANSWER")
    call = DameCurieBot._llm_should_answer_call
    channel = SimpleNamespace(id=12)
    assert asyncio.run(call(voice_bot, channel, "Ash", "11"))
    text = voice_bot._generate_response.await_args.args[0][-1]["content"]
    assert compact in text and token_prefix(dense, 64, "…") in text
    assert dense not in text
    voice_bot.memory.get_channel_memory.side_effect = sqlite3.OperationalError("locked")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        asyncio.run(call(voice_bot, channel, "Ash", "11"))
    voice_bot._generate_response.assert_awaited_once()
