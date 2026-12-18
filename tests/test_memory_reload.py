"""Tests for RAGMemoryManager (replaces old MemoryManager tests)."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from bot import DameCurieBot
from rag_memory import RAGMemoryManager


def _run(coro):
    """Run an async coroutine in a fresh event loop."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_channel_memory_add_and_get(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.add_to_channel_memory("chan1", {
            "message_id": "m1",
            "author": "Alice",
            "author_id": "123",
            "content": "hello world",
            "timestamp": "2026-01-01T00:00:00+00:00",
        })
        mem = await mgr.get_channel_memory("chan1")
        assert len(mem) == 1
        assert mem[0]["author"] == "Alice"
        assert mem[0]["content"] == "hello world"
        assert await mgr.list_recent_channel_ids() == ["chan1"]

    _run(run())


def test_channel_memory_clear(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.add_to_channel_memory("chan1", {
            "message_id": "m1",
            "author": "Alice",
            "author_id": "123",
            "content": "hello",
            "timestamp": "2026-01-01T00:00:00+00:00",
        })
        await mgr.clear_channel_memory("chan1")
        assert len(await mgr.get_channel_memory("chan1")) == 0

        await mgr.add_to_channel_memory("chan1", {
            "message_id": "u1",
            "author": "Alice",
            "author_id": "123",
            "content": "user line",
            "timestamp": "2026-01-01T00:00:00+00:00",
        })
        await mgr.add_to_channel_memory("chan1", {
            "message_id": "b1",
            "author": "Curie",
            "author_id": "999",
            "author_is_bot": True,
            "content": "bot line that is long enough to store",
            "timestamp": "2026-01-01T00:00:01+00:00",
        })
        assert len(await mgr.get_channel_memory("chan1")) == 2
        await mgr.clear_channel_memory("chan1")
        assert len(await mgr.get_channel_memory("chan1")) == 0

    _run(run())


def test_server_prompt(tmp_path):
    mgr = RAGMemoryManager(str(tmp_path))
    assert mgr.get_server_prompt("123") is None
    mgr.set_server_prompt("123", "be casual")
    assert mgr.get_server_prompt("123") == "be casual"
    mgr.clear_server_prompt("123")
    assert mgr.get_server_prompt("123") is None


def test_shared_context(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        sid = await mgr.add_shared_context({
            "content": "test fact",
            "scope": "global",
            "importance": 5,
        })
        sc = await mgr.list_shared_context()
        assert len(sc) == 1
        assert sc[0]["content"] == "test fact"
        ok = await mgr.remove_shared_context(sid)
        assert ok
        assert len(await mgr.list_shared_context()) == 0

    _run(run())


def test_chat_identity_survives_matching_bodies_links_and_restart(tmp_path: Path) -> None:
    """Keep distinct messages in order even when their embedding inputs are identical."""
    async def run() -> None:
        """Exercise the unique index and its boot migration against a real store."""
        mgr = RAGMemoryManager(str(tmp_path))
        rows = [
            ("m1", "Alice", "11", "https://a.example/one"),
            ("m2", "Alice", "11", "https://b.example/two"),
            ("m3", "Alice", "11", "yes"),
            ("m4", "Bob", "22", "yes"),
            ("m5", "Curie", "33", "yes"),
        ]
        for mid, author, uid, body in rows:
            await mgr.add_to_channel_memory("chan1", {
                "message_id": mid, "author": author, "author_id": uid,
                "content": body, "author_is_bot": uid == "33",
            })
        reopened = RAGMemoryManager(str(tmp_path))
        actual = await reopened.get_channel_memory("chan1")
        assert [(r["message_id"], r["author"], r["author_id"], r["content"]) for r in actual] == rows

    asyncio.run(run())


def test_edit_of_an_old_message_keeps_its_place(tmp_path: Path) -> None:
    """An old edit must not outrank a user's later correction."""
    async def run() -> None:
        """Replay a gateway edit and verify both its body and its order."""
        mgr = RAGMemoryManager(str(tmp_path))
        for mid, content in [("a", "red"), ("b", "tan"), ("a", "tan")]:
            await mgr.add_to_channel_memory("chan1", {"message_id": mid, "content": content})
        seen = await mgr.get_channel_memory("chan1")
        assert [(r["message_id"], r["content"]) for r in seen] == [("a", "tan"), ("b", "tan")]

    asyncio.run(run())


def test_message_dedup(tmp_path):
    """Adding a message with the same ID should replace, not duplicate."""
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.add_to_channel_memory("chan1", {
            "message_id": "m1",
            "author": "Alice",
            "author_id": "123",
            "content": "original",
            "timestamp": "2026-01-01T00:00:00+00:00",
        })
        await mgr.add_to_channel_memory("chan1", {
            "message_id": "m1",
            "author": "Alice",
            "author_id": "123",
            "content": "updated",
            "timestamp": "2026-01-01T00:00:01+00:00",
        })
        mem = await mgr.get_channel_memory("chan1")
        assert len(mem) == 1
        assert mem[0]["content"] == "updated"

    _run(run())


def test_each_send_keeps_its_own_discord_delivery_ids(tmp_path: Path) -> None:
    """Confirm that returned Discord IDs survive dispatch and a memory reload."""
    from unittest.mock import AsyncMock

    from bot_tools import SendMessageTool
    from test_prompt_cache import _bot, _message

    async def run() -> None:
        """Send identical text twice. Only one copy has arrived through the gateway."""
        manager = RAGMemoryManager(str(tmp_path))
        bot = _bot(manager)
        bot._control.update(tools_enabled=True, typing_indicator=False)
        bot.tools = {"send_message": SendMessageTool(bot)}
        bot._compatible_tool_names = DameCurieBot._compatible_tool_names.__get__(bot)
        bot._native_tools_enabled = DameCurieBot._native_tools_enabled.__get__(bot)
        bot._message_tool_platform = DameCurieBot._message_tool_platform.__get__(bot)
        bot._record_llm_trace = AsyncMock()
        message = _message()
        message.suppress_typing = True
        message.channel.send = AsyncMock(side_effect=[SimpleNamespace(id=80), SimpleNamespace(id=81)])
        calls = [
            {"id": str(i), "type": "function",
             "function": {"name": "send_message", "arguments": '{"content":"Done","reply":false}'}}
            for i in range(2)
        ]
        _, results = await DameCurieBot._process_native_tool_calls(bot, message, "", calls)
        assert results == ["Tool send_message: __MESSAGE_SENT__\nDone"] * 2
        await manager.add_to_channel_memory("123", {
            "author": "Curie", "author_id": "1", "message_id": "80", "content": "Done",
        })
        manager._db.close()
        bot.memory = RAGMemoryManager(str(tmp_path))
        rows = await bot.memory.get_channel_memory("123")
        assert [row["tool_message_ids"] for row in rows if row.get("is_tool")] == [["80"], ["81"]]
        bot._control.update(tools_enabled=False, entity_memory_enabled=False)
        prompt = await DameCurieBot._build_messages(bot, message, "what arrived?")
        history = next(m["content"] for m in prompt if m["content"].startswith("<previous_conversation>"))
        assert history.count("Done") == 2 and history.count("[Tool] send_message") == 1
        bot.memory._db.close()

    asyncio.run(run())


def test_repeated_tool_calls_keep_their_own_timestamps(tmp_path: Path) -> None:
    """An identical discovery call can occur before and after the same chat message."""
    async def run() -> None:
        """Check storage order with two calls and one chat row."""
        mgr = RAGMemoryManager(str(tmp_path))
        call = {"is_tool": True, "author": "Tool", "content": "Called more_tools with workflow"}
        await mgr.add_to_channel_memory("chan1", {**call, "timestamp": "first"})
        await mgr.add_to_channel_memory("chan1", {"content": "hello", "timestamp": "middle"})
        await mgr.add_to_channel_memory("chan1", {**call, "timestamp": "last"})
        rows = await mgr.get_channel_memory("chan1")
        assert [row["timestamp"] for row in rows] == ["first", "middle", "last"]
        assert rows[0]["message_id"] != rows[-1]["message_id"]

    asyncio.run(run())


def test_shared_context_accepts_budget_and_hides_expired_admin_facts(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.add_shared_context({
            "content": "public fact",
            "scope": "global",
            "importance": 5,
            "visibility": "shared",
        })
        await mgr.add_shared_context({
            "content": "secret admin fact",
            "scope": "global",
            "importance": 9,
            "visibility": "admin_only",
        })
        await mgr.add_shared_context({
            "content": "expired fact",
            "scope": "global",
            "importance": 8,
            "visibility": "shared",
            "expires_at": "2000-01-01T00:00:00+00:00",
        })
        visible = await mgr.get_relevant_shared_context(
            user_id="1", is_admin=False, max_items=20, budget=10000
        )
        contents = [e["content"] for e in visible]
        assert "public fact" in contents
        assert "secret admin fact" not in contents
        assert "expired fact" not in contents
        admin = await mgr.get_relevant_shared_context(
            user_id="1", is_admin=True, max_items=20, budget=10000
        )
        admin_contents = [e["content"] for e in admin]
        assert "secret admin fact" in admin_contents

    _run(run())


def test_periodic_sweep_keeps_the_memory_of_a_quiet_channel(tmp_path):
    """A channel with no message for days keeps its rows after the 10-minute sweep."""

    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.add_to_channel_memory("quiet", {
            "message_id": "m1",
            "author": "Alice",
            "author_id": "123",
            "content": "the deploy key lives in the vault",
            "timestamp": "2026-01-01T00:00:00+00:00",
        })
        bot = SimpleNamespace(
            memory=mgr,
            _channel_locks=SimpleNamespace(prune=Mock(return_value=0)),
            _prune_per_channel_state=Mock(return_value=0),
        )
        await DameCurieBot._prune_idle_channel_state(bot)
        rows = await mgr.get_channel_memory("quiet")
        assert [row["content"] for row in rows] == ["the deploy key lives in the vault"]
        bot._channel_locks.prune.assert_called_once_with(all_idle=True)
        bot._prune_per_channel_state.assert_called_once_with()

    _run(run())
