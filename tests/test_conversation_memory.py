"""Exercise conversation compaction with temporary databases and synthetic messages."""

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from rag_memory import RAGMemoryManager

EMPTY = '{"facts":[]}'
NOTE = {
    "summary": "Hazel chose Oregano for her boat.",
    "sources": [1],
    "quote": "Oregano",
}
RESPONSE = json.dumps({"facts": [NOTE]})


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
    result = json.dumps({"facts": [{**NOTE, "sources": [5, 1, 3]}]})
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
        '{"facts":"a string"}',
        '{"facts":["I prefer Python"]}',
        json.dumps({"facts": [NOTE, {**NOTE, "sources": [2], "quote": "Oregano"}]}),
        json.dumps({"facts": [NOTE, {**NOTE, "sources": [4]}]}),
        json.dumps({"facts": [{**NOTE, "sources": [True]}]}),
        json.dumps({"facts": [{**NOTE, "quote": ""}]}),
        json.dumps({"facts": [{**NOTE, "quote": "a"}]}),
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
    """Neither the old 500 message limit nor a 12000 character cut can drop the tail."""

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
        assert all(len(t) <= 12000 for t in texts)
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
        side_effect=[RESPONSE, json.dumps({"facts": [revised]})]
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
