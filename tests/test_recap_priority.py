"""Verify room continuity across upgrades, closures and high message volume."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from rag_memory import RAGMemoryManager
from test_conversation_memory import NOTE, populate


def test_existing_room_survives_priority_migration(tmp_path: Path) -> None:
    """Reopen an older database twice without discarding evidence or reprocessing posts."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    manager._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps({"facts": [], "recap": [NOTE]})
    )
    asyncio.run(manager.summarize_recent_to_ltm())
    (original,) = manager.get_channel_recap("20", "10")
    # Recreate the previous schema around real receipts and their evidence.
    manager._db.execute("ALTER TABLE channel_recaps DROP COLUMN is_open")
    manager._db.close()
    for _ in range(2):
        manager = RAGMemoryManager(str(tmp_path))
        callback = AsyncMock()
        manager._ltm_summarizer_fn = callback
        assert asyncio.run(manager.summarize_recent_to_ltm()) == 0
        callback.assert_not_awaited()
        (point,) = manager.get_channel_recap("20", "10")
        assert point == original and point.open is False
        assert point.sources == (("101", "31"),)
        assert (
            manager._db.execute("SELECT note_id FROM summary_evidence").fetchone()[0]
            == point.id
        )
        manager._db.close()


@pytest.mark.parametrize(
    ("open_count", "retained"),
    [(1, [0, *range(13, 44)]), (32, [*range(8, 32), *range(36, 44)])],
)
def test_open_work_and_recent_outcomes_survive_room_pressure(
    tmp_path: Path, open_count: int, retained: list[int]
) -> None:
    """Protect unfinished work and preserve the latest updates even when older tasks fill the room."""
    manager = RAGMemoryManager(str(tmp_path))
    for index in range(44):
        asyncio.run(populate(manager, start=101 + 3 * index))
        point = {**NOTE, "summary": f"Update {index}", "open": index < open_count}
        manager._ltm_summarizer_fn = AsyncMock(
            return_value=json.dumps({"facts": [], "recap": [point]})
        )
        asyncio.run(manager.summarize_recent_to_ltm())
    points = manager.get_channel_recap("20", "10")
    assert [point.text for point in points] == [f"Update {i}" for i in retained]
    assert [point.open for point in points] == [i < open_count for i in retained]
    links = manager._db.execute("SELECT note_id FROM summary_evidence").fetchall()
    assert {row[0] for row in links} == {point.id for point in points}
    manager._db.close()


def test_resolution_replaces_only_the_named_open_point(tmp_path: Path) -> None:
    """The next batch can close one commitment after a restart without closing its neighbour."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    first = {**NOTE, "summary": "Check the name Oregano.", "open": True}
    second = {
        "summary": "Check the weather.",
        "sources": [2],
        "quote": "weather",
        "open": True,
    }
    manager._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps({"facts": [], "recap": [first, second]})
    )
    asyncio.run(manager.summarize_recent_to_ltm())
    manager._db.close()
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager, start=201))
    outcome = {**NOTE, "resolves": ["R1"], "open": False}
    callback = AsyncMock(return_value=json.dumps({"facts": [], "recap": [outcome]}))
    manager._ltm_summarizer_fn = callback
    asyncio.run(manager.summarize_recent_to_ltm())
    label, earlier = callback.await_args.args[0].splitlines()[0].split(" ", 1)
    assert label == "R1" and json.loads(earlier)["open"] is True
    pending, closed = manager.get_channel_recap("20", "10")
    assert pending.text == second["summary"] and pending.open
    assert closed.text == outcome["summary"] and not closed.open
    assert closed.sources == (("101", "31"), ("201", "31"))
    manager._db.execute("DELETE FROM vectors WHERE id='101'")
    assert manager.get_channel_recap("20", "10") == [pending]
    manager._db.close()


@pytest.mark.parametrize(("section", "limit"), [("facts", 128), ("recap", 256)])
def test_summary_limits_follow_the_stored_tokens(
    tmp_path: Path, section: str, limit: int
) -> None:
    """A complete entry fits at its token limit. One extra token stops the entire write."""
    from context_tokens import token_count, token_prefix
    from conversation_memory import summary_prompt

    text = "one" + " two" * 500
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    system = summary_prompt("", 1, "99")[0]["content"]
    assert f"{limit} tokens" in system and '"open":true' in system
    for count in (limit + 1, limit):
        body = token_prefix(text, count)
        assert token_count(body) == count
        result = {"facts": [], "recap": []}
        result[section].append({**NOTE, "summary": body})
        manager._ltm_summarizer_fn = AsyncMock(return_value=json.dumps(result))
        if count > limit:
            with pytest.raises(RuntimeError, match="channel 10") as failure:
                asyncio.run(manager.summarize_recent_to_ltm())
            assert f"{limit} tokens" in str(failure.value.__cause__)
            assert (
                manager._db.execute("SELECT count(*) FROM summary_inputs").fetchone()[0]
                == 0
            )
        else:
            asyncio.run(manager.summarize_recent_to_ltm())
            if section == "recap":
                assert manager.get_channel_recap("20", "10")[0].text == body
            else:
                assert manager.get_long_term_memory()[0]["content"] == body
    manager._db.close()


def test_batch_uses_numbered_json_and_bounds_parent_preview(tmp_path: Path) -> None:
    """Fit complete posts by tokens and send the earlier parent only after a batch boundary."""
    from context_tokens import token_count, token_prefix
    from conversation_memory import BATCH_TOKENS, PARENT_TOKENS, batches, pending_posts

    manager = RAGMemoryManager(str(tmp_path))
    compact = " orange" * 950
    dense = token_prefix("🦑雷" * 2_500, 2_600)
    oversized = "🦑" * 5_000
    for mid, text in enumerate((compact, compact, dense, dense, oversized), 101):
        asyncio.run(
            manager.add_to_channel_memory(
                "10",
                {
                    "message_id": str(mid),
                    "author_id": "31",
                    "author": "Ash",
                    "guild_id": "20",
                    "content": text,
                    "reply_to_message_id": str(mid - 1) if mid in (102, 104) else "",
                },
            )
        )
    posts = pending_posts(manager._db, "20", "10", "")
    packed = list(batches(posts))
    assert [len(batch) for batch, _ in packed] == [2, 1, 1, 1]
    assert all(token_count(body) <= BATCH_TOKENS for _, body in packed[:-1])
    assert len(packed[0][1]) > 12_000 and "earlier_reply_context" not in packed[0][1]
    reply = json.loads(packed[2][1].split(" ", 1)[1])
    assert reply["earlier_reply_context"] == token_prefix(
        f"Ash: {dense}", PARENT_TOKENS
    )
    assert reply["text"] == dense
    assert token_count(packed[-1][1]) > BATCH_TOKENS
    assert json.loads(packed[-1][1].split(" ", 1)[1])["text"] == oversized
    manager._db.close()


@pytest.mark.parametrize(
    "change",
    [
        {"replaces": ["R1"]},
        {"replaces": ["R1"], "open": False},
        {"resolves": ["R1"]},
        {"resolves": ["R1"], "open": True},
        {"resolves": ["R2"], "open": False},
        {"resolves": ["R1", "R1"], "open": False},
    ],
)
def test_a_correction_cannot_silently_close_work(tmp_path: Path, change: dict) -> None:
    """No receipt or unrelated fact may advance on an ambiguous state change."""
    from conversation_memory import EvidenceError, SummaryError

    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    first = {**NOTE, "summary": "Check the name Oregano.", "open": True}
    second = {"summary": "Fine weather.", "sources": [2], "quote": "weather"}
    manager._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps({"facts": [], "recap": [first, second]})
    )
    asyncio.run(manager.summarize_recent_to_ltm())
    original = manager.get_channel_recap("20", "10")
    asyncio.run(populate(manager, start=201))
    manager._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps({"facts": [NOTE], "recap": [{**NOTE, **change}]})
    )
    with pytest.raises(SummaryError) as error:
        asyncio.run(manager.summarize_recent_to_ltm())
    assert isinstance(error.value.__cause__, EvidenceError)
    assert manager.get_channel_recap("20", "10") == original
    assert not manager.get_long_term_memory()
    assert manager._db.execute("SELECT COUNT(*) FROM summary_inputs").fetchone()[0] == 3
    manager._db.close()


def test_rescheduled_work_survives_until_cited_completion(tmp_path: Path) -> None:
    """Check all three source links after scheduling, a date change and actual delivery."""
    manager = RAGMemoryManager(str(tmp_path))
    for mid, text, action in (
        ("401", "I will test the site on Friday.", {"open": True}),
        ("402", "Move the site test to Monday.", {"open": True, "replaces": ["R1"]}),
        ("403", "I finished the site test today.", {"open": False, "resolves": ["R1"]}),
    ):
        asyncio.run(
            manager.add_to_channel_memory(
                "10",
                {
                    "message_id": mid,
                    "guild_id": "20",
                    "author_id": "31",
                    "author": "Ash",
                    "content": text,
                },
            )
        )
        note = {"summary": text, "sources": [1], "quote": text, **action}
        manager._ltm_summarizer_fn = AsyncMock(
            return_value=json.dumps({"facts": [], "recap": [note]})
        )
        asyncio.run(manager.summarize_recent_to_ltm())
        (point,) = manager.get_channel_recap("20", "10")
        assert point.text == text and point.open == action["open"]
        assert point.sources == tuple((str(i), "31") for i in range(401, int(mid) + 1))
    manager._db.close()
