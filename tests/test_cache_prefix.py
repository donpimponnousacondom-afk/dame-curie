"""Check the Discord prompt and native tool prefixes at the HTTP boundary."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import DameCurieBot
from bot_tools import MoreToolsTool
from providers import OpenAICompatibleProvider
from test_foreground_observability import Message, configure_dispatch, tool_call
from test_foreground_observability import foreground_bot as foreground_bot
from test_prompt_cache import FakeMemory
from test_providers import FakeResponse, FakeSequenceSession
from tool_schemas import CORE_TOOL_NAMES

ROUTE = {"only": ["example"], "allow_fallbacks": False}


@pytest.fixture
def cache_bot(foreground_bot: SimpleNamespace) -> SimpleNamespace:
    """Use the foreground handler with the real prompt, catalog and provider."""
    bot = foreground_bot
    bot._control.update(
        memory_history_messages=40,
        long_term_memory_enabled=False,
        cross_context_enabled=False,
        music_context_enabled=False,
        emoji_context_enabled=False,
        disabled_tools=["chess_move"],
    )
    bot.user.display_name = bot.bot_name
    bot._drugged_until = {}
    bot._recent_users = {}
    bot.memory = FakeMemory()
    for name in (
        "_build_messages",
        "_reply_parent",
        "_reply_parent_context_lines",
        "_build_openai_tools",
        "_native_tools_enabled",
        "_select_tool_protocol",
    ):
        setattr(bot, name, getattr(DameCurieBot, name).__get__(bot))
    # Register the two groups in reverse discovery order before the core tools.
    bot.tools = {
        name: SimpleNamespace(get_description=str)
        for name in ("chess_start", "chess_move", "typing", *sorted(CORE_TOOL_NAMES))
    }
    bot.tools["more_tools"] = MoreToolsTool(bot)
    configure_dispatch(bot, expand_catalog=True)
    bot.ai_provider = OpenAICompatibleProvider(
        "https://provider.invalid/v1", "model", extra_body={"provider": ROUTE}
    )
    bot.ai_provider.available = True
    bot._generate_response = bot.ai_provider.generate_response
    return bot


def test_full_window_keeps_the_http_prefix(cache_bot: SimpleNamespace) -> None:
    """A new post replaces the closing tag after all 40 previous rows."""
    session = FakeSequenceSession([FakeResponse(), FakeResponse()])
    cache_bot.ai_provider._session = session
    for live_id in (51, 52):
        message = Message()
        message.mentions = []
        message.id = live_id
        message.content = f"post {live_id}"
        cache_bot.memory.messages = [
            {"message_id": str(i), "author": "sam", "content": f"post {i}"}
            for i in range(live_id - 50, live_id + 1)
        ]
        asyncio.run(DameCurieBot._handle_message(cache_bot, message))

    before, after = session.payloads
    assert json.dumps(before["tools"]) == json.dumps(after["tools"])
    prefix, end, _ = json.dumps(before).encode().partition(b"</previous_conversation>")
    assert end and prefix.endswith(b"sam: post 50\\n")
    assert prefix.count(b"sam: post ") == 40
    assert json.dumps(after).encode().startswith(prefix + b"sam: post 51\\n" + end)
    assert "post 52" in after["messages"][-1]["content"]


def test_discovery_appends_native_schemas(cache_bot: SimpleNamespace) -> None:
    """Two discoveries preserve each earlier schema in its original position."""
    responses = []
    for group in ("messaging", "games"):
        call = tool_call("more_tools", group=group, explanation="Inspect this group.")
        call["id"] = f"expand-{group}"
        assistant = {"role": "assistant", "content": "", "tool_calls": [call]}
        response = FakeResponse()
        response.json = AsyncMock(return_value={"choices": [{"message": assistant}]})
        responses.append(response)
    session = FakeSequenceSession([*responses, FakeResponse()])
    cache_bot.ai_provider._session = session
    message = Message()
    message.mentions = []
    asyncio.run(DameCurieBot._handle_message(cache_bot, message))

    initial, messaging, games = session.payloads
    for payload in session.payloads:
        assert payload["provider"] == ROUTE
        assert payload["model"] == "model"
        assert set(payload) == {"provider", "model", "tools", "messages"}
    initial_names = {t["function"]["name"] for t in initial["tools"]}
    assert initial_names == CORE_TOOL_NAMES - {"shell", "manage_note"}
    for previous, expanded, added in (
        (initial, messaging, "typing"),
        (messaging, games, "chess_start"),
    ):
        assert json.dumps(expanded["tools"][:-1]) == json.dumps(previous["tools"])
        assert expanded["tools"][-1]["function"]["name"] == added


@pytest.mark.parametrize("enabled", [False, True])
def test_wait_timer_is_visible_only_when_armed(
    cache_bot: SimpleNamespace, enabled: bool
) -> None:
    """Tell the model which progress it can rely on, without claiming a delivery."""
    session = FakeSequenceSession([FakeResponse()])
    cache_bot.ai_provider._session = session
    message = Message()
    message.mentions = []
    cache_bot._directly_addressed = lambda msg: True
    cache_bot._progress_servers_off = set() if enabled else {str(message.guild.id)}
    asyncio.run(DameCurieBot._handle_message(cache_bot, message))
    prompt = "\n".join(msg["content"] for msg in session.payloads[0]["messages"])
    assert ("This turn has a wait timer." in prompt) is enabled
    assert "Each post_update keeps this turn open." in prompt
    if enabled:
        assert "after 60s" in prompt and "120s intervals" in prompt


@pytest.mark.parametrize("native", [True, False])
def test_tool_rounds_keep_the_entire_previous_http_prefix(
    cache_bot: SimpleNamespace, native: bool
) -> None:
    """An ordinary tool must not change earlier budget text, live input or previous tool results."""
    cache_bot._observed_turns = []
    configure_dispatch(cache_bot, native_continuations=native)
    responses = []
    for index in range(2):
        call = tool_call(
            "search_notes", query=f"boat {index}", explanation="Check the notes."
        )
        call["id"] = f"query-{index}"
        assistant = {"role": "assistant", "content": "", "tool_calls": [call]}
        response = FakeResponse()
        response.json = AsyncMock(return_value={"choices": [{"message": assistant}]})
        responses.append(response)
    session = FakeSequenceSession([*responses, FakeResponse()])
    cache_bot.ai_provider._session = session
    message = Message()
    message.mentions = []
    asyncio.run(DameCurieBot._handle_message(cache_bot, message))
    initial, first, second = session.payloads
    for earlier, later in ((initial, first), (first, second)):
        assert earlier["tools"] == later["tools"]
        assert later["messages"][-1]["role"] == ("tool" if native else "user")
        assert json.dumps(later["messages"][:-2]) == json.dumps(earlier["messages"])
        assert "Harness budget" in json.dumps(earlier["messages"])


def test_a_recap_change_keeps_the_http_transcript_prefix() -> None:
    """A background correction leaves everything through the last visible post unchanged."""
    from test_prompt_tiers import _bot, _Memory, _message

    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": str(i), "author": "Sam", "content": f"Report {i} 🦆 清单"}
        for i in range(120)
    ])
    bot = _bot(memory, {"memory_history_messages": 120, "long_term_memory_enabled": True})
    message = _message()
    message.guild = SimpleNamespace(id=22)
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model", extra_body={"provider": ROUTE})
    session = FakeSequenceSession([FakeResponse(), FakeResponse()])
    provider._session = session
    provider.available = True
    for status, pending in (("Monday delivery pending.", True), ("Delivered and checked.", False)):
        memory.get_channel_recap.return_value = [SimpleNamespace(
            text=status, time="2026-10-12T09:30:00+00:00", sources=(("201", "21"),), open=pending,
        )]
        messages = asyncio.run(DameCurieBot._build_messages(bot, message, "Have we shipped?"))
        asyncio.run(provider.generate_response(messages))
    before, after = session.payloads
    for payload in session.payloads:
        assert set(payload) == {"model", "provider", "messages"} and payload["provider"] == ROUTE
        (history,) = [row for row in payload["messages"] if "<channel_recap>" in row["content"] and row["role"] == "user"]
        text = history["content"]
        assert text.count("Report ") == 120
        assert text.index("</previous_conversation>") < text.index("<channel_recap>")
        expected = "[open] Monday delivery pending." if payload is before else "Delivered and checked."
        assert expected in text
    prefix, end, _ = json.dumps(before).encode().partition(b"</previous_conversation>")
    assert end and json.dumps(after).encode().startswith(prefix + end)
