"""An explicit correction can retire one earlier automatic fact with evidence."""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from conversation_memory import Note, SummaryError, earlier_facts, fact_hold_reason, pending_posts
from rag_memory import RAGMemoryManager
from test_conversation_memory import NOTE, RESPONSE, populate
from test_prompt_tiers import _bot, _prompt

CHANGE = {
    "summary": "Hazel renamed her boat to Parsley.",
    "sources": [1],
    "quote": "Parsley",
    "replaces": ["F1"],
}
CORRECTION = json.dumps({"recap": [], "facts": [CHANGE]})


@pytest.fixture()
def history(tmp_path: Path) -> Iterator[RAGMemoryManager]:
    """Start with an automatic note that cites a stored human post."""
    memory = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(memory))
    memory._ltm_summarizer_fn = AsyncMock(return_value=RESPONSE)
    assert asyncio.run(memory.summarize_recent_to_ltm()) == 1
    memory._ltm_summarizer_fn = AsyncMock(return_value=CORRECTION)
    yield memory
    memory._db.close()


def send(memory: RAGMemoryManager, channel: str = "10", **fields: object) -> None:
    """Add a later post that can carry a correction."""
    row = {
        "message_id": "201",
        "guild_id": "20",
        "author": "Hazel",
        "author_id": "31",
        "content": "My boat is Parsley now.",
        **fields,
    }
    asyncio.run(memory.add_to_channel_memory(channel, row))


def test_correction_lookup_does_not_pair_every_post_with_every_fact(
    history: RAGMemoryManager,
) -> None:
    """Keep the one cited fact. Count SQLite instructions independently of machine speed."""
    send(history)
    db = history._db
    batch = pending_posts(db, "20", "10", "")
    with db:
        db.execute("BEGIN")
        db.executemany(
            "INSERT INTO vectors (id,kind,channel_id,guild_id,content,timestamp,created_at) "
            "SELECT ?,kind,channel_id,guild_id,content,timestamp,created_at FROM vectors WHERE id='101'",
            ((f"post-{i}",) for i in range(500)),
        )
        db.executemany(
            "INSERT INTO vectors (id,kind,scope,content,timestamp,created_at) "
            "VALUES (?,'ltm','global','Unlinked','',0)",
            ((f"fact-{i}",) for i in range(1000)),
        )

    # Even one instruction per unrelated pair would need 500,000 steps.
    ticks: list[None] = []
    db.set_progress_handler(lambda: ticks.append(None) or 0, 1000)
    try:
        facts = earlier_facts(db, "20", "10", batch, None)
    finally:
        db.set_progress_handler(None, 0)
    assert [fact.text for fact in facts] == [NOTE["summary"]]
    assert len(ticks) < 100


def test_hold_check_skips_unrelated_revisions(history: RAGMemoryManager) -> None:
    """Archive growth must not slow every background fact check."""
    send(history)
    db = history._db
    batch = pending_posts(db, "20", "10", "")
    note = Note(CHANGE["summary"], tuple(batch), (), CHANGE["quote"])
    with db:
        db.execute("BEGIN")
        db.executemany(
            "INSERT INTO vectors (id,kind,content,timestamp,created_at) "
            "VALUES (?,'ltm_revision',?,'',0)",
            ((f"old-{i}", f"Unrelated revision {i}",) for i in range(2000)),
        )

    ticks: list[None] = []
    db.set_progress_handler(lambda: ticks.append(None) or 0, 100)
    try:
        assert fact_hold_reason(db, note, "99") == ""
    finally:
        db.set_progress_handler(None, 0)
    assert len(ticks) < 10


@pytest.mark.parametrize("reply", [True, False])
def test_correction_keeps_original_evidence(
    history: RAGMemoryManager, reply: bool
) -> None:
    """Find both direct replies and independently stated changes in the same room."""
    old = history.get_long_term_memory()[0]["id"]
    if reply:
        send(history, content="Actually Parsley.", reply_to_message_id="101")
    else:
        send(history)
    assert asyncio.run(history.summarize_recent_to_ltm()) == 1
    payload = history._ltm_summarizer_fn.await_args.args[0]
    assert payload.startswith("F1 ")
    assert json.loads(payload.splitlines()[0][3:])["eligible_lines"] == [1]
    (current,) = history.get_long_term_memory()
    assert current["content"] == CHANGE["summary"]
    assert "superseded 1" in history.compaction_status("20", "10")
    db = history._db
    old_row = db.execute(
        "SELECT kind, content FROM vectors WHERE id=?", (old,)
    ).fetchone()
    assert tuple(old_row) == ("ltm_revision", NOTE["summary"])
    new = current["id"]
    evidence = db.execute("SELECT message_id, note_id FROM summary_evidence")
    assert set(map(tuple, evidence)) == {("101", old), ("201", new)}
    meta = db.execute("SELECT metadata FROM vectors WHERE id=?", (new,)).fetchone()[0]
    assert json.loads(meta)["supersedes"] == [old]
    assert asyncio.run(history.summarize_recent_to_ltm()) == 0
    history._ltm_summarizer_fn.assert_awaited_once()
    assert asyncio.run(history.edit_long_term_memory(new, "Operator note"))
    meta = db.execute("SELECT metadata FROM vectors WHERE id=?", (new,)).fetchone()[0]
    assert "supersedes" not in json.loads(meta)


@pytest.mark.parametrize(
    "reason",
    ["author", "room", "bot", "unrelated", "manual", "downvote", "blacklist", "older"],
)
def test_replacement_is_narrow(history: RAGMemoryManager, reason: str) -> None:
    """Only automatic facts from one eligible human are candidates."""
    old = history.get_long_term_memory()[0]["id"]
    if reason == "author":
        send(history, author_id="32")
    elif reason == "room":
        send(history, channel="11")
    elif reason == "bot":
        send(history, author_is_bot=True, reply_to_message_id="101")
    elif reason == "unrelated":
        send(history, content="Parsley soup tonight.")
    else:
        send(history)
        if reason == "manual":
            assert asyncio.run(history.edit_long_term_memory(old, "Hazel has a boat"))
        elif reason == "downvote":
            history._db.execute("UPDATE vectors SET downvotes=1 WHERE id=?", (old,))
        elif reason == "blacklist":
            history._summary_input_allowed = lambda g, c, u, mid: mid != "101"
        else:
            history._db.execute(
                "UPDATE vectors SET timestamp=(SELECT timestamp FROM vectors WHERE id='101') WHERE id='201'"
            )
            history._db.execute("UPDATE vectors SET id='99' WHERE id='201'")
    with pytest.raises(SummaryError) as error:
        asyncio.run(history.summarize_recent_to_ltm())
    assert "earlier F labels" in str(error.value.__cause__)
    assert "F1 " not in history._ltm_summarizer_fn.await_args.args[0]
    assert history.get_long_term_memory()[0]["id"] == old


def test_existing_correction_does_not_replace_the_matching_manual_note(
    history: RAGMemoryManager,
) -> None:
    """Keep independent manual evidence. Retire only the older automatic claim."""
    send(history)
    previous = history.get_long_term_memory()[0]["id"]
    manual = asyncio.run(history.add_long_term_memory(CHANGE["summary"]))
    db = history._db
    untouched = tuple(
        db.execute(
            "SELECT id,metadata,content FROM vectors WHERE id=?", (manual,)
        ).fetchone()
    )
    assert asyncio.run(history.summarize_recent_to_ltm()) == 0
    assert (
        tuple(
            db.execute(
                "SELECT id,metadata,content FROM vectors WHERE kind='ltm'"
            ).fetchone()
        )
        == untouched
    )
    row = db.execute(
        "SELECT metadata FROM vectors WHERE id=? AND kind='ltm_revision'", (previous,)
    ).fetchone()
    assert json.loads(row[0])["superseded_by"] == manual
    assert json.loads(row[0])["correction_source_ids"] == ["201"]
    assert "superseded 1" in history.compaction_status("20", "10")
    assert db.execute("SELECT count(*) FROM summary_inputs").fetchone()[0] == 4
    assert asyncio.run(history.summarize_recent_to_ltm()) == 0
    history._ltm_summarizer_fn.assert_awaited_once()


@pytest.mark.parametrize(("existing", "legacy"), [(False, False), (True, False), (False, True)])
def test_edit_of_original_post_cannot_reverse_a_correction(
    history: RAGMemoryManager, tmp_path: Path, existing: bool, legacy: bool
) -> None:
    """Reprocess a punctuation edit with the old quote and a later unrelated post."""
    first = asyncio.run(history.get_channel_memory("10"))[0]
    stamp = first["timestamp"]
    if existing:
        history.manage_global_note(
            "save", note_id="", content=CHANGE["summary"], actor="31", message_id="200"
        )
    send(history, timestamp=stamp)
    assert asyncio.run(history.summarize_recent_to_ltm()) == (0 if existing else 1)
    (current,) = history.find_global_notes("Parsley")
    if legacy:
        # Earlier versions linked only the new note to its predecessor.
        history._db.execute(
            "UPDATE vectors SET metadata=json_remove(metadata,'$.superseded_by','$.correction_source_ids') "
            "WHERE kind='ltm_revision'"
        )
    send(history, message_id="101", timestamp=stamp, content="I chose Oregano for my boat!")
    send(history, message_id="301", content="Lovely weather!")

    memory = RAGMemoryManager(str(tmp_path))
    memory._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps({"facts": [{**NOTE, "sources": [1, 2]}], "recap": []})
    )
    assert asyncio.run(memory.summarize_recent_to_ltm()) == 0
    assert not memory.find_global_notes("Oregano")
    assert memory.find_global_notes("Parsley") == [current]
    status = memory.compaction_status("20", "10")
    assert "retired wording" in status and "receipts for 5" in status
    assert asyncio.run(memory.summarize_recent_to_ltm()) == 0
    memory._ltm_summarizer_fn.assert_awaited_once()

    memory.embeddings_enabled = Mock(return_value=False)
    bot = _bot(memory, {"long_term_memory_enabled": True, "long_term_memory_max_items": 1})
    bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
    prompt = _prompt(bot, "What was Hazel's boat called?")
    assert "Parsley" in prompt and "Oregano" not in prompt

    # A different post at the same time can confirm the old wording again.
    send(memory, message_id="401", timestamp=stamp, content=first["content"])
    memory._ltm_summarizer_fn.return_value = RESPONSE
    assert asyncio.run(memory.summarize_recent_to_ltm()) == 1
    assert memory.find_global_notes("Oregano")
    memory._db.close()


@pytest.mark.parametrize("case", ["wrong source", "double", "receipt", "stale"])
def test_correction_rolls_back_as_one_operation(
    history: RAGMemoryManager, case: str
) -> None:
    """No correction may consume its source or lose a valid predecessor on failure."""
    send(history)
    db = history._db
    old = history.get_long_term_memory()[0]["id"]
    if case == "wrong source":
        send(history, message_id="202", author_id="32")
        history._ltm_summarizer_fn.return_value = json.dumps(
            {"facts": [{**CHANGE, "sources": [2]}], "recap": []}
        )
        expected = "original speaker"
    elif case == "double":
        history._ltm_summarizer_fn.return_value = json.dumps(
            {"facts": [CHANGE, CHANGE], "recap": []}
        )
        expected = "facts note 2 uses F1 more than once"
    elif case == "receipt":
        db.execute(
            "CREATE TRIGGER broken BEFORE INSERT ON summary_inputs BEGIN SELECT RAISE(ABORT,'disk error'); END"
        )
        expected = "disk error"
    else:

        async def edit(transcript: str, max_facts: int) -> str:
            """Edit the predecessor during the provider call."""
            assert await history.edit_long_term_memory(old, "Operator override")
            return CORRECTION

        history._ltm_summarizer_fn.side_effect = edit
        expected = "changed during summarization"
    with pytest.raises(SummaryError) as error:
        asyncio.run(history.summarize_recent_to_ltm())
    assert expected in str(error.value.__cause__)
    assert (
        db.execute("SELECT kind FROM vectors WHERE id=?", (old,)).fetchone()[0] == "ltm"
    )
    assert db.execute("SELECT count(*) FROM summary_inputs").fetchone()[0] == 3
    assert len(history.get_long_term_memory()) == 1
