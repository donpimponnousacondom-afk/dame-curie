"""Root, 13 December 2026: she sees each failed memory write in her next prompt."""

import asyncio
import base64
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import bot as bot_module
import bot_tools
import rag_memory
from bot import DameCurieBot
from error_reporting import FailureNotices, describe_failure
from providers import ProviderResult
from rag_memory import RAGMemoryManager
from test_bot_mentions import app_message, mention_bot  # noqa: F401 - pytest fixtures, used by name
from test_foreground_observability import Message, foreground_bot, measured_call  # noqa: F401 - pytest fixtures, used by name
from test_message_updates import _bot, _message
from test_tts_silent import FakeTool, _native_bot, _native_call
from test_web_rag_store import _stub_embed

FAILED = RuntimeError("disk full")


def _pending(bot, channel_id) -> str:
    return bot._failure_notices.pending(str(channel_id))[1]


def test_a_failed_inbound_write_reaches_her_next_prompt(mention_bot, app_message):
    mention_bot._control["store_memory"] = True
    mention_bot._failure_notices = FailureNotices()
    mention_bot._recent_users = {}
    mention_bot._memory_author = lambda message: message.author
    mention_bot._memory_author_is_bot = lambda author: bool(author.bot)
    mention_bot._reply_meta_from_message = lambda message: {}
    mention_bot.rem_log = None
    mention_bot.add_message_to_memory = AsyncMock(side_effect=FAILED)
    app_message.author.display_name = "sender"
    app_message.guild.get_member = lambda member_id: None
    asyncio.run(DameCurieBot._on_message_impl(mention_bot, app_message))
    assert (
        "The harness could not save message 100000000000000004 to channel memory "
        "(RuntimeError: disk full). No error reply was sent."
    ) in _pending(mention_bot, 100000000000000003)
    mention_bot._dispatch_reply.assert_called_once()


@pytest.mark.parametrize("raised", [True, False])
def test_failed_background_media_reaches_her_next_prompt(
    mention_bot, app_message, raised
):
    mention_bot._control["process_images"] = True
    mention_bot._failure_notices = FailureNotices()
    app_message.content = "look at this"
    mention_bot._message_carries_media = lambda message: True
    failed_item = {
        "filename": "big api_key=sk-live-123",
        "error": "over the 10 MiB image limit",
    }
    mention_bot._extract_media = AsyncMock(
        side_effect=FAILED if raised else None, return_value=([], [failed_item])
    )
    mention_bot._extract_embeds = AsyncMock(return_value=[])
    mention_bot._extract_linked_media = AsyncMock(return_value=[])
    mention_bot._cache_media_context = lambda channel_id, media: None
    asyncio.run(DameCurieBot._on_message_impl(mention_bot, app_message))
    expected = (
        "The harness could not cache media from message 100000000000000004 "
        "(RuntimeError: disk full). No error reply was sent."
        if raised
        else "The harness could not cache big api_key=[REDACTED] from message 100000000000000004 "
        "(over the 10 MiB image limit). No error reply was sent."
    )
    assert expected in _pending(mention_bot, 100000000000000003)


def test_a_failed_own_message_write_names_the_delivered_message(monkeypatch):
    bot = _bot()
    bot._failure_notices = FailureNotices()
    bot._connection = SimpleNamespace(user=SimpleNamespace(id=5))
    bot._arm_watch_from_own_message = AsyncMock()
    bot.add_message_to_memory = AsyncMock(side_effect=FAILED)
    monkeypatch.setattr(bot_module, "record_delivered_footer", lambda *a, **k: None)
    asyncio.run(DameCurieBot._record_own_message(bot, _message(31, "my reply")))
    assert (
        "Discord received message 31. The harness could not save it to channel memory "
        "(RuntimeError: disk full)."
    ) in _pending(bot, 22)


def test_a_failed_edit_write_reaches_her_next_prompt():
    bot = _bot()
    bot._failure_notices = FailureNotices()
    bot.add_message_to_memory = AsyncMock(side_effect=FAILED)
    bot._extract_context_media = AsyncMock(return_value=[])
    asyncio.run(DameCurieBot._refresh_edited_message(bot, _message(77, "new text")))
    assert (
        "The harness could not save the edit of message 77 to channel memory "
        "(RuntimeError: disk full). No error reply was sent."
    ) in _pending(bot, 22)


def test_a_failed_late_embed_write_reaches_her_next_prompt(
    foreground_bot, measured_call
):
    bot, message = foreground_bot, Message()
    refreshed = Message()
    bot._wait_for_late_embeds = AsyncMock(return_value=refreshed)
    bot.memory = object()
    bot.add_message_to_memory = AsyncMock(side_effect=FAILED)
    bot._dispatch_tool_calls = AsyncMock(return_value=("Answer", [], []))
    bot._message_memory_item = lambda message, edited=False: {"content": "late"}
    bot._generate_response = AsyncMock(
        return_value=ProviderResult("ok", metrics=measured_call)
    )
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert (
        f"The harness could not save the late embeds of message {refreshed.id} "
        "to channel memory (RuntimeError: disk full)."
    ) in _pending(bot, message.channel.id)


def test_a_failed_delivery_note_write_keeps_the_note(foreground_bot, measured_call):
    bot, message = foreground_bot, Message()
    bot._generate_response = AsyncMock(
        return_value=ProviderResult("word " * 1000, metrics=measured_call)
    )
    bot._dispatch_tool_calls = AsyncMock(return_value=("word " * 1000, [], []))
    bot.memory = object()
    bot._send_with_slowmode = AsyncMock(
        side_effect=[SimpleNamespace(id=501, channel=message.channel), None]
    )
    bot.add_message_to_memory = AsyncMock(side_effect=FAILED)
    asyncio.run(DameCurieBot._handle_message(bot, message))
    note = bot.add_message_to_memory.await_args.args[1]["content"]
    assert note.startswith("[Delivery incomplete: 1 of ")
    assert (
        f"The harness could not save the delivery note for message {message.id} "
        f"to channel memory (RuntimeError: disk full). The note was: {note}"
    ) in _pending(bot, message.channel.id)


class _FailingMemory:
    async def add_to_channel_memory(self, channel_id, row):
        raise FAILED


def _tool_notice(name: str) -> str:
    return (
        f"The harness could not save your {name} call to channel memory "
        "(RuntimeError: disk full). Channel history does not show this call."
    )


def test_a_failed_tool_history_write_reaches_her_next_prompt():
    bot = _native_bot({"react": FakeTool("Reacted")}, store_memory=True)
    bot.memory = _FailingMemory()
    message = SimpleNamespace(guild=None, channel=SimpleNamespace(id=123))
    _, tool_results = asyncio.run(
        DameCurieBot._dispatch_tool_calls(
            bot, message, "", native_tool_calls=[_native_call("react", {"emoji": "x"})]
        )
    )
    assert tool_results == ["Tool react: Reacted"]
    assert _tool_notice("react") in _pending(bot, 123)


def test_a_failed_history_write_for_an_escaped_tool_reaches_her_next_prompt(
    monkeypatch,
):
    bot = _native_bot(
        {"react": FakeTool("Reacted"), "web_search": FakeTool("unused")},
        store_memory=True,
    )
    bot.memory = _FailingMemory()
    message = SimpleNamespace(guild=None, channel=SimpleNamespace(id=123))
    original = DameCurieBot._execute_tool_by_name

    async def execute(self, message, name, params, **kwargs):
        if name == "web_search":
            raise ConnectionResetError("peer reset")
        return await original(self, message, name, params, **kwargs)

    monkeypatch.setattr(DameCurieBot, "_execute_tool_by_name", execute)
    raw = [
        _native_call("react", {"emoji": "x"}, "one"),
        _native_call("web_search", {"query": "test"}, "two"),
    ]
    asyncio.run(
        DameCurieBot._dispatch_tool_calls(bot, message, "", native_tool_calls=raw)
    )
    assert _tool_notice("web_search") in _pending(bot, 123)


@pytest.mark.parametrize(
    "names,expected,skip,runs",
    [
        # The first call runs and records the same text, so the skipped call is the second time.
        (
            ["no_response", "no_response"],
            _tool_notice("no_response") + " (this happened 2 times)",
            "Tool no_response: Skipped duplicate",
            {"no_response": 1, "send_message": 0},
        ),
        (
            ["send_message", "no_response"],
            _tool_notice("no_response"),
            "Tool no_response: Skipped - a send_message",
            {"no_response": 0, "send_message": 1},
        ),
        (
            ["no_response", "send_message"],
            _tool_notice("send_message"),
            "Tool send_message: Skipped - no_response",
            {"no_response": 1, "send_message": 0},
        ),
    ],
)
def test_a_failed_history_write_for_a_skipped_terminal_tool_reaches_her_next_prompt(
    names, expected, skip, runs
):
    tools = {
        "no_response": FakeTool("silent"),
        "send_message": FakeTool("__MESSAGE_SENT__\nhi"),
    }
    bot = _native_bot(tools, store_memory=True)
    bot.memory = _FailingMemory()
    message = SimpleNamespace(guild=None, channel=SimpleNamespace(id=123))
    raw = [_native_call(name, {}, f"call_{i}") for i, name in enumerate(names)]
    _, tool_results = asyncio.run(
        DameCurieBot._dispatch_tool_calls(bot, message, "", native_tool_calls=raw)
    )
    assert any(line.startswith(skip) for line in tool_results)
    assert {name: len(tool.calls) for name, tool in tools.items()} == runs
    assert f"- {expected}\n" in _pending(bot, 123) + "\n"


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def test_a_failed_image_history_write_keeps_the_image_result(monkeypatch):
    config = SimpleNamespace(
        IMAGE_GEN_PROTOCOL="images",
        IMAGE_GEN_BASE_URL="https://images.example.invalid/v1",
        IMAGE_GEN_API_KEY="",
        IMAGE_GEN_MODELS={"synthetic-image-a": "Illustrations"},
        IMAGE_GEN_MODEL="synthetic-image-a",
        IMAGE_GEN_QUALITY="high",
        IMAGE_GEN_TIMEOUT=300,
    )
    owner = SimpleNamespace(
        config=config,
        memory=_FailingMemory(),
        _current_progress_by_channel={},
        _failure_notices=FailureNotices(),
    )
    tool = bot_tools.ImageGeneratorTool(owner)
    message = SimpleNamespace(
        attachments=[], channel=SimpleNamespace(id=42, send=AsyncMock())
    )
    response = MagicMock(status=200)
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=None)
    response.text = AsyncMock(
        return_value=json.dumps(
            {"data": [{"b64_json": base64.b64encode(PNG).decode()}]}
        )
    )
    session = MagicMock()
    session.post.return_value = response
    monkeypatch.setattr(
        "bot_tools._get_shared_session", AsyncMock(return_value=session)
    )
    monkeypatch.setattr(
        "bot_tools._persist_public_image",
        MagicMock(return_value=("/synthetic/image.png", "")),
    )
    result = asyncio.run(
        tool.execute(message, prompt="a fox", model="", quality="high")
    )
    assert result.startswith("Image generated, NOT sent: a fox")
    assert "\nLocal path: /synthetic/image.png " in result
    assert (
        "Your image was generated. The harness could not save its channel memory row "
        "(RuntimeError: disk full)."
    ) in _pending(owner, 42)


def test_a_failed_chess_record_reaches_her_next_prompt():
    owner = SimpleNamespace(memory=_FailingMemory(), _failure_notices=FailureNotices())
    message = SimpleNamespace(channel=SimpleNamespace(id=7))
    asyncio.run(
        bot_tools._chess_record(owner, message, "chess move e4 password=hunter2")
    )
    assert (
        "The harness could not save this chess record to channel memory "
        "(RuntimeError: disk full): chess move e4 password=[REDACTED]"
    ) in _pending(owner, 7)


def test_a_failed_web_result_store_keeps_the_search_results(monkeypatch):
    class Search:
        def __init__(self, *args, **kwargs):
            pass

        def text(self, *args, **kwargs):
            return [{"title": "Hit", "href": "https://example.com/a", "body": "Body."}]

    monkeypatch.setattr(bot_tools, "_DDGS_AVAILABLE", True)
    monkeypatch.setattr(bot_tools, "_DDGS", Search)
    owner = SimpleNamespace(
        config=SimpleNamespace(RAG_WEB_STORE_ENABLED=True),
        memory=SimpleNamespace(store_web_results=AsyncMock(side_effect=FAILED)),
        _failure_notices=FailureNotices(),
    )
    message = SimpleNamespace(guild=None, channel=SimpleNamespace(id=9))
    result = asyncio.run(bot_tools.WebSearchTool(owner).execute(message, query="news"))
    hit = {"title": "Hit", "href": "https://example.com/a", "body": "Body."}
    assert result == bot_tools._format_web_hits([bot_tools._normalize_web_hit(hit)])
    assert (
        "Web search returned results. The harness could not save them to search memory "
        "(RuntimeError: disk full)."
    ) in _pending(owner, 9)


def test_a_failed_web_result_row_is_not_reported_as_zero_new_rows(
    tmp_path, monkeypatch
):
    _stub_embed(monkeypatch)

    original = rag_memory._embedding_to_blob
    calls = []

    def broken_once(vector):
        calls.append(vector)
        if len(calls) == 1:
            raise ValueError("bad vector") from OSError("mmap failed")
        return original(vector)

    monkeypatch.setattr(rag_memory, "_embedding_to_blob", broken_once)

    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        results = [
            {"title": "Bad", "href": "https://example.com/a", "body": "Body."},
            {"title": "Good", "href": "https://example.com/b", "body": "Body."},
        ]
        with pytest.raises(RuntimeError) as raised:
            await mgr.store_web_results(query="news", results=results)
        # The good row was committed, not only written in an open transaction.
        assert not mgr._db.in_transaction
        assert describe_failure(raised.value) == (
            "RuntimeError: 1 of 2 web results were not saved "
            "<- caused by ValueError: bad vector <- caused by OSError: mmap failed"
        )
        rows = mgr._db.execute(
            "SELECT COUNT(*) AS c FROM vectors WHERE kind=?",
            (rag_memory.WEB_RESULT_KIND,),
        ).fetchone()
        assert rows["c"] == 1

    asyncio.run(run())


def test_a_failed_web_result_transaction_rolls_back_and_raises(tmp_path, monkeypatch):
    _stub_embed(monkeypatch)

    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        stored = [{"title": "Old", "href": "https://example.com/old", "body": "Body."}]
        assert await mgr.store_web_results(query="old", results=stored) == 1

        def prune(**kwargs):
            # A change inside the transaction, then a failure.
            mgr._db.execute(
                "DELETE FROM vectors WHERE kind=?", (rag_memory.WEB_RESULT_KIND,)
            )
            raise sqlite3.OperationalError("disk I/O error")

        mgr._prune_web_results_locked = prune
        results = [{"title": "Hit", "href": "https://example.com/a", "body": "Body."}]
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            await mgr.store_web_results(query="news", results=results)
        rows = mgr._db.execute(
            "SELECT COUNT(*) AS c FROM vectors WHERE kind=?",
            (rag_memory.WEB_RESULT_KIND,),
        ).fetchone()
        assert rows["c"] == 1

    asyncio.run(run())


def test_disabled_audio_never_displaces_a_real_background_failure(
    mention_bot: SimpleNamespace, app_message: SimpleNamespace,
) -> None:
    """Intentionally skipped uploads must keep their links without using failure slots."""
    mention_bot._control.update(process_images=True, process_audio=False)
    mention_bot._failure_notices = FailureNotices()
    channel = str(app_message.channel.id)
    mention_bot._failure_notices.record(channel, "Could not save an earlier post. Disk full.")
    before = mention_bot._failure_notices.pending(channel)
    app_message.content = "voice memos"
    app_message.attachments = [
        SimpleNamespace(filename=f"memo-{i}.ogg", content_type="audio/ogg", size=720,
                        url=f"https://cdn.example.test/memo-{i}.ogg")
        for i in range(8)
    ]
    mention_bot._message_carries_media = lambda message: True
    mention_bot._extract_media = DameCurieBot._extract_media.__get__(mention_bot)
    mention_bot._payload_attr_list = DameCurieBot._payload_attr_list
    mention_bot._media_item = DameCurieBot._media_item
    mention_bot._max_media_bytes = DameCurieBot._max_media_bytes.__get__(mention_bot)
    mention_bot._extract_sticker_emoji_media = AsyncMock(return_value=[])
    mention_bot._extract_embeds = AsyncMock(return_value=[])
    mention_bot._extract_linked_media = AsyncMock(return_value=[])
    mention_bot._cache_media_context = MagicMock()
    asyncio.run(DameCurieBot._on_message_impl(mention_bot, app_message))
    assert mention_bot._failure_notices.pending(channel) == before
    media = mention_bot._cache_media_context.call_args.args[1]
    summary = DameCurieBot._format_media_summary(media, [])
    assert summary.count("Direct audio input was off") == len(app_message.attachments)
    assert all(attachment.url in summary for attachment in app_message.attachments)
