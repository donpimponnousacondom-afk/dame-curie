"""Tests for RAGMemoryManager (replaces old MemoryManager tests)."""
import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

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


def test_prompt_reads_selected_rows_and_follows_parent_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Count complete rows returned by SQLite. Include the old exchange outside the name hints."""
    from test_prompt_tiers import _bot, _prompt

    monkeypatch.setattr("rag_memory.EMBEDDINGS_ENABLED", False)
    manager = RAGMemoryManager(str(tmp_path))
    bot = _bot(manager, {
        "entity_memory_enabled": False, "long_term_memory_enabled": True,
        "memory_history_messages": 8, "tool_history_messages": 1,
    })
    bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
    parent = {"message_id": "80", "author": "Alice", "author_id": "456", "content": "Old plan"}
    asyncio.run(manager.add_to_channel_memory("123", parent))
    asyncio.run(manager.add_to_channel_memory("123", {
        "message_id": "81", "author": "Hazel", "author_id": "321", "content": "Agreed",
        "reply_to_message_id": "80", "reply_to_author_id": "456",
    }))
    for i in range(120):
        asyncio.run(manager.add_to_channel_memory("123", {
            "message_id": str(100 + i), "author": "Sam", "author_id": "222",
            "content": f"entry {i}", "is_tool": bool(i % 2),
            "mentions": [{"name": "Quinn", "id": "900"}] if i == 70 else [],
        }))
    bodies = []

    def observe(cursor: sqlite3.Cursor, row: tuple) -> sqlite3.Row:
        """Measure data transfer at the SQLite boundary without a wall clock threshold."""
        result = sqlite3.Row(cursor, row)
        if "content" in result.keys():
            bodies.append(result["content"])
        return result

    manager._db.row_factory = observe
    before = _prompt(bot, "What did Hazel say?")
    assert "Old plan" in before and "Agreed" in before and "Quinn (ID 900)" in before
    assert 0 < len(bodies) <= 52 and "entry 0" not in bodies and "entry 1" not in bodies
    assert not manager._db.in_transaction
    asyncio.run(manager.add_to_channel_memory("123", {**parent, "content": "New plan"}))
    edited = _prompt(bot, "What did Hazel say?")
    assert "New plan" in edited and "Old plan" not in edited
    manager._db.execute("DELETE FROM vectors WHERE id='80'")
    deleted = _prompt(bot, "What did Hazel say?")
    assert "Agreed" in deleted and "New plan" not in deleted and "reply to 80" not in deleted
    manager._db.close()


def test_prompt_keeps_the_anchor_and_sparse_bot_posts_across_pruning(tmp_path: Path) -> None:
    """The oldest tool can leave the snapshot without moving the start of the chat block."""
    from test_prompt_tiers import _bot, _prompt

    manager = RAGMemoryManager(str(tmp_path), max_messages=69)
    bot = _bot(manager, {"entity_memory_enabled": False, "memory_history_messages": 16})
    asyncio.run(manager.add_to_channel_memory("123", {"content": "early tool", "is_tool": True}))
    for i in range(3):
        asyncio.run(manager.add_to_channel_memory("123", {
            "author_id": "1", "author_is_bot": True, "content": f"Exactly {i}",
        }))
    for i in range(65):
        asyncio.run(manager.add_to_channel_memory("123", {"content": f"chat {i}"}))
    first = _prompt(bot)
    assert "Posts 16/68" in first and "[Tool] early tool" in first
    assert "chat 49" in first and "chat 48" not in first
    assert 'opened 3 of your last 3 messages with "exactly"' in first
    asyncio.run(manager.add_to_channel_memory("123", {"content": "chat 65"}))
    second = _prompt(bot)
    assert "Posts 17/69" in second and "early tool" not in second
    assert "chat 49" in second and "chat 65" in second
    manager._db.close()


def test_lookup_setting_stays_consistent_with_the_preloaded_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settings reload during profile retrieval can take effect on the next prompt."""
    from test_prompt_tiers import _bot, _message

    monkeypatch.setattr("rag_memory.EMBEDDINGS_ENABLED", False)
    manager = RAGMemoryManager(str(tmp_path))
    bot = _bot(manager, {
        "entity_memory_enabled": True, "long_term_memory_enabled": False, "memory_history_messages": 5,
    })
    bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
    message = _message()
    message.mentions = [SimpleNamespace(id=321, bot=False, display_name="Hazel")]
    asyncio.run(manager.add_to_channel_memory("123", {
        "message_id": "80", "author": "Alex", "author_id": "42", "content": "The original boarding pass",
    }))
    asyncio.run(manager.add_to_channel_memory("123", {
        "message_id": "81", "author": "Hazel", "author_id": "321", "content": "At the east gate",
        "reply_to_message_id": "80", "reply_to_author_id": "42",
    }))
    for mid in range(90, 150):
        asyncio.run(manager.add_to_channel_memory("123", {
            "message_id": str(mid), "author": "Sam", "author_id": "88", "content": f"entry {mid}",
        }))

    async def reload(*args: object, **kwargs: object) -> dict:
        """Simulate a settings update between the room snapshot and long-term recall."""
        bot._control["long_term_memory_enabled"] = True
        return {}

    manager.get_user_profile = reload
    first = asyncio.run(DameCurieBot._build_messages(bot, message, "What did Hazel say?"))
    assert "Earlier messages in this channel" not in str(first)
    second = asyncio.run(DameCurieBot._build_messages(bot, message, "What did Hazel say?"))
    assert "The original boarding pass" in str(second) and "At the east gate" in str(second)
    manager._db.close()


def test_prompt_snapshot_closes_before_another_task_can_write(tmp_path: Path) -> None:
    """A second task cannot share a transaction while the prompt selects channel details."""
    from test_prompt_tiers import _bot, _prompt

    manager = RAGMemoryManager(str(tmp_path))
    db = manager._db
    seen: list[bool] = []

    def next_task() -> None:
        """Observe the connection on the next event loop turn."""
        seen.append(db.in_transaction)

    def at_begin(statement: str) -> None:
        """Schedule the other task exactly when the snapshot starts."""
        if statement == "BEGIN":
            asyncio.get_running_loop().call_soon(next_task)

    db.set_trace_callback(at_begin)
    try:
        _prompt(_bot(manager, {"entity_memory_enabled": False}))
        assert seen == [False]
    finally:
        db.close()


def test_header_reads_preserve_timestamp_ties_and_the_callers_transaction(tmp_path: Path) -> None:
    """Prompt selection and the complete read must agree even at one timestamp."""
    manager = RAGMemoryManager(str(tmp_path))
    db = manager._db
    for mid in ("92", "110", "111"):
        asyncio.run(manager.add_to_channel_memory("123", {"message_id": mid, "content": mid}))
    db.execute("UPDATE vectors SET created_at=1 WHERE channel_id='123'")
    db.execute("BEGIN")
    db.execute("UPDATE vectors SET content='uncommitted' WHERE id='110'")

    async def read_both() -> None:
        """Observe the caller's row version without publishing it."""
        async with manager.prompt_snapshot("123", []) as (rows, load):
            load(rows)
        full = await manager.get_channel_memory("123")
        assert [r["message_id"] for r in rows] == [r["message_id"] for r in full] == ["92", "110", "111"]
        assert rows[1]["content"] == "uncommitted"

    asyncio.run(read_both())
    assert db.in_transaction
    db.rollback()
    assert db.execute("SELECT content FROM vectors WHERE id='110'").fetchone()[0] == "110"
    db.close()


@pytest.mark.parametrize(("broken", "kind"), [("{", "JSONDecodeError"), ("[]", "ValueError")])
def test_prompt_reports_unreadable_channel_metadata(tmp_path: Path, broken: str, kind: str) -> None:
    """A bad tool flag must still identify the row and cause in the prompt."""
    from test_prompt_tiers import _bot, _prompt

    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(manager.add_to_channel_memory("123", {"message_id": "81", "content": "Coffee?"}))
    for mid in range(100, 160):
        asyncio.run(manager.add_to_channel_memory("123", {"message_id": str(mid), "content": "Next"}))
    manager._db.execute("UPDATE vectors SET metadata=? WHERE id='81'", (broken,))
    text = _prompt(_bot(manager, {"entity_memory_enabled": False}))
    assert f"memory row 81 has unreadable metadata ({kind}:" in text
    manager._db.close()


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


def test_chat_uses_subject_tags_and_dates_without_reciting_rank(tmp_path: Path) -> None:
    """A rare conversational word cannot outrank the topic of an older note."""
    from test_prompt_tiers import _bot, _message

    async def run() -> None:
        """Check the selected note on a live query and on a short follow-up."""
        manager = RAGMemoryManager(str(tmp_path))
        await manager.add_shared_context({
            "content": "The blue flag belongs to Hazel.", "scope": "guild:22",
            "importance": 5, "tags": ["hazel"], "timestamp": "2024-01-01T10:00:00+00:00",
        })
        await manager.add_shared_context({
            "content": "Do you remember what we agreed about the motor?", "scope": "guild:22", "importance": 9,
        })
        await manager.add_to_channel_memory("123", {
            "message_id": "71", "author": "alice", "author_id": "456",
            "guild_id": "22", "content": "I just spoke to Hazel.",
        })
        bot = _bot(manager, {
            "cross_context_enabled": True, "cross_context_max_items": 1, "entity_memory_enabled": False,
        })
        bot._is_admin = lambda uid: False
        msg = _message()
        msg.guild = SimpleNamespace(id=22)
        for question in ("What do you remember about Hazel?", "What do you remember about her?"):
            result = await DameCurieBot._build_messages(bot, msg, question)
            prompt = "\n".join(str(m["content"]) for m in result)
            assert "The blue flag belongs to Hazel." in prompt and "the motor" not in prompt
            assert "i5]" not in prompt and "d ago]" in prompt
        manager._db.close()

    asyncio.run(run())


def test_untagged_subject_beats_the_wording_of_the_question(tmp_path: Path) -> None:
    """A speaker can ask for a name without repeating the words of the saved note."""
    async def run() -> None:
        """Check the one available slot without any Discord mentions or topic tags."""
        manager = RAGMemoryManager(str(tmp_path))
        for text in ("Hazel won the sprint.", "Do you remember what we agreed about the motor?"):
            await manager.add_shared_context({"content": text, "scope": "guild:22"})
        for question in ("What do you remember about Hazel?", "what do you remember about hazel?"):
            facts = await manager.get_relevant_shared_context(guild_id="22", query=question, max_items=1)
            assert [row["content"] for row in facts] == ["Hazel won the sprint."]
        manager._db.close()

    asyncio.run(run())


def test_numeric_tags_from_the_watcher_are_text() -> None:
    """The watcher can save a number as a search term."""
    from test_prompt_tiers import _bot, _message

    bot = _bot(None)
    bot._is_admin = lambda uid: False
    bot._sensitive_context_text = DameCurieBot._sensitive_context_text
    bot._context_source_kind = DameCurieBot._context_source_kind.__get__(bot)
    entry = DameCurieBot._normalize_context_entry(bot, _message(), {
        "should_store": True, "summary": "The ferry runs every Friday.", "tags": ["ferry", 42],
    })
    assert entry["tags"] == ["ferry", "42"]


def test_a_saved_numeric_tag_cannot_block_a_different_note(tmp_path: Path) -> None:
    """Load an older tag list together with another note about the subject."""
    manager = RAGMemoryManager(str(tmp_path))
    legacy = asyncio.run(manager.add_shared_context({"content": "The ferry leaves at ten."}))
    manager._db.execute("UPDATE vectors SET metadata=? WHERE id=?", ('{"tags":[42]}', legacy))
    asyncio.run(manager.add_shared_context({"content": "Hazel held the rope."}))
    facts = asyncio.run(manager.get_relevant_shared_context(query="Hazel?"))
    assert [row["content"] for row in facts] == ["Hazel held the rope."]
    manager._db.close()


def test_mention_recall_uses_discord_order_when_an_old_post_arrives_late(tmp_path: Path) -> None:
    """An edit to an old post can add it to storage after a newer post."""
    from context_budget import mentioned_posts

    async def run() -> None:
        """Keep insertion order for the transcript. Select the most recent Discord post for the lookup."""
        manager = RAGMemoryManager(str(tmp_path))
        for mid, author, day in (("100", "321", 2), ("99", "321", 1), ("110", "456", 3)):
            await manager.add_to_channel_memory("123", {
                "message_id": mid, "author_id": author, "content": f"the post from day {day}",
                "timestamp": f"2026-10-0{day}T08:00:00+00:00",
            })
        history = await manager.get_channel_memory("123")
        assert [row["message_id"] for row in history] == ["100", "99", "110"]
        assert mentioned_posts(history, {"110"}, {"321"}, "111") == [history[0]]
        manager._db.close()

    asyncio.run(run())


def test_bad_shared_metadata_cannot_silently_change_the_answer(tmp_path: Path) -> None:
    """A failed scope check must reach the prompt and must not expose the unverified note."""
    from test_prompt_tiers import _bot, _message

    manager = RAGMemoryManager(str(tmp_path))
    row_id = asyncio.run(manager.add_shared_context({
        "content": "Hazel held the rope.", "scope": "guild:22", "importance": 5,
    }))
    manager._db.execute("UPDATE vectors SET metadata='{' WHERE id=?", (row_id,))
    bot = _bot(manager, {"cross_context_enabled": True, "entity_memory_enabled": False})
    bot._is_admin = lambda uid: False
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "What happened with Hazel?"))
    prompt = "\n".join(str(m["content"]) for m in result)
    assert "Hazel held the rope." not in prompt
    assert "cross-context facts could not be loaded" in prompt
    assert row_id in prompt and "JSONDecodeError" in prompt
    manager._db.close()


def test_chat_ranks_eligible_facts_before_the_item_limit(tmp_path: Path) -> None:
    """A person's name must work even when the first 20 facts are unrelated."""
    async def run() -> None:
        """Use the same visibility and expiry rules as an ordinary shared-context request."""
        manager = RAGMemoryManager(str(tmp_path))
        for index in range(160):
            await manager.add_shared_context({
                "content": f"A high priority event number {index}", "scope": "guild:22", "importance": 9,
            })
        for content, scope, extra in [
            ("Hazel organised the ferry game", "guild:22", {}),
            ("Hazel private profile", "user:321", {}),
            ("Hazel private in another DM", "dm:321", {}),
            ("Hazel in another server", "guild:23", {}),
            ("Hazel in another room", "channel:77", {}),
            ("Hazel expired", "guild:22", {"expires_at": "2000-01-01T00:00:00+00:00"}),
            ("Hazel for admins", "guild:22", {"visibility": "admin_only"}),
            ("Hazel hidden", "guild:22", {"visibility": "private", "source_user_id": "321"}),
        ]:
            await manager.add_shared_context({"content": content, "scope": scope, "importance": 5, **extra})
        selected = await manager.get_relevant_shared_context(
            user_id="1", guild_id="22", channel_id="66", query="Hazel?", max_items=1,
        )
        assert [row["content"] for row in selected] == ["Hazel organised the ferry game"]
        possible = await manager.get_relevant_shared_context(
            user_id="1", guild_id="22", channel_id="66", query="Hazel?", max_items=20,
        )
        assert [row["content"] for row in possible] == ["Hazel organised the ferry game"]
        default = await manager.get_relevant_shared_context(user_id="1", guild_id="22", max_items=1)
        assert default[0]["importance"] == 9
        manager._db.close()

    asyncio.run(run())


def test_rank_shared_names_in_the_outgoing_chat_prompt(tmp_path: Path) -> None:
    """An explicit mention should bring in room evidence without another person's private facts."""
    from test_prompt_tiers import _bot, _message

    async def run() -> None:
        """Check name and ID matching on a real channel snapshot with embeddings switched off."""
        manager = RAGMemoryManager(str(tmp_path))
        await manager.add_shared_context({
            "content": "The ferry quiz is run by member 321.", "scope": "guild:22", "importance": 5,
        })
        await manager.add_shared_context({
            "content": "Hazel won the sprint last week.", "scope": "guild:22", "importance": 5,
        })
        await manager.add_shared_context({
            "content": "hazel private example", "scope": "user:321", "visibility": "private", "importance": 9,
        })
        await manager.add_shared_context({
            "content": "The previous deadline was Thursday.", "scope": "guild:22", "importance": 9,
        })
        await manager.add_shared_context({"content": "Prefers short replies.", "scope": "user:456"})
        bot = _bot(manager, {"cross_context_enabled": True, "entity_memory_enabled": False})
        bot._is_admin = lambda uid: False
        msg = _message()
        msg.guild = SimpleNamespace(id=22)
        msg.mentions = [SimpleNamespace(id=321, bot=True, display_name="Hazel", name="hazel")]
        result = await DameCurieBot._build_messages(bot, msg, "You remember her?")
        prompt = "\n".join(str(m["content"]) for m in result)
        assert "run by member 321" in prompt and "Hazel won" in prompt
        assert "private example" not in prompt and "deadline" not in prompt
        preference = next(line for line in prompt.splitlines() if "Prefers short replies." in line)
        assert "[current speaker]" in preference
        assert "[this server]" in next(line for line in prompt.splitlines() if "Hazel won" in line)
        manager._db.close()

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


def test_shared_context_scans_past_an_oversized_first_note(tmp_path: Path) -> None:
    """Only whole notes inside the requested token allowance can enter the shared section."""
    from context_tokens import token_count

    async def run() -> None:
        """A longer high-priority fact leaves its slot available for the next eligible fact."""
        mgr = RAGMemoryManager(str(tmp_path))
        brief = "The gate is open."
        for content, importance in (("The longer route " * 20, 10), (brief, 5)):
            await mgr.add_shared_context({
                "scope": "global", "content": content, "importance": importance,
            })
        limit = token_count(brief)
        assert await mgr.get_relevant_shared_context(budget=0) == []
        assert await mgr.get_relevant_shared_context(budget=limit - 1) == []
        kept = await mgr.get_relevant_shared_context(budget=limit, max_items=1)
        assert [entry["content"] for entry in kept] == [brief]
        mgr._db.close()

    _run(run())


def test_invalid_note_token_budgets_are_visible(tmp_path: Path) -> None:
    """A broken allowance must neither hide a profile nor admit unlimited shared notes."""
    mgr = RAGMemoryManager(str(tmp_path))
    with pytest.raises(ValueError, match="bad-budget"):
        _run(mgr.get_entity_facts("111", budget="bad-budget"))
    with pytest.raises(ValueError, match="bad-budget"):
        _run(mgr.get_relevant_shared_context(budget="bad-budget"))
    mgr._db.close()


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
