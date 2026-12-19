"""Prompt-cache and prompt-size guarantees.

Providers with automatic prefix caching (DeepSeek, Qwen/Moonshot via Ollama
cloud, xAI, OpenAI-compatible gateways) only reuse a BYTE-IDENTICAL prefix, so
two things have to hold on every turn: the static system block and the replayed
transcript must not change, and the volatile per-turn block must sit behind
them. These tests pin both, plus the size bounds on the tool-loop tail.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from error_reporting import FailureNotices
from test_prompt_tiers import PromptRows

from bot import DameCurieBot, ToolCircuitBreaker, _format_context_timestamp
from bot_tools import MoreToolsTool
from providers import AudioInputStatus, OpenAICompatibleProvider
from test_providers import FakeResponse, FakeSequenceSession
from context_tokens import prompt_tokens, schema_tokens, token_count, trim_middle
from tool_schemas import CORE_TOOL_NAMES, TOOL_TAIL_MAX_TOKENS, message_tokens, trim_tool_tail


class FakeMemory(PromptRows):
    def __init__(self, messages=None):
        self.messages = list(messages or [])

    async def get_channel_memory(self, channel_id):
        return list(self.messages)

    def get_server_prompt(self, server_id):
        return None


def _bot(memory):
    bot = SimpleNamespace(
        _failure_notices=FailureNotices(),
        _tool_breaker=ToolCircuitBreaker(failure_threshold=999, recovery_seconds=0),
        _control={
            "base_personality": "test",
            "cross_context_enabled": False,
            "emoji_context_enabled": False,
            "long_term_memory_enabled": False,
            "memory_context_tokens": 30000,
            "memory_history_messages": 20,
            "music_context_enabled": False,
            "tools_enabled": False,
        },
        _drugged_until={},
        ai_provider=SimpleNamespace(model="synthetic-model"),
        _guild_emojis={},
        _recent_users={},
        _conversation_watch={},
        _tool_system_prompt=lambda *args, **kwargs: "",
        bot_name="Curie",
        memory=memory,
        user=SimpleNamespace(display_name="Curie", id=1),
    )
    bot._reply_parent = DameCurieBot._reply_parent.__get__(bot)
    bot._replying_to_own_message = DameCurieBot._replying_to_own_message.__get__(bot)
    bot._render_reply_parent = DameCurieBot._render_reply_parent.__get__(bot)
    bot._author_is_self = DameCurieBot._author_is_self.__get__(bot)
    bot._iter_resolved_reply_chain = DameCurieBot._iter_resolved_reply_chain.__get__(bot)
    bot._reply_parent_context_lines = DameCurieBot._reply_parent_context_lines.__get__(
        bot
    )
    bot._directly_addressed = DameCurieBot._directly_addressed.__get__(bot)
    bot._conversation_watch_active = DameCurieBot._conversation_watch_active.__get__(bot)
    bot._is_short_live_turn = DameCurieBot._is_short_live_turn.__get__(bot)
    return bot


def _message():
    return SimpleNamespace(
        author=SimpleNamespace(bot=False, display_name="alice", id=456),
        channel=SimpleNamespace(id=123),
        guild=None,
        id=789,
        mentions=[],
        reference=None,
    )


def test_memory_keeps_a_single_timestamp_and_preserves_a_quoted_time() -> None:
    """Only the copy added by the Discord renderer duplicates the history stamp."""
    now = datetime.now().astimezone()
    stamp = now.strftime("[%Y-%m-%d %H:%M:%S %Z]")
    text = f"{stamp} I quoted {stamp} once"
    memory = FakeMemory([{"author": "sam", "content": text, "timestamp": now.isoformat()}])
    messages = asyncio.run(DameCurieBot._build_messages(_bot(memory), _message(), "when?"))
    history = next(m["content"] for m in messages if m["content"].startswith("<previous_conversation>"))
    assert f"sam: I quoted {stamp} once" in history and history.count(stamp) == 1
    assert memory.messages[0]["content"] == text


def test_history_timestamps_are_stable_across_calls():
    """A replayed transcript line must render the same bytes an hour later."""
    stamp = "2026-08-20T12:00:00+00:00"
    early = _format_context_timestamp(
        stamp, now=datetime(2026, 8, 20, 12, 5, tzinfo=timezone.utc), relative=False
    )
    later = _format_context_timestamp(
        stamp, now=datetime(2026, 8, 20, 18, 5, tzinfo=timezone.utc), relative=False
    )
    assert early == later
    assert "ago" not in early
    # The relative form is still available for one-shot (uncached) rendering.
    assert "ago" in _format_context_timestamp(
        stamp, now=datetime(2026, 8, 20, 18, 5, tzinfo=timezone.utc)
    )


def test_static_prefix_and_transcript_are_identical_across_turns():
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    memory = FakeMemory(
        [
            {
                "author": "alice", "author_id": "456", "content": "hi",
                "timestamp": old,
                "reply_to_author": "Curie", "reply_to_author_id": "1",
                "reply_to_self": True, "reply_to_content": "earlier",
                "mentions": [{"name": "Bob", "id": "2"}],
            },
            {
                "author": "Curie", "author_id": "1", "content": "hey",
                "timestamp": old,
                "reply_to_author": "SirRooT", "reply_to_author_id": "456",
                "reply_to_content": "hi",
                "mentions": [{"name": "SirRooT", "id": "456"}],
                "autonomy": True, "autonomy_reason": "checking in",
            },
        ]
    )
    bot = _bot(memory)

    async def run():
        return (
            await DameCurieBot._build_messages(bot, _message(), "latest"),
            await DameCurieBot._build_messages(bot, _message(), "latest"),
        )

    first, second = asyncio.run(run())
    # Static system block and the whole transcript are byte-identical, so the
    # provider can serve them from its prefix cache.
    assert first[0] == second[0]
    transcript = [m for m in first if "<previous_conversation>" in str(m["content"])]
    assert transcript and transcript == [
        m for m in second if "<previous_conversation>" in str(m["content"])
    ]
    # 1 November 2026: the model copied "[reply_to=@SirRooT]" from its own
    # history lines into a reply. Notes now go in braces and never use the
    # send_message argument name. Own lines keep only the reply note.
    history = next(
        m["content"]
        for m in first
        if str(m["content"]).startswith("<previous_conversation>")
    )
    lines = history.splitlines()
    stamp = _format_context_timestamp(old, relative=False)
    assert lines[1] == (
        f'[{stamp}] alice(456) {{replying to="you/Dame Curie(1)", quote="earlier", '
        'mentions="@Bob(2)"}: hi'
    )
    assert lines[2] == (
        f'[Dame Curie] [{stamp}] hey {{replying to="SirRooT(456)", quote="hi"}}'
    )
    assert "reply_to" not in history


def test_chat_guidance_keeps_the_operator_personality_and_reply_limit() -> None:
    """Make brevity the chat default without changing the configured voice or length."""
    bot = _bot(FakeMemory())
    bot._control.update(base_personality="local voice", max_response_chars=3579)
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "how's the day?"))
    system = messages[0]["content"]
    assert "Core personality: local voice" in system
    assert "Reply limit: 3579 chars" in system
    assert "A line or two" in system and "latest correction" in system
    assert "when someone asks for detail" in system


def test_chat_lookup_guidance_separates_a_match_from_proof_of_absence() -> None:
    """Keep the useful detail in chat and leave the method for questions about the search."""
    from tool_prompts import tool_system_prompt

    bot = _bot(FakeMemory())
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "who ran that game?"))
    system = messages[0]["content"]
    assert "A missed search" in system and "message IDs" in system
    assert "own the mistake" in system
    for native in (True, False):
        names = ["send_message", "search_messages"]
        prompt = tool_system_prompt(names, dict.fromkeys(names, "test"), native=native)
        assert "For quick lookups, call the tool without a progress message" in prompt
        assert "author_id" in prompt and "public web" in prompt
        assert "Use one short line about what you are about to do" not in prompt


def test_volatile_block_sits_after_the_transcript():
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    memory = FakeMemory(
        [{"author": "alice", "author_id": "456", "content": "hi", "timestamp": old}]
    )

    async def run():
        return await DameCurieBot._build_messages(_bot(memory), _message(), "latest")

    messages = asyncio.run(run())
    # The per-turn user/time line is what changes every call; it must not be in
    # the leading system message (that would poison every token after it).
    assert "Memory scope:" not in messages[0]["content"]
    volatile = next(
        i for i, m in enumerate(messages) if "Memory scope:" in str(m["content"])
    )
    transcript = next(
        i
        for i, m in enumerate(messages)
        if "<previous_conversation>" in str(m["content"])
    )
    assert volatile > transcript
    assert "recent chat and recap" in messages[volatile]["content"]
    assert messages[-1]["role"] == "user"


def test_finished_tool_notes_do_not_replay_commands_or_multiline_payloads() -> None:
    """Notes preserve outcomes, leave stored output intact and remove duplicate deliveries."""
    output = "shell result\n" + "field=value\n" * 450 + "[exit code: 9]"
    arguments = "very large command body " * 120
    rows = [
        {"author": "alice", "author_id": "456", "content": "check this"},
        {"is_tool": True, "tool_name": "shell", "tool_params": {"command": arguments},
         "tool_result": f"Tool shell: {output}", "content": f"Called shell with {arguments} -> {output}"},
        {"is_tool": True, "tool_name": "more_tools", "tool_result": "Tool more_tools: Error: catalog unavailable",
         "content": "Called more_tools with {} -> Error: catalog unavailable"},
        {"is_tool": True, "tool_name": "send_message", "tool_result": "Tool send_message: __MESSAGE_SENT__\nChecking now",
         "tool_message_ids": ["98"], "content": "Called send_message with ... -> Checking now"},
        {"author": "Curie", "author_id": "1", "message_id": "98", "content": "Checking now"},
    ]
    bot = _bot(FakeMemory(rows))
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "what happened?"))
    history = next(m["content"] for m in messages if m["content"].startswith("<previous_conversation>"))
    assert "very large command" not in history
    assert "shell" in history and "[exit code: 9]" in history
    assert "Error: catalog unavailable" in history
    assert history.count("Checking now") == 1
    assert "[Tool] send_message" not in history
    assert all(token_count(line) <= 134 for line in history.splitlines() if "[Tool]" in line)
    assert "\nfield=value" not in history and token_count(history) < 220
    assert rows[1]["tool_result"] == f"Tool shell: {output}"


def test_repeated_send_and_other_destinations_stay_in_history() -> None:
    """Same text alone cannot establish that the Discord delivery is already visible."""
    send = {
        "is_tool": True, "tool_name": "send_message",
        "tool_result": "Tool send_message: __MESSAGE_SENT__\nDone",
    }
    rows = [
        {"author": "Curie", "author_id": "1", "message_id": "20", "content": "Done"},
        {**send, "tool_message_ids": ["21"]},
        {**send, "tool_message_ids": ["20", "22"]},
        {**send, "tool_params": {"channel_id": "505"}},
        {**send, "tool_params": {"user_id": "172"}},
        send,
    ]
    messages = asyncio.run(DameCurieBot._build_messages(_bot(FakeMemory(rows)), _message(), "what arrived?"))
    history = next(m["content"] for m in messages if m["content"].startswith("<previous_conversation>"))
    assert history.count("[Tool] send_message") == 5
    assert "channel_id=505" in history and "user_id=172" in history


def test_missing_gateway_copy_keeps_the_sent_text_without_claiming_full_delivery() -> None:
    """A partial send can have the same acknowledgement as a complete one."""
    bot = _bot(FakeMemory([{
        "is_tool": True, "tool_name": "send_message",
        "tool_result": "Tool send_message: __MESSAGE_SENT__\nFirst chunk",
        "content": "Called send_message with {} -> text",
    }]))
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "what arrived?"))
    history = next(m["content"] for m in messages if m["content"].startswith("<previous_conversation>"))
    assert "First chunk" in history and "delivered" not in history


def test_old_chat_compacts_while_preserving_recent_details() -> None:
    """A long history retains the recent exchange and marked excerpts of older messages."""
    rows = [
        {"author": "alice", "content": f"entry {i:02} " + "123" * 190 + f" middle {i:02} " + "123" * 190 + " end"}
        for i in range(40)
    ]
    bot = _bot(FakeMemory(rows))
    bot._control.update(memory_history_messages=40, memory_context_tokens=48000)
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "latest"))
    history = next(m["content"] for m in messages if m["content"].startswith("<previous_conversation>"))
    assert history.count("alice: entry") == 40
    assert "middle 00" not in history and "prompt budget trimmed" in history
    assert "middle 39" in history and "middle 32" in history
    assert history.count(" end") == 40


def test_tool_calls_do_not_consume_chat_slots_or_bypass_their_limit() -> None:
    """Keep 40 chat entries even when 18 tool calls and the live message share the window."""
    rows = []
    for i in range(40):
        rows.append({"author": "alice", "content": f"chat-{i:02}"})
        if i >= 22:
            rows.append({"is_tool": True, "content": f"Called shell {i}\n" + "large\n" * 550})
    rows.append({"message_id": "789", "content": "duplicate live input"})
    bot = _bot(FakeMemory(rows))
    bot._control.update(memory_history_messages=40, tool_history_messages=8)
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "live"))
    history = next(m["content"] for m in messages if m["content"].startswith("<previous_conversation>"))
    assert history.count("alice: chat-") == 40
    assert "duplicate live input" not in history
    assert history.count("[Tool]") == 8
    assert "Called shell 31" not in history
    assert history.index("chat-32") < history.index("Called shell 32") < history.index("chat-33")
    assert history.count("prompt budget trimmed") == 8
    assert "large\n" * 550 not in history
    assert len(history.splitlines()) == 50
    bot._control["tool_history_messages"] = 0
    without_tools = asyncio.run(DameCurieBot._build_messages(bot, _message(), "live"))
    assert all("[Tool] Called" not in m["content"] for m in without_tools)


def test_last_chat_has_a_labelled_preview_under_a_small_history_cap() -> None:
    """Keep the speaker and both ends of a long final chat entry."""
    bot = _bot(FakeMemory([{"author": "alice", "content": "start " + "123" * 1010 + " end"}]))
    bot._control["memory_context_tokens"] = 1000
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "live"))
    history = next(m["content"] for m in messages if m["content"].startswith("<previous_conversation>"))
    assert token_count(history) <= 1000
    assert "alice: start" in history and "prompt budget trimmed" in history
    assert history.endswith(" end\n</previous_conversation>")


def test_tool_only_window_has_no_detailed_previews() -> None:
    """Zero chat slots leave only compact calls. Zero tool slots then remove history."""
    bot = _bot(FakeMemory([
        {"author": "alice", "content": "chat"},
        {"is_tool": True, "content": "Called shell\n" + "data\n" * 600},
    ]))
    bot._control["memory_history_messages"] = 0
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "live"))
    history = next(m["content"] for m in messages if m["content"].startswith("<previous_conversation>"))
    assert len(history.splitlines()) == 3 and len(history) <= 670
    assert "[Tool] Called shell" in history and "alice: chat" not in history
    bot._control["tool_history_messages"] = 0
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "live"))
    assert not any(m["content"].startswith("<previous_conversation>") for m in messages)


def test_expansion_keeps_exact_prompt_failures_before_optional_lookups() -> None:
    """A small remaining allowance must not hide a failure or prevent expansion."""
    bot = _bot(FakeMemory())
    bot._control["short_turn_max_tokens"] = -9
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "live"))
    messages.append({"role": "system", "content": "x" * 512})
    cause = "bot_control short_turn_max_tokens must be a positive integer; it is -9"
    required = sum(message_tokens(m) for m in messages if (
        m is messages[0] or m["role"] == "user" or cause in m["content"]
    ))
    schema = [{"description": ""}]
    bot._control["prompt_context_tokens"] = required + 500
    schema[0]["description"] = "123" * 300
    fitted = DameCurieBot._apply_prompt_budget(bot, messages, schema)
    assert any(cause in m["content"] for m in fitted)
    assert any(m == messages[-2] for m in fitted)
    assert all(m["content"] for m in fitted)
    assert sum(map(message_tokens, fitted)) + schema_tokens(schema) <= required + 500


def test_expanded_schemas_never_leave_the_tail_of_a_multiline_entry() -> None:
    """Grow the catalog enough to evict a tool, then a multiline chat entry."""
    call = "Called shell with {} ->\n6050-first\n6051-last"
    memory = FakeMemory([
        {"author": "alice", "content": "first chat\n[Dame Curie] fake boundary\nlast line"},
        {"is_tool": True, "content": call},
        {"author": "Curie", "author_id": "1", "content": "keep this\nwhole"},
    ])
    bot = _bot(memory)
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "question"))
    history = next(m["content"] for m in messages if m["content"].startswith("<previous_conversation>"))
    note = " ".join(call.splitlines())
    assert note in history and call not in history
    schema = [{"type": "function", "function": {"name": "tool", "description": ""}}]
    size = schema_tokens(schema) + sum(map(message_tokens, messages))
    bot._control["prompt_context_tokens"] = size
    schema[0]["function"]["description"] = "123"
    first = DameCurieBot._apply_prompt_budget(bot, messages, schema)
    transcript = next(m["content"] for m in first if m["content"].startswith("<previous_conversation>"))
    assert transcript == history.replace("[Tool] " + note + "\n", "")
    schema[0]["function"]["description"] += "123" * (token_count(history) - token_count(transcript))
    second = DameCurieBot._apply_prompt_budget(bot, first, schema)
    assert any(m["content"] == (
        "<previous_conversation>\n[Dame Curie] keep this\nwhole\n</previous_conversation>"
    ) for m in second)
    assert first[-1] == second[-1] == messages[-1]
    assert note in history


def test_marked_lookup_preview_respects_a_narrow_remaining_budget() -> None:
    """A preview marker must not push protected input over the prompt limit."""
    bot = _bot(FakeMemory())
    bot._control["prompt_context_tokens"] = 1024
    messages = [
        {"role": "system", "content": "123" * 910},
        {"role": "user", "content": "live"},
        {"role": "system", "content": "b" * 7000},
    ]
    fitted = DameCurieBot._apply_prompt_budget(bot, messages)
    assert fitted[:2] == messages[:2]
    assert sum(map(message_tokens, fitted)) <= 1024
    assert "prompt budget trimmed" in fitted[-1]["content"]


def test_system_lookups_do_not_spend_the_current_tool_allowance() -> None:
    """A lookup appended after the live message still counts against the base cap."""
    bot = _bot(FakeMemory())
    bot._control["prompt_context_tokens"] = 1024
    messages = [
        {"role": "system", "content": "base"},
        {"role": "user", "content": "live"},
        {"role": "system", "content": "lookup " + "x" * 74000},
        {"role": "assistant", "content": "call"},
        {"role": "user", "content": "=== TOOL RESULTS ===\n" + "r" * 8000},
    ]
    result = DameCurieBot._apply_prompt_budget(bot, messages)
    assert sum(map(message_tokens, result[:3])) <= 1024
    assert result[:2] == messages[:2]
    assert result[3:] == messages[3:]


def test_large_chat_trims_at_stable_block_boundaries() -> None:
    """One extra message must not slide a full transcript forward by one row."""
    memory = FakeMemory([
        {"author": "bob", "content": f"{i:02}\n" + "123" * 200} for i in range(40)
    ])
    bot = _bot(memory)
    bot._control.update(memory_history_messages=40, memory_context_tokens=4600)
    starts = []
    for i in range(2):
        messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "live"))
        history = next(m["content"] for m in messages if m["content"].startswith("<previous_conversation>"))
        assert token_count(history) <= 4600
        starts.append(history.splitlines()[1])
        assert f"bob: {39 + i}\n" in history
        memory.messages.append({"author": "bob", "content": "40\n" + "123" * 200})
    assert starts == ["bob: 20", "bob: 20"]


def test_stored_exchange_and_recent_chat_share_the_outgoing_budget() -> None:
    """Keep the original reply and its local time available when the transcript takes most of the prompt."""
    from unittest.mock import AsyncMock

    when = "2026-10-12T09:30:00+00:00"
    memory = FakeMemory([
        {"message_id": "71", "author": "sam", "author_id": "222", "content": "Did you fix the latch?"},
        {"message_id": "72", "author": "Hazel", "author_id": "321", "content": "Yes, with a twig.",
         "reply_to_message_id": "71", "reply_to_author_id": "222", "timestamp": when},
        *[{"message_id": str(i+80), "author": "sam", "author_id": "222", "content": f"later {i} " + "y" * 1700}
          for i in range(154)],
    ])
    memory.rag_search = AsyncMock(return_value=[])
    bot = _bot(memory)
    bot._control.update(memory_history_messages=40, memory_context_tokens=48000, long_term_memory_enabled=True,
                        entity_memory_enabled=False, tools_enabled=True, native_tool_calls=True)
    bot._compatible_tool_names = DameCurieBot._compatible_tool_names.__get__(bot)
    bot._native_tools_enabled = DameCurieBot._native_tools_enabled.__get__(bot)
    bot.tools = {name: SimpleNamespace(get_description=str) for name in sorted(CORE_TOOL_NAMES)}
    bot.tools["more_tools"] = MoreToolsTool(bot)
    msg = _message()
    schemas = DameCurieBot._build_openai_tools(bot, message=msg)
    messages = asyncio.run(DameCurieBot._build_messages(bot, msg, "What did Hazel tell us?"))
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model", extra_body=settings)
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    asyncio.run(provider.generate_response(messages, tools=schemas))
    payload = json.loads(json.dumps(provider._session.payloads[0]))
    assert payload == {"model": "model", "tools": schemas, "messages": messages, **settings}
    text = "\n".join(m["content"] for m in payload["messages"])
    assert "later 153" in text and "later 0 " not in text
    assert "Earlier messages in this channel" in text
    assert _format_context_timestamp(when, relative=False) in text
    assert text.count("Yes, with a twig.") == 1 and text.index("Did you fix") < text.index("Yes, with")
    assert sum(map(message_tokens, payload["messages"])) + schema_tokens(schemas) <= prompt_tokens(bot._control)


def test_history_tool_exposes_author_and_cursor_at_the_http_boundary() -> None:
    """The provider can ask for earlier messages by one author without knowing their words."""
    from bot_tools import SearchMessagesTool

    bot = _bot(FakeMemory())
    bot._control.update(tools_enabled=True, native_tool_calls=True)
    bot._compatible_tool_names = DameCurieBot._compatible_tool_names.__get__(bot)
    bot._native_tools_enabled = DameCurieBot._native_tools_enabled.__get__(bot)
    bot.tools = {"search_messages": SearchMessagesTool(bot)}
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model", extra_body=settings)
    provider.available = True
    session = FakeSequenceSession([FakeResponse()])
    provider._session = session
    message = _message()
    schemas = DameCurieBot._build_openai_tools(bot, message=message)
    messages = asyncio.run(DameCurieBot._build_messages(bot, message, "Who kept the ferry ticket?"))
    asyncio.run(provider.generate_response(messages, tools=schemas))
    payload = json.loads(json.dumps(session.payloads[0]))
    assert payload == {"model": "model", "tools": schemas, "messages": messages, **settings}
    parameters = payload["tools"][0]["function"]["parameters"]
    assert parameters["properties"]["channel_id"]["type"] == "string"
    assert parameters["properties"]["author_id"]["type"] == "string"
    assert parameters["properties"]["before_id"]["type"] == "string"
    assert "query" not in parameters["required"]


def test_first_request_accounts_for_schemas_at_the_http_boundary() -> None:
    """The first fit includes native schemas. Local row metadata never reaches HTTP."""
    bot = _bot(FakeMemory([
        {"author": "bob", "content": f"row {i:02}\n" + "123" * 900} for i in range(40)
    ]))
    bot._control.update(
        memory_history_messages=40, memory_context_tokens=49152, prompt_context_tokens=16384,
        tools_enabled=True, native_tool_calls=True,
    )
    bot._compatible_tool_names = DameCurieBot._compatible_tool_names.__get__(bot)
    bot._native_tools_enabled = DameCurieBot._native_tools_enabled.__get__(bot)
    bot.tools = {name: SimpleNamespace(get_description=str) for name in sorted(CORE_TOOL_NAMES)}
    bot.tools["more_tools"] = MoreToolsTool(bot)
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model", extra_body=settings)
    provider.available = True
    session = FakeSequenceSession([FakeResponse()])
    provider._session = session
    message = _message()
    schemas = DameCurieBot._build_openai_tools(bot, message=message)
    messages = asyncio.run(DameCurieBot._build_messages(bot, message, "live"))
    size = sum(map(message_tokens, messages)) + schema_tokens(schemas)
    assert size <= 16384
    assert "bob: row 00" not in str(messages)
    assert DameCurieBot._apply_prompt_budget(bot, messages, schemas) == messages
    asyncio.run(provider.generate_response(messages, tools=schemas))
    payload = json.loads(json.dumps(session.payloads[0]))
    assert payload == {"model": "model", "tools": schemas, "messages": messages, **settings}
    assert all(set(m) == {"role", "content"} for m in payload["messages"])
    history = next(m["content"] for m in payload["messages"] if m["content"].startswith("<previous_conversation>"))
    assert history.splitlines()[1].startswith("bob: row ")
    assert "bob: row 39\n" in history


def test_trim_conversation_tail_keeps_tool_calls_paired():
    def round_msgs(i, size=1):
        return [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "function": {"name": "shell", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": f"call_{i}", "content": "x" * size},
        ]

    from tool_schemas import TOOL_TAIL_MAX_MESSAGES

    tail = [m for i in range(30) for m in round_msgs(i)]
    trimmed = trim_tool_tail(tail)
    assert len(trimmed) == TOOL_TAIL_MAX_MESSAGES
    # Every tool message still has its assistant message ahead of it.
    open_ids = set()
    for msg in trimmed:
        if msg["role"] == "assistant":
            open_ids.update(c["id"] for c in msg["tool_calls"])
        else:
            assert msg["tool_call_id"] in open_ids
    assert trimmed[-1]["tool_call_id"] == "call_29"
    # The model is told that earlier rounds were dropped, and the count
    # accumulates when more rounds drop later.
    assert trimmed[1]["content"] == (
        "[Earlier in this turn 9 tool round(s) were dropped from context: shell. "
        "Their results are no longer visible.]\nx"
    )
    import copy

    snapshot = copy.deepcopy(trimmed)
    assert trim_tool_tail(trimmed) == snapshot
    later = trim_tool_tail(trimmed + round_msgs(30))
    assert later[1]["content"].startswith("[Earlier in this turn 10 tool round(s) were dropped")
    assert later[1]["content"].endswith("visible.]\nx")
    # Model-chosen names are sanitized and capped, so the marker stays parseable.
    odd = [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"odd_{i}", "function": {"name": f"bad]name\n{i}", "arguments": "{}"}}
        ]}
        for i in range(12)
    ]
    odd_tail = [m for i in range(12) for m in (odd[i], {"role": "tool", "tool_call_id": f"odd_{i}", "content": "y"})]
    odd_trimmed = trim_tool_tail(odd_tail + [m for i in range(40, 61) for m in round_msgs(i)])
    assert odd_trimmed[1]["content"].startswith(
        "[Earlier in this turn 12 tool round(s) were dropped from context: bad_name_0, "
    )
    assert ", and others. Their results are no longer visible.]\nx" in odd_trimmed[1]["content"]
    odd_snapshot = copy.deepcopy(odd_trimmed)
    assert trim_tool_tail(odd_trimmed) == odd_snapshot
    odd_later = trim_tool_tail(odd_trimmed + round_msgs(61))
    assert odd_later[1]["content"].startswith("[Earlier in this turn 13 tool round(s) were dropped")
    assert odd_later[1]["content"].count("and others") == 1

    # Text tool protocol: the marker goes after the results header, so the
    # message still opens a tool group.
    from tool_schemas import tool_tail_groups

    def text_round(i):
        return [
            {"role": "assistant", "content": f"call {i}"},
            {"role": "user", "content": f"=== TOOL RESULTS ===\nresult {i}"},
        ]

    text_trimmed = trim_tool_tail([m for i in range(30) for m in text_round(i)])
    assert len(tool_tail_groups(text_trimmed)) == TOOL_TAIL_MAX_MESSAGES // 2
    assert text_trimmed[1]["content"] == (
        "=== TOOL RESULTS ===\n[Earlier in this turn 9 tool round(s) were dropped from "
        "context: text tool round. Their results are no longer visible.]\nresult 9"
    )
    text_snapshot = copy.deepcopy(text_trimmed)
    assert trim_tool_tail(text_trimmed) == text_snapshot
    text_later = trim_tool_tail(text_trimmed + text_round(30))
    assert text_later[1]["content"].startswith(
        "=== TOOL RESULTS ===\n[Earlier in this turn 10 tool round(s) were dropped"
    )


def test_trim_conversation_tail_enforces_token_budget() -> None:
    """Preserve the newest round while fitting the measured tool allowance."""
    tail = []
    for i in range(10):
        tail += [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "function": {"name": "shell", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": f"call_{i}", "content": "x" * 32_000},
        ]

    trimmed = trim_tool_tail(tail)
    used = sum(map(message_tokens, trimmed))
    assert used <= TOOL_TAIL_MAX_TOKENS
    # The newest round always survives, even on its own.
    assert trimmed[-1]["tool_call_id"] == "call_9"


def test_is_connected_uses_the_gateway_websocket():
    bot = SimpleNamespace(is_closed=lambda: False, ws=SimpleNamespace(open=True))
    assert DameCurieBot.is_connected(bot) is True
    bot.ws.open = False
    assert DameCurieBot.is_connected(bot) is False
    bot.ws = None
    assert DameCurieBot.is_connected(bot) is False
    bot.is_closed = lambda: True
    bot.ws = SimpleNamespace(open=True)
    assert DameCurieBot.is_connected(bot) is False


def test_a_model_change_only_changes_the_volatile_block():
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    memory = FakeMemory(
        [
            {"author": "alice", "author_id": "456", "content": "hi", "timestamp": old},
            {"author": "Curie", "author_id": "1", "content": "hey", "timestamp": old},
        ]
    )
    bot = _bot(memory)

    async def run():
        return await DameCurieBot._build_messages(bot, _message(), "latest")

    first = asyncio.run(run())
    # A provider reload replaces the main provider between turns.
    bot.ai_provider = SimpleNamespace(model="deepseek/next-model")
    second = asyncio.run(run())

    volatile = [i for i, m in enumerate(first) if str(m["content"]).startswith("Your model for this reply: ")]
    transcript = [i for i, m in enumerate(first) if "<previous_conversation>" in str(m["content"])]
    assert len(volatile) == 1 and transcript and transcript[-1] < volatile[0]
    v = volatile[0]
    assert first[:v] == second[:v]
    assert first[v + 1 :] == second[v + 1 :]
    assert first[v]["content"].startswith("Your model for this reply: synthetic-model\n")
    assert second[v]["content"].startswith("Your model for this reply: deepseek/next-model\n")
    # A prompt budget trim keeps the head of the volatile block.
    trimmed = trim_middle(second[v]["content"] + "123" * 5000, 512)
    assert token_count(trimmed) <= 512
    assert trimmed.startswith("Your model for this reply: deepseek/next-model\n")


def test_audio_notice_follows_the_model_without_claiming_sound_from_images() -> None:
    """A model change can affect current capabilities without rewriting earlier chat."""
    bot = _bot(FakeMemory([]))
    bot._control.update(process_audio=True, audio_input_disabled_models=["synthetic-model"])
    first = asyncio.run(DameCurieBot._build_messages(bot, _message(), "take a look", has_media=True))
    bot.ai_provider = SimpleNamespace(model="synthetic-model-audio")
    second = asyncio.run(DameCurieBot._build_messages(bot, _message(), "take a look", has_media=True))
    index = next(i for i, row in enumerate(first) if row["content"].startswith("Your model for this reply:"))
    assert first[:index] == second[:index]
    blocked = first[index + 1]["content"]
    assert isinstance(blocked, AudioInputStatus)
    assert "Direct audio input is off for this model" in blocked
    assert "transcript" in blocked
    assert "video frames" in blocked.lower()
    assert "Direct audio input is on for this model" in second[index + 1]["content"]
    assert "Audio included in this request: no" in blocked
    assert token_count(blocked) == token_count(second[index + 1]["content"])
    assert token_count(blocked) == token_count(AudioInputStatus.render(True, True))
    for messages in (first, second):
        assert all("images/audio/video are in the payload" not in row["content"] for row in messages)


def test_audio_reload_problem_is_visible_to_the_model() -> None:
    """The previous capabilities remain active if a control edit is invalid."""
    bot = _bot(FakeMemory([]))
    bot._audio_control_error = "audio_input_disabled_models must be a list of exact model IDs"
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "what happened?"))
    assert any(bot._audio_control_error in row["content"] for row in messages)
