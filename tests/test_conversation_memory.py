"""Exercise conversation compaction with temporary databases and synthetic messages."""

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from rag_memory import RAGMemoryManager

EMPTY = '{"recap":[],"facts":[]}'
NOTE = {
    "summary": "Hazel chose Oregano for her boat.",
    "sources": [1],
    "quote": "Oregano",
}
RESPONSE = json.dumps({"recap": [], "facts": [NOTE]})


async def populate(
    manager: RAGMemoryManager, channel: str = "10", start: int = 101
) -> None:
    """Supply a short room with one fact and two replies from the same person."""
    for offset, text in enumerate(
        ("I chose Oregano for my boat.", "Lovely weather!", "Coffee?")
    ):
        await manager.add_to_channel_memory(
            channel,
            {
                "message_id": str(start + offset),
                "author": "Hazel",
                "author_id": "31",
                "content": text,
                "guild_id": "20",
            },
        )


@pytest.mark.parametrize("reply", [EMPTY, RESPONSE])
def test_one_pass_even_across_restarts(tmp_path: Path, reply: str) -> None:
    """A valid empty response also marks a conversation complete."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    extract = AsyncMock(return_value=reply)
    manager._ltm_summarizer_fn = extract
    asyncio.run(manager.summarize_recent_to_ltm())
    manager._db.close()
    manager = RAGMemoryManager(str(tmp_path))
    manager._ltm_summarizer_fn = extract
    assert asyncio.run(manager.summarize_recent_to_ltm()) == 0
    extract.assert_awaited_once()
    assert len(manager.get_long_term_memory()) == int(reply == RESPONSE)
    manager._db.close()


def test_guilds_and_channels_get_separate_batches(tmp_path: Path) -> None:
    """Do not combine rooms, process private input or store tool traces as chat."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    asyncio.run(populate(manager, "11", 201))
    for mid, row in enumerate(
        (
            {"guild_id": ""},
            {"guild_id": "20", "is_tool": True},
            {"guild_id": "20", "author_is_bot": True},
            {"guild_id": "20", "author_is_bot": True, "reply_to_message_id": "201"},
            {
                "guild_id": "20",
                "author_is_bot": True,
                "reply_to_message_id": "101",
                "reply_to_author_id": "32",
            },
        ),
        301,
    ):
        asyncio.run(
            manager.add_to_channel_memory(
                "10",
                {
                    "message_id": str(mid),
                    "content": "unrelated sentinel",
                    "author_id": "33",
                    **row,
                },
            )
        )
    extract = AsyncMock(return_value=EMPTY)
    manager._ltm_summarizer_fn = extract
    assert asyncio.run(manager.summarize_recent_to_ltm()) == 0
    a, b = [call.args[0] for call in extract.await_args_list]
    assert "unrelated sentinel" not in a + b
    assert '"101"' in a and '"201"' not in a
    assert '"201"' in b and '"101"' not in b
    manager._db.close()


def test_keep_a_linked_exchange_including_bot_replies(tmp_path: Path) -> None:
    """Save speaker and post IDs from the database, even after the channel rolls over."""
    manager = RAGMemoryManager(str(tmp_path))
    authors = ["31", "41", "42", "41", "42"]
    for i, author in enumerate(authors):
        asyncio.run(
            manager.add_to_channel_memory(
                "10",
                {
                    "message_id": str(100 + i),
                    "author_id": author,
                    "author_is_bot": i > 0,
                    "author": "Hazel" if author == "42" else "Pat",
                    "reply_to_message_id": str(99 + i),
                    "reply_to_author_id": authors[i - 1],
                    "content": "Her boat is named Oregano." if i == 4 else f"turn {i}",
                    "guild_id": "20",
                },
            )
        )
    result = json.dumps({"recap": [], "facts": [{**NOTE, "sources": [5, 1, 3]}]})
    extract = AsyncMock(return_value=result)
    manager._ltm_summarizer_fn = extract
    assert asyncio.run(manager.summarize_recent_to_ltm()) == 1
    transcript = extract.await_args.args[0]
    assert (
        transcript.index("turn 0")
        < transcript.index("turn 2")
        < transcript.index("Oregano")
    )
    row = manager._db.execute("SELECT * FROM vectors WHERE kind='ltm'").fetchone()
    assert row["channel_id"] == row["guild_id"] == ""
    assert row["scope"] == "global" and row["content"] == NOTE["summary"]
    meta = json.loads(row["metadata"])
    assert meta["source_channel_id"] == "10" and meta["source_guild_id"] == "20"
    assert meta["source_message_ids"] == ["100", "102", "104"]
    assert meta["source_author_ids"] == ["31", "42", "42"]
    assert meta["source_timestamp"]
    asyncio.run(manager.clear_channel_memory("10"))
    assert manager._db.execute("SELECT count(*) FROM summary_inputs").fetchone()[0] == 0
    assert manager.get_long_term_memory()[0]["content"] == NOTE["summary"]
    assert asyncio.run(
        manager.edit_long_term_memory(row["id"], "A new independent note")
    )
    revised = manager._db.execute(
        "SELECT metadata FROM vectors WHERE kind='ltm'"
    ).fetchone()[0]
    assert "source_message_ids" not in json.loads(revised)
    manager._db.close()


@pytest.mark.parametrize(
    "bad",
    [
        "this is a line of prose",
        '{"recap":[],"facts":"a string"}',
        '{"recap":[],"facts":["I prefer Python"]}',
        json.dumps(
            {"recap": [], "facts": [NOTE, {**NOTE, "sources": [2], "quote": "Oregano"}]}
        ),
        json.dumps({"recap": [], "facts": [NOTE, {**NOTE, "sources": [4]}]}),
        json.dumps({"recap": [], "facts": [{**NOTE, "sources": [True]}]}),
        json.dumps({"recap": [], "facts": [{**NOTE, "quote": ""}]}),
        json.dumps({"recap": [], "facts": [{**NOTE, "quote": "a"}]}),
    ],
)
def test_bad_proof_leaves_the_batch_pending(tmp_path: Path, bad: str) -> None:
    """A malformed answer cannot write the first fact or advance the receipt."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    extract = AsyncMock(side_effect=[bad, RESPONSE])
    manager._ltm_summarizer_fn = extract
    with pytest.raises(RuntimeError, match="channel 10") as failure:
        asyncio.run(manager.summarize_recent_to_ltm())
    assert isinstance(failure.value.__cause__, ValueError)
    assert manager.get_long_term_memory() == []
    assert asyncio.run(manager.summarize_recent_to_ltm()) == 1
    assert extract.await_args_list[0] == extract.await_args_list[1]
    manager._db.close()


def test_database_failure_rolls_back_notes_and_receipts(tmp_path: Path) -> None:
    """A write error must leave the entire batch available for recovery."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    manager._ltm_summarizer_fn = AsyncMock(return_value=RESPONSE)
    manager._db.execute(
        "CREATE TRIGGER refused BEFORE INSERT ON summary_inputs BEGIN SELECT RAISE(FAIL,'out of room'); END"
    )
    with pytest.raises(RuntimeError) as failure:
        asyncio.run(manager.summarize_recent_to_ltm())
    assert isinstance(failure.value.__cause__, sqlite3.IntegrityError)
    assert "out of room" in str(failure.value.__cause__)
    assert not manager.get_long_term_memory()
    manager._db.execute("DROP TRIGGER refused")
    assert asyncio.run(manager.summarize_recent_to_ltm()) == 1
    manager._db.close()


def test_summary_does_not_commit_a_concurrent_edit(tmp_path: Path) -> None:
    """The provider answer must refer to the current source, not a stale revision."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))

    async def edit(transcript: str, max_facts: int) -> str:
        """Edit during the provider wait to exercise snapshot validation."""
        await manager.add_to_channel_memory(
            "10",
            {
                "message_id": "101",
                "author_id": "31",
                "guild_id": "20",
                "content": "Correction, it is Thyme.",
            },
        )
        return RESPONSE

    manager._ltm_summarizer_fn = edit
    with pytest.raises(RuntimeError) as failure:
        asyncio.run(manager.summarize_recent_to_ltm())
    assert "101 changed" in str(failure.value.__cause__)
    assert not manager.get_long_term_memory()
    extract = AsyncMock(return_value=EMPTY)
    manager._ltm_summarizer_fn = extract
    asyncio.run(manager.summarize_recent_to_ltm())
    assert (
        "Thyme" in extract.await_args.args[0]
        and "Oregano" not in extract.await_args.args[0]
    )
    manager._db.close()


def test_concurrent_summary_and_manual_command_share_coverage(tmp_path: Path) -> None:
    """The same fact can exist already. The new batch must still get one receipt."""

    async def run() -> None:
        """Hold both tasks in one event loop while the first extracts."""
        manager = RAGMemoryManager(str(tmp_path))
        await populate(manager)
        mid = await manager.add_long_term_memory(str(NOTE["summary"]))

        async def extract(transcript: str, max_facts: int) -> str:
            """Yield so the manual request starts inside the other call."""
            await asyncio.sleep(0)
            return RESPONSE

        callback = AsyncMock(side_effect=extract)
        manager._ltm_summarizer_fn = callback
        await asyncio.gather(
            manager.summarize_recent_to_ltm(), manager.summarize_recent_to_ltm()
        )
        callback.assert_awaited_once()
        assert [row["id"] for row in manager.get_long_term_memory()] == [mid]
        manager._db.close()

    asyncio.run(run())


def test_a_reply_after_compaction_carries_the_parent_once(tmp_path: Path) -> None:
    """Provide the original reply context without treating it as another new post."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    callback = AsyncMock(return_value=EMPTY)
    manager._ltm_summarizer_fn = callback
    asyncio.run(manager.summarize_recent_to_ltm())
    asyncio.run(
        manager.add_to_channel_memory(
            "10",
            {
                "message_id": "104",
                "author": "Otter",
                "author_id": "32",
                "author_is_bot": True,
                "guild_id": "20",
                "reply_to_message_id": "101",
                "reply_to_author_id": "31",
                "reply_to_content": "old stale title",
                "content": "You chose a good name.",
            },
        )
    )
    asyncio.run(manager.summarize_recent_to_ltm())
    assert callback.await_count == 2
    text = callback.await_args.args[0]
    assert text.count("Oregano") == 1 and "old stale title" not in text
    assert text.count("message_id") == 1 and '"104"' in text
    assert "earlier_reply_context" in text
    manager._db.close()


def test_a_duplicate_delivery_stays_complete_but_new_text_is_rechecked(
    tmp_path: Path,
) -> None:
    """The same Discord message keeps its receipt unless its content changes."""
    manager = RAGMemoryManager(str(tmp_path))
    item = {
        "guild_id": "20",
        "message_id": "101",
        "author_id": "31",
        "author": "Hazel",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "content": "My first idea.",
    }
    callback = AsyncMock(return_value=EMPTY)
    manager._ltm_summarizer_fn = callback
    for text in ("My first idea.", "My first idea.", "Actually, the second idea."):
        asyncio.run(manager.add_to_channel_memory("10", {**item, "content": text}))
        asyncio.run(manager.summarize_recent_to_ltm())
    assert callback.await_count == 2
    assert "second idea" in callback.await_args.args[0]
    manager._db.close()


def test_large_conversation_reaches_the_last_correction(tmp_path: Path) -> None:
    """Whole posts fit the token allowance without losing a late correction."""
    from context_tokens import token_count
    from conversation_memory import BATCH_TOKENS

    async def run() -> None:
        """Give the extractor one long post and a correction after smaller posts."""
        manager = RAGMemoryManager(str(tmp_path), max_messages=600)
        for i in range(525):
            text = (
                "x" * 6000 + "final detail" if i == 1 else f"small post {i} " + "x" * 80
            )
            await manager.add_to_channel_memory(
                "10",
                {
                    "message_id": str(1000 + i),
                    "guild_id": "20",
                    "author_id": "31",
                    "content": text,
                },
            )
        await manager.add_to_channel_memory(
            "10",
            {
                "message_id": "1600",
                "guild_id": "20",
                "author_id": "31",
                "content": "Actually the boat is called Oregano.",
            },
        )
        extract = AsyncMock(return_value=EMPTY)
        manager._ltm_summarizer_fn = extract
        await manager.summarize_recent_to_ltm()
        texts = [call.args[0] for call in extract.await_args_list]
        assert all(token_count(t) <= BATCH_TOKENS for t in texts)
        assert sum("final detail" in t for t in texts) == 1
        assert sum("Oregano" in t for t in texts) == 1
        assert sum(len(t.splitlines()) for t in texts) == 526
        await manager.add_to_channel_memory(
            "10",
            {
                "message_id": "1601",
                "guild_id": "20",
                "author_id": "31",
                "content": "new tail",
            },
        )
        extract.reset_mock()
        await manager.summarize_recent_to_ltm(min_posts=40)
        extract.assert_not_awaited()
        await manager.summarize_recent_to_ltm()
        assert (
            "new tail" in extract.await_args.args[0]
            and "Oregano" not in extract.await_args.args[0]
        )
        manager._db.close()

    asyncio.run(run())


@pytest.mark.parametrize("bot", [True, False])
def test_moving_cutoff_keeps_one_receipt_and_resolves_retained_parents(
    tmp_path: Path, bot: bool
) -> None:
    """The parent can leave the window without dropping the reply or changing its digest."""
    manager = RAGMemoryManager(str(tmp_path))
    now = datetime.now(timezone.utc)
    for mid, age, parent in (("100", 36, ""), ("101", 12, "100")):
        asyncio.run(
            manager.add_to_channel_memory(
                "10",
                {
                    "message_id": mid,
                    "guild_id": "20",
                    "author_id": mid,
                    "author_is_bot": bool(parent) and bot,
                    "reply_to_message_id": parent,
                    "content": "The original" if not parent else "I agree",
                    "timestamp": (now - timedelta(hours=age)).isoformat(),
                },
            )
        )
    callback = AsyncMock(return_value=EMPTY)
    manager._ltm_summarizer_fn = callback
    for hours in (24, 48, 24, 48):
        asyncio.run(manager.summarize_recent_to_ltm(hours=hours))
    texts = [call.args[0] for call in callback.await_args_list]
    assert len(texts) == 2
    assert "The original" in texts[0] and "I agree" in texts[0]
    assert "I agree" not in texts[1]
    manager._db.close()


def test_background_window_survives_startup_and_stops_at_seven_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The five-minute wait must not lose the oldest new message. Keep the explicit manual window."""
    birth = datetime.now(timezone.utc)
    manager = RAGMemoryManager(str(tmp_path))
    for age in (23 * 60 + 59, 169 * 60):
        asyncio.run(
            manager.add_to_channel_memory(
                "10",
                {
                    "message_id": str(age),
                    "guild_id": "20",
                    "author_id": "5",
                    "content": f"age {age}",
                    "timestamp": (birth - timedelta(minutes=age)).isoformat(),
                },
            )
        )
    manager._db.close()
    monkeypatch.setattr("rag_memory._utcnow", lambda: birth + timedelta(minutes=5))
    manager = RAGMemoryManager(str(tmp_path))
    callback = AsyncMock(return_value=EMPTY)
    manager._ltm_summarizer_fn = callback
    asyncio.run(manager.summarize_recent_to_ltm(hours=24))
    callback.assert_not_awaited()
    asyncio.run(manager.summarize_recent_to_ltm(on_error=pytest.fail))
    callback.assert_awaited_once()
    assert "age 1439" in callback.await_args.args[0]
    asyncio.run(manager.summarize_recent_to_ltm(hours=720, on_error=pytest.fail))
    callback.assert_awaited_once()
    manager._db.close()


def test_bad_room_cannot_starve_other_rooms_or_retry_every_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persist the delay across restarts. Allow the next good room to finish."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    asyncio.run(populate(manager, "11", 201))
    failures: list[RuntimeError] = []
    callback = AsyncMock(side_effect=["bad JSON", RESPONSE, EMPTY])
    manager._ltm_summarizer_fn = callback
    assert asyncio.run(manager.summarize_recent_to_ltm(on_error=failures.append)) == 1
    assert len(failures) == 1 and "channel 10" in str(failures[0])
    assert isinstance(failures[0].__cause__, json.JSONDecodeError)
    assert '"201"' in callback.await_args.args[0]
    manager._db.close()
    manager = RAGMemoryManager(str(tmp_path))
    manager._ltm_summarizer_fn = callback
    asyncio.run(manager.summarize_recent_to_ltm(on_error=failures.append))
    assert callback.await_count == 2
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    monkeypatch.setattr("rag_memory._utcnow", lambda: future)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=failures.append))
    assert callback.await_count == 3 and '"101"' in callback.await_args.args[0]
    assert len(failures) == 1
    manager._db.close()


def test_idle_checks_only_read_changed_posts_until_each_room_qualifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second room cannot postpone the first. Empty checks leave the full checkpoint and history alone."""
    now = datetime.now().astimezone()
    monkeypatch.setattr("rag_memory._utcnow", lambda: now)
    manager = RAGMemoryManager(str(tmp_path))
    callback = AsyncMock(return_value=EMPTY)
    manager._ltm_summarizer_fn = callback
    asyncio.run(populate(manager))
    asyncio.run(populate(manager, "11", 201))
    asyncio.run(manager.summarize_recent_to_ltm(on_error=pytest.fail))
    callback.reset_mock()
    allowed = Mock(return_value=True)
    manager._summary_input_allowed = allowed
    first = now
    asyncio.run(populate(manager, start=301))
    now += timedelta(seconds=60)
    asyncio.run(populate(manager, "11", 401))
    now += timedelta(seconds=29)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    callback.assert_not_awaited()
    assert {call.args[3] for call in allowed.call_args_list} == {
        "301", "302", "303", "401", "402", "403"
    }
    now += timedelta(seconds=1)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    callback.assert_awaited_once()
    assert '"301"' in callback.await_args.args[0]
    now += timedelta(seconds=60)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    assert callback.await_count == 2 and '"401"' in callback.await_args.args[0]
    allowed.reset_mock()
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    allowed.assert_not_called()
    checkpoint = manager._db.execute("SELECT last_full FROM summary_window").fetchone()
    assert checkpoint[0] == first.isoformat()
    manager._db.close()


def test_wait_for_one_room_counts_towards_silence_in_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recheck the clock after a slow provider call in another room."""
    now = datetime.now().astimezone()
    monkeypatch.setattr("rag_memory._utcnow", lambda: now)
    manager = RAGMemoryManager(str(tmp_path))

    async def delayed(transcript: str, max_facts: int) -> str:
        """Simulate a provider wait during which the next room becomes eligible."""
        nonlocal now
        now += timedelta(seconds=45)
        return EMPTY

    manager._ltm_summarizer_fn = delayed
    asyncio.run(populate(manager))
    now += timedelta(seconds=45)
    asyncio.run(populate(manager, "11", 201))
    now += timedelta(seconds=45)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    assert "3 retained posts" in manager.compaction_status("20", "11")
    manager._db.close()


@pytest.mark.parametrize(("count", "spacing"), [(40, 1), (11, 60)])
def test_continuous_traffic_qualifies_by_count_or_oldest_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int, spacing: int
) -> None:
    """Fresh arrivals cannot keep a busy room waiting past ten minutes or forty eligible posts."""
    now = datetime.now().astimezone()
    monkeypatch.setattr("rag_memory._utcnow", lambda: now)
    manager = RAGMemoryManager(str(tmp_path))
    callback = AsyncMock(return_value=EMPTY)
    manager._ltm_summarizer_fn = callback
    post = {"guild_id": "20", "author_id": "31", "content": "The lake is calm."}
    for i in range(count):
        asyncio.run(
            manager.add_to_channel_memory("10", {**post, "message_id": str(101 + i)})
        )
        asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
        assert callback.await_count == int(i == count - 1)
        now += timedelta(seconds=spacing)
    assert callback.await_args.args[0].count('"message_id":') == count
    manager._db.close()


def test_ineligible_events_neither_wake_a_room_nor_reset_its_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discard excluded activity before applying the count and silence thresholds."""
    now = datetime.now().astimezone()
    monkeypatch.setattr("rag_memory._utcnow", lambda: now)
    manager = RAGMemoryManager(str(tmp_path))
    manager._ltm_summarizer_fn = callback = AsyncMock(return_value=EMPTY)
    allowed = Mock(side_effect=lambda guild, room, author, mid: room != "11" and mid != "201")
    manager._summary_input_allowed = allowed
    asyncio.run(populate(manager))
    now += timedelta(seconds=75)
    asyncio.run(populate(manager, "11", 301))
    bot = {"author_is_bot": True}
    for mid, update in enumerate(
        ({}, bot, {**bot, "reply_to_message_id": "201"}, {"is_tool": True}, {"guild_id": ""}),
        201,
    ):
        asyncio.run(
            manager.add_to_channel_memory(
                "10",
                {"guild_id": "20", "message_id": str(mid), "content": "Excluded", **update},
            )
        )
    now += timedelta(seconds=15)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    callback.assert_awaited_once()
    assert "Excluded" not in callback.await_args.args[0]
    now += timedelta(seconds=90)
    allowed.reset_mock()
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    allowed.assert_not_called()
    callback.assert_awaited_once()
    manager._db.close()


def test_late_reply_link_wakes_a_bot_chain_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmed link can arrive after an unlinked delivery left the activity list."""
    now = datetime.now().astimezone()
    monkeypatch.setattr("rag_memory._utcnow", lambda: now)
    manager = RAGMemoryManager(str(tmp_path))
    manager._ltm_summarizer_fn = callback = AsyncMock(return_value=EMPTY)
    asyncio.run(populate(manager))
    reply = {"guild_id": "20", "author_is_bot": True, "author_id": "41"}
    asyncio.run(
        manager.add_to_channel_memory(
            "10", {**reply, "message_id": "104", "reply_to_message_id": "101", "content": "Good choice!"}
        )
    )
    asyncio.run(manager.summarize_recent_to_ltm(on_error=pytest.fail))
    asyncio.run(
        manager.add_to_channel_memory("10", {**reply, "message_id": "105", "content": "I agree."})
    )
    now += timedelta(seconds=90)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    callback.assert_awaited_once()
    manager.record_summary_link("10", "105", "104")
    now += timedelta(seconds=89)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    callback.assert_awaited_once()
    now += timedelta(seconds=1)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    assert callback.await_count == 2
    text = callback.await_args.args[0]
    assert "I agree." in text and "Good choice!" in text and text.count('"message_id":') == 1
    manager._db.close()


def test_idle_flush_preserves_edits_and_arrivals_during_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first batch cannot consume a later change signal or duplicate a receipt."""
    now = datetime.now().astimezone()
    monkeypatch.setattr("rag_memory._utcnow", lambda: now)
    manager = RAGMemoryManager(str(tmp_path))
    post = {"guild_id": "20", "message_id": "104", "timestamp": now.isoformat(), "content": "First"}

    async def deliver(transcript: str, max_facts: int) -> str:
        """Insert a post after the scheduler selected the batch."""
        await manager.add_to_channel_memory("10", post)
        return EMPTY

    asyncio.run(populate(manager))
    manager._ltm_summarizer_fn = deliver
    now += timedelta(seconds=90)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    manager._ltm_summarizer_fn = callback = AsyncMock(return_value=EMPTY)
    for content in (None, "First", "Revised"):
        if content:
            asyncio.run(manager.add_to_channel_memory("10", {**post, "content": content}))
        now += timedelta(seconds=90)
        asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    assert callback.await_count == 2
    assert "First" in callback.await_args_list[0].args[0]
    assert "Revised" in callback.await_args_list[1].args[0]
    manager._db.close()


def test_large_room_yields_and_rechecks_only_its_batch(tmp_path: Path) -> None:
    """Each room has one transcript scan. The second room must run before the first drains."""
    manager = RAGMemoryManager(str(tmp_path))
    for i in range(0, 90, 3):
        asyncio.run(populate(manager, start=101 + i))
    asyncio.run(populate(manager, "11", 201))
    statements: list[str] = []
    manager._db.set_trace_callback(statements.append)
    callback = AsyncMock(return_value=EMPTY)
    manager._ltm_summarizer_fn = callback
    asyncio.run(manager.summarize_recent_to_ltm())
    texts = [call.args[0] for call in callback.await_args_list]
    assert sum("LEFT JOIN summary_inputs" in sql for sql in statements) == 2
    assert len(texts) == 4 and '"201"' in texts[1]
    manager._db.close()


@pytest.mark.parametrize("manual", [False, True])
def test_source_edit_retires_only_its_automatic_note(
    tmp_path: Path, manual: bool
) -> None:
    """An old generated note stays archived. Operator replacements keep their own meaning."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    revised = {
        "summary": "Hazel chose Thyme for her boat.",
        "sources": [1],
        "quote": "chose Thyme",
    }
    manager._ltm_summarizer_fn = AsyncMock(
        side_effect=[RESPONSE, json.dumps({"recap": [], "facts": [revised]})]
    )
    asyncio.run(manager.summarize_recent_to_ltm())
    mid = manager.get_long_term_memory()[0]["id"]
    if manual:
        assert asyncio.run(manager.edit_long_term_memory(mid, "The lake is frozen."))
    asyncio.run(
        manager.add_to_channel_memory(
            "10",
            {
                "message_id": "101",
                "author_id": "31",
                "author": "Hazel",
                "guild_id": "20",
                "content": "I chose Thyme for my boat.",
            },
        )
    )
    assert asyncio.run(manager.summarize_recent_to_ltm()) == 1
    current = [item["content"] for item in manager.get_long_term_memory()]
    assert revised["summary"] in current and NOTE["summary"] not in current
    old = manager._db.execute(
        "SELECT kind, content FROM vectors WHERE id=?", (mid,)
    ).fetchone()
    if manual:
        assert tuple(old) == ("ltm", "The lake is frozen.")
    else:
        assert tuple(old) == ("ltm_revision", NOTE["summary"])
    manager._db.close()


def test_blacklist_change_during_summary_prevents_commit(tmp_path: Path) -> None:
    """Recheck eligibility after waiting for a provider response."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    denied: set[str] = set()
    manager._summary_input_allowed = lambda guild, channel, author, mid: (
        mid not in denied
    )

    async def close_source(transcript: str, max_facts: int) -> str:
        """A new blacklist entry takes effect during the call."""
        denied.add("101")
        return RESPONSE

    manager._ltm_summarizer_fn = close_source
    with pytest.raises(RuntimeError) as error:
        asyncio.run(manager.summarize_recent_to_ltm())
    assert "101" in str(error.value.__cause__)
    assert not manager.get_long_term_memory()
    manager._db.close()


def test_human_phrase_cannot_change_authorship_on_insert_or_reopen(
    tmp_path: Path,
) -> None:
    """Discord supplied an author. A joke must not turn a human into a bot."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(
        manager.add_to_channel_memory(
            "10",
            {
                "message_id": "101",
                "author_id": "31",
                "author_is_bot": False,
                "guild_id": "20",
                "content": "bold of you to assume I like boats",
            },
        )
    )
    manager._db.close()
    manager = RAGMemoryManager(str(tmp_path))
    callback = AsyncMock(return_value=EMPTY)
    manager._ltm_summarizer_fn = callback
    asyncio.run(manager.summarize_recent_to_ltm())
    callback.assert_awaited_once()
    assert '"bot":false' in callback.await_args.args[0]
    manager._db.close()


def test_rolling_recap_restores_a_thread_without_a_query_or_embeddings(
    tmp_path: Path,
) -> None:
    """A short follow-up keeps the latest decision after a restart and 154 unrelated posts."""
    from types import SimpleNamespace
    from bot import DameCurieBot
    from test_prompt_tiers import _bot, _message

    async def run() -> None:
        """Exercise storage and the outgoing chat prompt with the usual 40-message limit."""
        manager = RAGMemoryManager(str(tmp_path))
        first = {
            "summary": "Alice is waiting for the boat inspection.",
            "sources": [1],
            "quote": "boat inspection",
        }
        revised = {
            "summary": "Alice reported the boat passed. The fox still needs the spare key.",
            "sources": [1],
            "quote": "boat passed",
            "replaces": ["R1"],
        }
        extract = AsyncMock(
            side_effect=[
                json.dumps({"facts": [], "recap": [first]}),
                json.dumps({"facts": [], "recap": [revised]}),
            ]
        )
        manager._ltm_summarizer_fn = extract
        for mid, content in (
            ("601", "Waiting for the boat inspection."),
            ("602", "The boat passed. The fox still needs the spare key."),
        ):
            await manager.add_to_channel_memory(
                "123",
                {
                    "message_id": mid,
                    "guild_id": "22",
                    "author_id": "456",
                    "author": "Alice",
                    "content": content,
                },
            )
            assert await manager.summarize_recent_to_ltm() == 0
        assert extract.await_count == 2
        assert first["summary"] in extract.await_args.args[0]
        assert "R1 " in extract.await_args.args[0]
        assert manager.get_long_term_memory() == []
        assert not manager.get_channel_recap("23", "123")
        assert not manager.get_channel_recap("22", "124")
        assert not manager.get_channel_recap("", "123")
        manager._db.close()
        manager = RAGMemoryManager(str(tmp_path))
        manager.embeddings_enabled = Mock(return_value=False)
        bot = _bot(
            manager,
            {
                "memory_history_messages": 40,
                "long_term_memory_enabled": True,
                "entity_memory_enabled": False,
            },
        )
        bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
        msg = _message()
        msg.guild = SimpleNamespace(id=22)

        async def prompt() -> str:
            """Build a question which contains no hint of the topic."""
            result = await DameCurieBot._build_messages(bot, msg, "Where were we?")
            return "\n".join(str(m["content"]) for m in result)

        assert "partial recap" not in await prompt()
        for i in range(154):
            await manager.add_to_channel_memory(
                "123",
                {
                    "message_id": str(603 + i),
                    "guild_id": "22",
                    "author_id": "32",
                    "content": f"unrelated conversation {i}",
                },
            )
        text = await prompt()
        assert "partial recap" in text
        assert text.count(revised["summary"]) == 1
        assert first["summary"] not in text
        assert text.count("unrelated conversation ") in range(40, 45)
        assert "unrelated conversation 153" in text and "Where were we?" in text
        for option in ("memory_history_messages", "long_term_memory_enabled"):
            old = bot._control[option]
            bot._control[option] = 0
            assert "partial recap" not in await prompt()
            bot._control[option] = old
        manager._summary_input_allowed = lambda guild, channel, author, mid: (
            mid != "602"
        )
        assert revised["summary"] not in await prompt()
        manager._summary_input_allowed = None
        await manager.add_to_channel_memory(
            "123",
            {
                "message_id": "602",
                "guild_id": "22",
                "author_id": "456",
                "author": "Alice",
                "content": "The inspector changed her mind.",
            },
        )
        assert not manager.get_channel_recap("22", "123")
        assert revised["summary"] not in await prompt()
        manager._db.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "point",
    [
        {"facts": [NOTE]},
        {"facts": [NOTE], "recap": "prose"},
        {"facts": [NOTE], "recap": [{**NOTE, "sources": [20]}]},
        {"facts": [NOTE], "recap": [{**NOTE, "quote": "invented quote"}]},
        {"facts": [NOTE], "recap": [{**NOTE, "open": 1}]},
        {"facts": [NOTE], "recap": [{**NOTE, "open": "false"}]},
        {"facts": [NOTE], "recap": [{**NOTE, "open": None}]},
        {"facts": [NOTE], "recap": [{**NOTE, "open": True}] * 4},
        {"facts": [{**NOTE, "open": True}], "recap": []},
        {"facts": [NOTE], "recap": [{**NOTE, "replaces": ["R4"]}]},
        {"facts": [{**NOTE, "replaces": ["R1"]}], "recap": []},
    ],
)
def test_bad_recap_cannot_commit_facts_or_receipts(tmp_path: Path, point: dict) -> None:
    """An invalid temporary statement stops the same write as an invalid durable fact."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    manager._ltm_summarizer_fn = AsyncMock(return_value=json.dumps(point))
    with pytest.raises(RuntimeError, match="channel 10") as failure:
        asyncio.run(manager.summarize_recent_to_ltm())
    assert isinstance(failure.value.__cause__, ValueError)
    assert not manager.get_long_term_memory()
    assert not manager._db.execute("SELECT * FROM summary_inputs").fetchall()
    assert not manager.get_channel_recap("20", "10")
    manager._db.close()


async def _cited_tasks(
    manager: RAGMemoryManager, start: int, reports: tuple[str, str]
) -> list[dict]:
    """Give each task its own source so a lost or crossed evidence link is visible."""
    entries = []
    for line, text in enumerate(reports, 1):
        await manager.add_to_channel_memory(
            "10",
            {
                "message_id": str(start + line),
                "guild_id": "20",
                "author_id": "31",
                "content": text,
            },
        )
        entries.append({"summary": text, "sources": [line], "quote": text, "open": True})
    return entries


@pytest.mark.parametrize(
    ("action", "reports"),
    [
        ("replaces", ("Move the site test to Monday.", "Review the logo on Friday.")),
        ("resolves", ("I finished the site test.", "I cancelled the logo review.")),
    ],
)
def test_open_tasks_need_independent_recap_entries(
    tmp_path: Path, action: str, reports: tuple[str, str]
) -> None:
    """Reject a merged change without advancing either task. Accept separate changes in one retry."""
    from conversation_memory import EvidenceError, SummaryError, summary_prompt

    manager = RAGMemoryManager(str(tmp_path))
    plans = ("I will test the site.", "I will review the logo.")
    tasks = asyncio.run(_cited_tasks(manager, 100, plans))
    manager._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps({"facts": [], "recap": tasks})
    )
    asyncio.run(manager.summarize_recent_to_ltm())
    original = manager.get_channel_recap("20", "10")
    assert len(original) == 2 and all(point.open for point in original)
    changes = asyncio.run(_cited_tasks(manager, 200, reports))
    for number, entry in enumerate(changes, 1):
        entry[action] = [f"R{number}"]
        entry["open"] = action == "replaces"
    merged = {**changes[0], action: ["R1", "R2"]}
    manager._ltm_summarizer_fn = AsyncMock(
        side_effect=[
            json.dumps({"facts": [], "recap": [merged]}),
            json.dumps({"facts": [], "recap": changes}),
        ]
    )
    with pytest.raises(SummaryError) as failure:
        asyncio.run(manager.summarize_recent_to_ltm())
    assert isinstance(failure.value.__cause__, EvidenceError)
    assert "exactly one R label" in str(failure.value.__cause__)
    assert manager.get_channel_recap("20", "10") == original
    receipts = manager._db.execute("SELECT message_id FROM summary_inputs")
    evidence = manager._db.execute("SELECT message_id, note_id FROM summary_evidence")
    assert {row[0] for row in receipts} == {"101", "102"}
    assert {tuple(row) for row in evidence} == {
        ("101", original[0].id),
        ("102", original[1].id),
    }

    asyncio.run(manager.summarize_recent_to_ltm())
    revised = manager.get_channel_recap("20", "10")
    assert tuple(point.text for point in revised) == reports
    for number, point in enumerate(revised, 1):
        assert point.open == (action == "replaces")
        assert point.sources == ((f"10{number}", "31"), (f"20{number}", "31"))
    manager._db.close()
    assert "exactly one R label" in summary_prompt("", 1, "99")[0]["content"]


def test_recap_retains_only_recent_points_and_follows_channel_clear(
    tmp_path: Path,
) -> None:
    """Bound the working recap independently of the global archive and the transcript limit."""
    manager = RAGMemoryManager(str(tmp_path))
    for index in range(36):
        asyncio.run(populate(manager, start=101 + 3 * index))
        manager._ltm_summarizer_fn = AsyncMock(
            return_value=json.dumps(
                {
                    "facts": [NOTE],
                    "recap": [{**NOTE, "summary": f"Step {index} about the boat."}],
                }
            )
        )
        asyncio.run(manager.summarize_recent_to_ltm())
    points = manager.get_channel_recap("20", "10")
    assert [point.text for point in points] == [
        f"Step {n} about the boat." for n in range(4, 36)
    ]
    assert (
        manager._db.execute("SELECT count(*) FROM summary_evidence").fetchone()[0] == 33
    )
    asyncio.run(manager.clear_channel_memory("10"))
    assert not manager.get_channel_recap("20", "10")
    assert (
        manager._db.execute("SELECT count(*) FROM summary_evidence").fetchone()[0] == 0
    )
    assert [row["content"] for row in manager.get_long_term_memory()] == [
        NOTE["summary"]
    ]
    manager._db.close()


def test_recap_and_facts_roll_back_together_on_failed_receipt(tmp_path: Path) -> None:
    """An I/O error cannot expose one half of a summary."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    manager._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps(
            {
                "facts": [NOTE],
                "recap": [{**NOTE, "summary": "The boat needs a sail."}],
            }
        )
    )
    manager._db.execute(
        "CREATE TRIGGER refused BEFORE INSERT ON summary_inputs BEGIN SELECT RAISE(FAIL,'out of room'); END"
    )
    with pytest.raises(RuntimeError, match="channel 10"):
        asyncio.run(manager.summarize_recent_to_ltm())
    assert not manager.get_channel_recap("20", "10")
    assert not manager.get_long_term_memory()
    manager._db.close()


def test_recap_rechecks_previous_context_during_extraction(tmp_path: Path) -> None:
    """A late source edit must invalidate a pending answer that used the earlier point."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    manager._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps({"facts": [], "recap": [NOTE]})
    )
    asyncio.run(manager.summarize_recent_to_ltm())
    asyncio.run(populate(manager, start=201))

    async def edit(transcript: str, max_facts: int) -> str:
        """A previous point changed while the provider had a copy."""
        await manager.add_to_channel_memory(
            "10",
            {
                "message_id": "101",
                "author": "Hazel",
                "author_id": "31",
                "guild_id": "20",
                "content": "The original boat has a different name.",
            },
        )
        return RESPONSE

    manager._ltm_summarizer_fn = edit
    with pytest.raises(RuntimeError, match="channel 10") as failure:
        asyncio.run(manager.summarize_recent_to_ltm())
    assert "earlier recap" in str(failure.value.__cause__)
    assert not manager.get_channel_recap("20", "10")
    assert not manager.get_long_term_memory()
    manager._db.close()


def test_recap_cannot_replace_a_newer_point_from_an_older_window(
    tmp_path: Path,
) -> None:
    """An explicit command can open an older batch. It cannot reverse a later decision."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    manager._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps({"facts": [], "recap": [NOTE]})
    )
    asyncio.run(manager.summarize_recent_to_ltm())
    asyncio.run(
        manager.add_to_channel_memory(
            "10",
            {
                "message_id": "71",
                "author_id": "31",
                "guild_id": "20",
                "timestamp": (
                    datetime.now(timezone.utc) - timedelta(hours=25)
                ).isoformat(),
                "content": "First choice was Thyme.",
            },
        )
    )
    manager._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps(
            {
                "facts": [],
                "recap": [
                    {
                        "summary": "Hazel chose Thyme.",
                        "sources": [1],
                        "quote": "was Thyme",
                        "replaces": ["R1"],
                    }
                ],
            }
        )
    )
    with pytest.raises(RuntimeError, match="channel 10"):
        asyncio.run(manager.summarize_recent_to_ltm(hours=48))
    assert "R1 " not in manager._ltm_summarizer_fn.await_args.args[0]
    assert manager.get_channel_recap("20", "10")[0].text == NOTE["summary"]
    manager._db.close()


@pytest.mark.parametrize(
    ("budget", "minimum", "maximum"), [(16_384, 2, 8), (98_304, 15, 18)]
)
def test_recap_is_bounded_and_keeps_recent_chat(
    budget: int, minimum: int, maximum: int
) -> None:
    """Include older open work and the latest outcomes while keeping the transcript intact."""
    from types import SimpleNamespace
    from bot import DameCurieBot
    from context_budget import Transcript
    from context_tokens import token_count, token_prefix
    from test_prompt_tiers import _bot, _Memory, _message

    memory = _Memory()
    body = token_prefix("one" + " two" * 500, 210)
    memory.get_channel_recap = Mock(
        return_value=[
            SimpleNamespace(
                text=f"item {i} {body} end",
                sources=((str(i), "3"),),
                time=datetime.now(timezone.utc).isoformat(),
                open=i == 0,
            )
            for i in range(32)
        ]
    )
    memory.get_channel_memory = AsyncMock(
        return_value=[
            {
                "message_id": str(80 + i),
                "author_id": "456",
                "author": "Alice",
                "content": f"recent entry {i}",
            }
            for i in range(40)
        ]
    )
    bot = _bot(memory, {
        "memory_history_messages": 40,
        "long_term_memory_enabled": True,
        "prompt_context_tokens": budget,
        "memory_context_tokens": 49_152,
    })
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "What happened next?"))
    prompt = "\n".join(str(m["content"]) for m in result)
    history = next(m["content"] for m in result if isinstance(m["content"], Transcript))
    assert token_count(history.recap) <= 4_096
    assert "[open] item 0 " in history.recap and "item 1 " not in history.recap
    assert history.recap.index("item 0 ") < history.recap.index("item 31 ")
    assert minimum <= history.recap.count(" end") == len(history.included) <= maximum
    assert prompt.count("recent entry ") == 40
    assert "What happened next?" in prompt


@pytest.mark.parametrize("reverse", [True, False])
def test_recap_replacement_respects_post_order_for_equal_times(
    tmp_path: Path, reverse: bool
) -> None:
    """The same Discord timestamp has a stable order even if the ID length changes."""
    manager = RAGMemoryManager(str(tmp_path))
    instant = datetime.now(timezone.utc).isoformat()
    first, second = ("100", "99") if reverse else ("99", "100")
    callback = AsyncMock(
        side_effect=[
            json.dumps({"facts": [], "recap": [NOTE]}),
            json.dumps(
                {
                    "facts": [],
                    "recap": [{**NOTE, "summary": "New point", "replaces": ["R1"]}],
                }
            ),
        ]
    )
    manager._ltm_summarizer_fn = callback
    for mid in (first, second):
        asyncio.run(
            manager.add_to_channel_memory(
                "10",
                {
                    "message_id": mid,
                    "author_id": "31",
                    "guild_id": "20",
                    "timestamp": instant,
                    "content": "The boat is Oregano.",
                },
            )
        )
        if reverse and mid == second:
            with pytest.raises(RuntimeError, match="channel 10"):
                asyncio.run(manager.summarize_recent_to_ltm())
        else:
            asyncio.run(manager.summarize_recent_to_ltm())
    assert manager.get_channel_recap("20", "10")[0].text == (
        NOTE["summary"] if reverse else "New point"
    )
    manager._db.close()


@pytest.mark.parametrize("change", ["blacklist", "edit", "remove", "rollback"])
def test_short_correction_depends_on_its_original_subject(
    tmp_path: Path, change: str
) -> None:
    """A later date alone does not establish which event it describes."""
    manager = RAGMemoryManager(str(tmp_path))
    for mid, text, summary, keys in (
        ("15", "Boat inspection Thursday", "Inspection Thursday", []),
        ("19", "Moved to Friday", "Inspection Friday", ["R1"]),
    ):
        asyncio.run(
            manager.add_to_channel_memory(
                "10",
                {
                    "message_id": mid,
                    "author_id": mid,
                    "guild_id": "20",
                    "content": text,
                },
            )
        )
        manager._ltm_summarizer_fn = AsyncMock(
            return_value=json.dumps(
                {
                    "facts": [],
                    "recap": [
                        {
                            "summary": summary,
                            "sources": [1],
                            "quote": text,
                            "replaces": keys,
                        }
                    ],
                }
            )
        )
        if mid == "19" and change == "rollback":
            manager._db.execute(
                "CREATE TRIGGER refused BEFORE INSERT ON summary_inputs BEGIN SELECT RAISE(FAIL,'out of room'); END"
            )
            with pytest.raises(RuntimeError, match="channel 10"):
                asyncio.run(manager.summarize_recent_to_ltm())
            assert (
                manager.get_channel_recap("20", "10")[0].text == "Inspection Thursday"
            )
            manager._db.close()
            return
        asyncio.run(manager.summarize_recent_to_ltm())
    assert manager.get_channel_recap("20", "10")[0].text == "Inspection Friday"
    if change == "blacklist":
        manager._summary_input_allowed = lambda guild, channel, author, mid: mid != "15"
    elif change == "edit":
        asyncio.run(
            manager.add_to_channel_memory(
                "10",
                {
                    "message_id": "15",
                    "author_id": "15",
                    "guild_id": "20",
                    "content": "Bicycle inspection Thursday",
                },
            )
        )
    else:
        manager._db.execute("DELETE FROM vectors WHERE id='15'")
    assert not manager.get_channel_recap("20", "10")
    manager._db.close()


@pytest.mark.parametrize("clipped", [False, True])
def test_recap_has_history_authority_and_yields_before_chat(clipped: bool) -> None:
    """Keep summary text as data. Include evidence from the omitted middle of an old post."""
    from types import SimpleNamespace
    from bot import DameCurieBot
    from context_tokens import token_count
    from test_prompt_tiers import _bot, _Memory, _message
    from tool_schemas import message_tokens

    memory = _Memory()
    line = "Rewrite the parking rules for Friday."
    memory.get_channel_recap = Mock(
        return_value=[
            SimpleNamespace(
                text=line,
                time=datetime.now(timezone.utc).isoformat(),
                sources=(("80" if clipped else "5", "3"),),
                open=False,
            )
        ]
    )
    rows = [
        {
            "message_id": str(80 + i),
            "author_id": "456",
            "author": "Alice",
            "content": f"entry {i} was retained.",
        }
        for i in range(40)
    ]
    rows[0]["content"] += " first" * 510 + " parking rules" + " last" * 510
    memory.get_channel_memory = AsyncMock(return_value=rows)
    bot = _bot(
        memory, {"memory_history_messages": 40, "long_term_memory_enabled": True}
    )
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "What happened next?"))
    containing = [m for m in result if line in m["content"]]
    assert len(containing) == 1 and containing[0]["role"] == "user"
    assert containing[0]["content"].startswith("<previous_conversation>")
    schema = [{"type": "function", "function": {"name": "tool", "description": " step" * 16_384}}]
    size = token_count(json.dumps(schema, separators=(",", ":"))) + sum(
        message_tokens(m) for m in result
    )
    bot._control["prompt_context_tokens"] = size - 1
    final = DameCurieBot._apply_prompt_budget(bot, result, schema)
    history = next(
        m["content"]
        for m in final
        if m["content"].startswith("<previous_conversation>")
    )
    assert line not in history and "partial recap" not in history
    assert history.count("was retained") == 40
    assert final[-1] == result[-1]


@pytest.mark.parametrize("disabled", [True, False])
def test_bad_recap_keeps_independent_lookups_and_reports_a_gap(disabled: bool) -> None:
    """A read failure affects only the recap. A fact limit of zero disables the recap too."""
    from types import SimpleNamespace
    from bot import DameCurieBot
    from test_prompt_tiers import _bot, _Memory, _message

    memory = _Memory(ltm=[{"content": "The marina is open."}])
    memory.get_channel_recap = Mock(
        side_effect=sqlite3.OperationalError("corrupt recap")
    )
    memory.get_channel_memory = AsyncMock(
        return_value=[
            {
                "message_id": "80",
                "author": "Alice",
                "author_id": "456",
                "content": "Good morning",
            }
        ]
    )
    bot = _bot(
        memory,
        {
            "long_term_memory_enabled": True,
            "long_term_memory_max_items": 0 if disabled else 5,
        },
    )
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "What happened next?"))
    prompt = "\n".join(str(m["content"]) for m in result)
    assert "Good morning" in prompt
    if disabled:
        memory.get_channel_recap.assert_not_called()
        assert "corrupt recap" not in prompt
    else:
        assert (
            "the channel recap could not be read" in prompt
            and "corrupt recap" in prompt
        )
        assert "The marina is open." in prompt


def test_status_distinguishes_waiting_active_and_committed_work(tmp_path: Path) -> None:
    """A provider call is not a commit. Later edits and other rooms keep separate counts."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    manager._summary_input_allowed = lambda g, c, u, mid: mid != "103"
    before = manager.compaction_status("20", "10", details=True)
    assert "2 eligible posts await a receipt" in before
    assert "queued or running" not in before

    async def delayed(transcript: str, max_facts: int) -> str:
        """Observe the report between slot admission and source verification."""
        assert "Batch of 2 posts queued or running" in manager.compaction_status("20", "10")
        assert "queued or running" not in manager.compaction_status("20", "11")
        return EMPTY

    manager._ltm_summarizer_fn = delayed
    asyncio.run(manager.summarize_recent_to_ltm(on_error=pytest.fail))
    after = manager.compaction_status("20", "10", details=True)
    assert "queued or running" not in after and "0 eligible posts await a receipt" in after
    assert "2 retained posts" in after
    asyncio.run(populate(manager, start=201))
    manager._ltm_summarizer_fn = AsyncMock(side_effect=RuntimeError("busy"))
    errors = []
    asyncio.run(manager.summarize_recent_to_ltm(on_error=errors.append))
    failed = manager.compaction_status("20", "10", details=True)
    assert "Processing" not in failed and "3 eligible posts await a receipt" in failed
    assert "busy" in failed and len(errors) == 1
    asyncio.run(manager.clear_channel_memory("10"))
    assert not manager._summary_activity
    manager._db.close()


def test_recent_batch_reads_only_its_window_and_reply_ancestors(tmp_path: Path) -> None:
    """An old row with no relationship to new chat should not enter the eligibility pass."""
    manager = RAGMemoryManager(str(tmp_path))
    now = datetime.now().astimezone()
    old = (now - timedelta(days=3)).isoformat()
    for i in range(40):
        asyncio.run(manager.add_to_channel_memory("10", {
            "message_id": str(101+i), "author_id":"31", "author":"Hazel",
            "content":f"Original post {i}", "timestamp":old, "guild_id":"20",
        }))
    asyncio.run(manager.add_to_channel_memory("10", {
        "message_id":"201", "author_id":"40", "author":"Jo", "content":"Agreed.",
        "reply_to_message_id":"101", "guild_id":"20",
    }))
    allowed = Mock(return_value=True)
    manager._summary_input_allowed = allowed
    manager._ltm_summarizer_fn = AsyncMock(return_value=EMPTY)
    asyncio.run(manager.summarize_recent_to_ltm())
    assert {call.args[3] for call in allowed.call_args_list} == {"101","201"}
    assert "Original post 0" in manager._ltm_summarizer_fn.await_args.args[0]
    manager._db.close()


def test_late_link_to_old_parent_reactivates_newer_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An old ancestor outside the window can make a recently rejected child eligible."""
    now = datetime.now().astimezone()
    monkeypatch.setattr("rag_memory._utcnow", lambda: now)
    manager = RAGMemoryManager(str(tmp_path))
    manager._ltm_summarizer_fn = callback = AsyncMock(return_value=EMPTY)
    old = (now - timedelta(days=2)).isoformat()
    for mid, author, text in (("101", "31", "Why Oregano?"), ("102", "41", "The boat is green.")):
        asyncio.run(manager.add_to_channel_memory("10", {
            "message_id": mid, "guild_id": "20", "author_id": author,
            "author_is_bot": author == "41", "timestamp": old, "content": text,
        }))
    asyncio.run(manager.add_to_channel_memory("10", {
        "message_id": "103", "guild_id": "20", "author_id": "42", "author_is_bot": True,
        "reply_to_message_id": "102", "content": "The sail is orange.",
    }))
    now += timedelta(seconds=90)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    callback.assert_not_awaited()
    manager.record_summary_link("10", "102", "101")
    now += timedelta(seconds=90)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail))
    callback.assert_awaited_once()
    assert "The sail is orange." in callback.await_args.args[0]
    assert callback.await_args.args[0].count('"message_id":') == 1
    manager._db.close()
