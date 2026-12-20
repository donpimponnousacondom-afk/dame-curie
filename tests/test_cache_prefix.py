"""Check the Discord prompt and native tool prefixes at the HTTP boundary."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import DameCurieBot, ToolCircuitBreaker
from bot_tools import MoreToolsTool, YouTubeTool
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
    bot._tool_breaker = ToolCircuitBreaker()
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


@pytest.mark.parametrize("stage", ["inference", "prompt"])
def test_a_failure_notice_invites_review_only_while_visible(
    cache_bot: SimpleNamespace, stage: str
) -> None:
    """Keep the original cause and the stable prompt prefix. Never ask for a write on the next clean turn."""
    from test_prompt_tiers import _Memory

    cache_bot._is_admin = lambda uid: uid == 7
    cache_bot._control["long_term_memory_enabled"] = True
    cache_bot.memory = _Memory()
    session = FakeSequenceSession([FakeResponse(), FakeResponse()])
    cache_bot.ai_provider._session = session
    request = Message()
    request.mentions = []
    cause = RuntimeError("upstream refused a batch")
    if stage == "inference":
        DameCurieBot._record_failure(cache_bot, request, "inference failed", cause, replied=True)
    else:
        cache_bot.memory.compaction_status.side_effect = [cause, "No compaction receipts here."]
    for _ in range(2):
        asyncio.run(DameCurieBot._handle_message(cache_bot, request))
    alerted, clean = session.payloads
    assert alerted["tools"] == clean["tools"]
    assert alerted["messages"][:2] == clean["messages"][:2]
    assert "RuntimeError: upstream refused a batch" in json.dumps(alerted["messages"])
    assert alerted["messages"][-1]["content"].startswith("Recovery check")
    assert "upstream refused a batch" not in json.dumps(clean["messages"])
    assert "Recovery check" not in json.dumps(clean["messages"])


def test_automatic_catalog_failure_reaches_recovery(
    cache_bot: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """A returned playlist error needs the same recovery guidance as an exception."""
    from test_prompt_tiers import _Memory

    bot = cache_bot
    bot._is_admin = lambda uid: uid == 7
    bot._control["long_term_memory_enabled"] = True
    bot.memory = _Memory()
    youtube = YouTubeTool(bot)
    youtube._dump_playlist = AsyncMock(return_value={"error": "playlist unavailable"})
    bot.tools["youtube"] = youtube
    session = FakeSequenceSession([FakeResponse(), FakeResponse()])
    bot.ai_provider._session = session
    request = Message()
    request.mentions = []
    request.content = "Check https://www.youtube.com/playlist?list=PLabc123"
    asyncio.run(DameCurieBot._handle_message(bot, request))
    for _ in range(bot._tool_breaker.threshold):
        bot._tool_breaker.record_failure("search_notes")
    asyncio.run(DameCurieBot._handle_message(bot, request))
    assert len(session.payloads) == 2
    assert youtube._dump_playlist.await_count == 2
    for index, payload in enumerate(session.payloads):
        messages = payload["messages"]
        assert json.dumps(messages).count("Error listing YouTube playlist: playlist unavailable") == 1
        assert ("Recovery check" in json.dumps(messages)) is (index == 0)
        assert payload["provider"] == ROUTE
    assert "Error listing YouTube playlist: playlist unavailable" in caplog.text


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize(("protocol", "choice", "remind"), [
    ("native", None, True),
    ("custom", None, True),
    ("off", None, False),
    ("custom", "none", True),
    ("native", "none", False),
    ("native", "auto", True),
    ("native", "required", True),
    ("native", {"type": "function", "function": {"name": "search_notes"}}, False),
    ("native", {"type": "custom", "custom": {"name": "other"}}, False),
    ("native", ("search_notes",), False),
    ("native", ("writer",), False),
    ("native", ("search_notes", "writer"), True),
])
def test_recovery_requires_an_active_protocol_at_http(
    cache_bot: SimpleNamespace, admin: bool, protocol: str, choice: str | dict | tuple[str, ...] | None, remind: bool
) -> None:
    """Keep the error and provider options even when the request cannot call both note tools."""
    from test_prompt_tiers import _Memory

    bot = cache_bot
    bot._is_admin = lambda uid: admin
    bot._control.update(long_term_memory_enabled=True, native_tool_calls=protocol == "native")
    bot.config.CUSTOM_TOOL_CALLS = protocol == "custom"
    writer = "manage_note" if admin else "save_lesson"
    if isinstance(choice, tuple):
        tools = [{"type": "function", "function": {"name": writer if name == "writer" else name}} for name in choice]
        choice = {"type": "allowed_tools", "allowed_tools": {"mode": "auto", "tools": tools}}
    if choice is not None:
        bot.config.OPENAI_EXTRA_BODY = {"provider": ROUTE, "tool_choice": choice}
        bot.ai_provider = OpenAICompatibleProvider(
            "https://provider.invalid/v1", "model", extra_body=bot.config.OPENAI_EXTRA_BODY
        )
        bot.ai_provider.available = True
        bot._generate_response = bot.ai_provider.generate_response
    bot.memory = _Memory()
    bot._format_media_summary = DameCurieBot._format_media_summary
    cause = "Image download failed"
    bot._extract_media.return_value = ([], [{"filename": "test", "mime_type": "image/png", "error": cause}])
    session = FakeSequenceSession([FakeResponse()])
    bot.ai_provider._session = session
    request = Message()
    request.mentions = []
    asyncio.run(DameCurieBot._handle_message(bot, request))
    (payload,) = session.payloads
    messages = json.dumps(payload["messages"])
    assert cause in messages
    options = {k: v for k, v in payload.items() if k not in {"messages", "tools"}}
    expected = {"model": "model", "provider": ROUTE}
    if choice is not None:
        expected["tool_choice"] = choice
    assert options == expected
    assert ("tools" in payload) is (protocol == "native")
    if protocol == "native":
        assert {"search_notes", writer} <= {tool["function"]["name"] for tool in payload["tools"]}
    assert ("Custom tool protocol:" in messages) is (protocol == "custom")
    assert ("Recovery check" in messages) is remind
    assert ("save_lesson" in messages) is (not admin and protocol != "off")


@pytest.mark.parametrize("source", ["error", "extraction", "skipped"])
def test_recovery_uses_the_current_attachment_failure(cache_bot: SimpleNamespace, source: str) -> None:
    """Show the actual download error and keep intentional skips separate."""
    from test_prompt_tiers import _Memory

    cache_bot._is_admin = lambda uid: uid == 7
    cache_bot._control["long_term_memory_enabled"] = True
    cache_bot.memory = _Memory()
    cache_bot._format_media_summary = DameCurieBot._format_media_summary
    cause = "Image input is off." if source == "skipped" else "Image download failed"
    if source == "extraction":
        cache_bot._extract_media.side_effect = ValueError(cause)
    else:
        cache_bot._extract_media.return_value = ([], [{"filename": "test", "mime_type": "image/png", source: cause}])
    session = FakeSequenceSession([FakeResponse()])
    cache_bot.ai_provider._session = session
    request = Message()
    request.mentions = []
    asyncio.run(DameCurieBot._handle_message(cache_bot, request))
    messages = session.payloads[0]["messages"]
    assert cause in json.dumps(messages)
    assert ("Recovery check" in json.dumps(messages)) is (source != "skipped")


def test_an_edit_discards_the_previous_recovery_check(cache_bot: SimpleNamespace) -> None:
    """An edit rebuilds the prompt. A failure from the discarded build must stay out of the request."""
    from test_prompt_tiers import _Memory

    cache_bot._is_admin = lambda uid: uid == 7
    cache_bot._control["long_term_memory_enabled"] = True
    cache_bot.memory = _Memory()
    cache_bot.memory.compaction_status.side_effect = [RuntimeError("discarded query"), "No compaction receipts here."]
    session = FakeSequenceSession([FakeResponse()])
    cache_bot.ai_provider._session = session
    request, edited = Message(), Message()
    request.mentions = edited.mentions = []
    edited.content = "Latest text"
    cache_bot._extract_media.side_effect = ValueError("discarded upload failure")
    cache_bot._begin_inflight_context = lambda *_: {"message_ids": set(), "latest_message": edited, "latest_media": [], "version": 1}
    cache_bot._apply_inflight_refresh = DameCurieBot._apply_inflight_refresh.__get__(cache_bot)
    asyncio.run(DameCurieBot._handle_message(cache_bot, request))
    assert cache_bot.memory.compaction_status.call_count == 2
    assert len(session.payloads) == 1
    messages = json.dumps(session.payloads[0]["messages"])
    assert "Latest text" in messages and "discarded query" not in messages and "discarded upload failure" not in messages
    assert "Recovery check" not in messages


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
    # This speaker is not an admin and this fixture has global memory off.
    assert initial_names == CORE_TOOL_NAMES - {"shell", "manage_note", "save_lesson"}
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


def test_waiting_for_a_slot_can_disable_the_prepared_recording(cache_bot: SimpleNamespace) -> None:
    """Send an accurate notice on the first attempt and the tool round after a control reload."""
    bot = cache_bot
    bot._control.update(process_audio=True)
    DameCurieBot._sync_audio_input_flags(bot)
    url = "https://cdn.example/voice-message.ogg"
    voice = {"filename": "voice-message.ogg", "mime_type": "audio/ogg", "b64": "QUJD", "url": url}
    bot._extract_media = AsyncMock(return_value=([], [voice]))
    bot._current_binary_media = DameCurieBot._current_binary_media.__get__(bot)
    bot._format_media_summary = DameCurieBot._format_media_summary

    async def disable_before_send(**kwargs: object) -> None:
        """Simulate a control reload once the recording and regular prompt are ready."""
        bot._control["audio_input_disabled_models"] = ["model"]
        DameCurieBot._sync_audio_input_flags(bot)

    bot._acquire_ai_slot = AsyncMock(side_effect=disable_before_send)
    call = tool_call("search_notes", query="boat", explanation="Check the notes.")
    assistant = {"role": "assistant", "content": "", "tool_calls": [call]}
    response = FakeResponse()
    response.json = AsyncMock(return_value={"choices": [{"message": assistant}]})
    session = FakeSequenceSession([response, FakeResponse()])
    bot.ai_provider._session = session
    message = Message()
    message.mentions = []
    message.content = "Transcript: The ferry leaves at four."
    asyncio.run(DameCurieBot._handle_message(bot, message))

    assert len(session.payloads) == 2
    for request in session.payloads:
        assert set(request) == {"model", "tools", "messages", "provider"}
        assert request["provider"] == ROUTE
        prompt = json.dumps(request["messages"])
        assert "input_audio" not in prompt and "QUJD" not in prompt
        assert url in prompt and message.content in prompt
        assert "Audio attached for this turn" not in prompt
        assert "Direct audio input is off for this model" in prompt
        assert "Audio included in this request: no" in prompt


def test_reenable_after_a_voice_upload_was_skipped(cache_bot: SimpleNamespace) -> None:
    """Restoring audio cannot recover an upload that was never downloaded."""
    bot = cache_bot
    bot._control.update(process_audio=True, process_images=False, audio_input_disabled_models=["model"])
    DameCurieBot._sync_audio_input_flags(bot)
    message = Message()
    message.mentions = []
    url = "https://cdn.example/skipped.ogg"
    message.attachments = [SimpleNamespace(filename="skipped.ogg", size=37, content_type="audio/ogg", url=url)]
    bot._payload_attr_list = DameCurieBot._payload_attr_list
    bot._media_item = DameCurieBot._media_item
    bot._format_media_summary = DameCurieBot._format_media_summary
    bot._read_attachment_bytes = AsyncMock()
    _, media = asyncio.run(DameCurieBot._extract_media(bot, message))
    bot._read_attachment_bytes.assert_not_awaited()
    messages = asyncio.run(bot._build_messages(message, "Please listen.", media_summary=bot._format_media_summary(media, [])))

    bot._control["audio_input_disabled_models"] = []
    DameCurieBot._sync_audio_input_flags(bot)
    session = FakeSequenceSession([FakeResponse(), FakeResponse()])
    bot.ai_provider._session = session
    asyncio.run(bot.ai_provider.generate_response(messages))
    asyncio.run(bot.ai_provider.generate_response(messages, media=[
        {"source": "tool", "mime_type": "audio/wav", "b64": "QUJD"},
    ]))
    first, followup = session.payloads
    for request in session.payloads:
        prompt = json.dumps(request["messages"])
        assert "Direct audio input is on for this model" in prompt
        assert "Direct audio input is off" not in prompt
        assert "audio input was off" in prompt and url in prompt
    assert "Audio included in this request: no" in json.dumps(first)
    assert "input_audio" not in json.dumps(first)
    assert "Audio included in this request: yes" in json.dumps(followup)
    assert followup["messages"][-1]["content"][-1]["input_audio"] == {"data": "QUJD", "format": "wav"}
