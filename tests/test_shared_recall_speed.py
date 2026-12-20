"""Reuse shared note parsing while rechecking edits, visibility and search terms."""

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from unittest.mock import Mock

import pytest

import context_budget
import rag_memory as rag


@pytest.fixture()
def memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[rag.RAGMemoryManager]:
    """Use a fresh store and perform no background embedding requests."""
    monkeypatch.setattr("config.Config.ENABLE_RAG", False)
    manager = rag.RAGMemoryManager(str(tmp_path))
    with closing(manager._db):
        yield manager


def test_new_query_reuses_unchanged_note_parsing(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Count work on the second turn independently of machine speed."""
    with memory._db:
        memory._db.execute("BEGIN")
        memory._db.executemany(
            "INSERT INTO vectors (id,kind,scope,content,metadata,timestamp,created_at) "
            "VALUES (?,'shared_context','guild:22',?,?,?,?)",
            (
                (
                    str(i),
                    f"A crossing near berth {i}",
                    json.dumps({"tags": [f"port{i}"]}),
                    "2026-01-03",
                    i,
                )
                for i in range(3034)
            ),
        )

    class Translation:
        """Count characters in newly processed queries and notes."""

        calls = 0

        def __getitem__(self, code: int) -> str:
            """Use the production punctuation mapping without changing token boundaries."""
            self.calls += 1
            return original[code]

    original = context_budget.WORD_BREAKS
    mapping = Translation()
    parse = Mock(wraps=rag.shared_note_tags)
    monkeypatch.setattr(rag, "shared_note_tags", parse)
    monkeypatch.setattr(context_budget, "WORD_BREAKS", mapping)
    search = memory.get_relevant_shared_context
    first = asyncio.run(search(guild_id="22", query="port3033"))
    assert [row["id"] for row in first] == ["3033"]
    decoded = rag._shared_metadata.cache_info()
    memory._db.execute(
        "INSERT INTO vectors (id,kind,content,timestamp,created_at) "
        "VALUES ('next','message','Next question','2026-01-03',3035)"
    )
    parse.reset_mock()
    cold_calls = mapping.calls
    mapping.calls = 0
    second = asyncio.run(search(guild_id="22", query="port0"))
    assert [row["id"] for row in second] == ["0"]
    assert rag._shared_metadata.cache_info() == decoded
    assert parse.call_count == 0
    assert mapping.calls < cold_calls // 2


def test_oversized_notes_stay_searchable_without_occupying_caches(
    memory: rag.RAGMemoryManager,
) -> None:
    """Neither unusually long tags nor long text should persist in the parsing caches."""
    content = "balloon " * 2048
    for mid, text, tags in (("9", content, []), ("10", "Cabin", [content])):
        memory._db.execute(
            "INSERT INTO vectors (id,kind,scope,content,metadata,timestamp,created_at) "
            "VALUES (?,'shared_context','global',?,?,'2026-01-03',1)",
            (mid, text, json.dumps({"tags": tags})),
        )
    rag._shared_metadata.cache_clear()
    context_budget._shared_terms.cache_clear()
    for _ in range(2):
        result = asyncio.run(memory.get_relevant_shared_context(query="balloon"))
        assert {hit["id"] for hit in result} == {"9", "10"}
    assert rag._shared_metadata.cache_info().currsize == 1
    assert context_budget._shared_terms.cache_info().currsize == 0
    assert not memory._recall_rows.shared


def test_shared_snapshot_tracks_kind_changes_and_replacements(
    memory: rag.RAGMemoryManager,
) -> None:
    """A replacement can remove a shared note without a DELETE trigger."""
    db = memory._db
    search = memory.get_relevant_shared_context
    mid = asyncio.run(memory.add_shared_context({"content": "Silver lighthouse"}))
    assert asyncio.run(search(query="silver"))[0]["id"] == mid
    db.execute("UPDATE vectors SET kind='message' WHERE id=?", (mid,))
    assert not asyncio.run(search(query="silver"))
    db.execute("UPDATE vectors SET kind='shared_context' WHERE id=?", (mid,))
    assert asyncio.run(search(query="silver"))[0]["id"] == mid
    db.execute(
        "INSERT OR REPLACE INTO vectors (id,kind,content,timestamp,created_at) "
        "VALUES (?,'message','Silver lighthouse','2026-01-03',1)",
        (mid,),
    )
    assert not asyncio.run(search(query="silver"))


def test_scope_and_metadata_overrides_survive_reuse(
    memory: rag.RAGMemoryManager,
) -> None:
    """Select by stored scope and check the effective DM scope on each call."""
    search = memory.get_relevant_shared_context
    mid = asyncio.run(memory.add_shared_context({"content": "Old", "scope": "guild:1"}))
    args = {"guild_id": "1", "user_id": "7", "query": "beacon"}
    assert not asyncio.run(search(**args, is_admin=True))
    memory._db.execute(
        "UPDATE vectors SET metadata=? WHERE id=?",
        (json.dumps({"scope": "dm:9", "content": "Beacon"}), mid),
    )
    assert asyncio.run(search(**args, is_admin=True))[0]["content"] == "Beacon"
    assert not asyncio.run(search(**args))
    assert not asyncio.run(search(user_id="9", query="beacon", is_admin=True))
    assert asyncio.run(search(guild_id="1", user_id="9", query="beacon"))[0]["id"] == mid


def test_shared_snapshot_respects_size_and_schema_changes(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read the entire set above the cap and bypass reuse if a trigger disappears."""
    search = memory.get_relevant_shared_context
    monkeypatch.setattr(rag, "SHARED_NOTE_CACHE_ROWS", 1)
    for text in ("Green cabin", "Red cabin"):
        asyncio.run(memory.add_shared_context({"content": text}))
    assert len(asyncio.run(search(query="cabin"))) == 2
    assert not memory._recall_rows.shared
    db = memory._db
    db.execute("DELETE FROM vectors WHERE content='Green cabin'")
    assert len(asyncio.run(search(query="cabin"))) == 1
    db.execute("DROP TRIGGER temp.invalidate_recall_UPDATE")
    db.execute("UPDATE vectors SET content='Blue tower'")
    assert not asyncio.run(search(query="cabin"))
    db.execute("UPDATE vectors SET metadata='{'")
    with pytest.raises(ValueError, match="JSONDecodeError"):
        asyncio.run(search(query="tower"))


def test_sql_edits_rollbacks_and_deletes_take_effect_immediately(
    memory: rag.RAGMemoryManager,
) -> None:
    """A stable ID and timestamp cannot hide a change to the text, tags or scope."""
    mid = asyncio.run(
        memory.add_shared_context({"content": "Amber tower", "tags": ["boat"]})
    )
    search = memory.get_relevant_shared_context
    assert asyncio.run(search(query="boat"))[0]["id"] == mid
    db = memory._db
    db.execute("BEGIN")
    db.execute("UPDATE vectors SET content='Violet tower' WHERE id=?", (mid,))
    assert not asyncio.run(search(query="amber"))
    assert asyncio.run(search(query="violet"))[0]["id"] == mid
    db.rollback()
    assert asyncio.run(search(query="amber"))[0]["id"] == mid
    with closing(sqlite3.connect(memory.db_path, isolation_level=None)) as writer:
        writer.execute(
            "UPDATE vectors SET metadata=? WHERE id=?", ('{"tags":["hazel"]}', mid)
        )
        assert not asyncio.run(search(query="boat"))
        assert asyncio.run(search(query="", references={"tower hazel"}))[0]["id"] == mid
        writer.execute("UPDATE vectors SET scope='guild:9' WHERE id=?", (mid,))
        assert not asyncio.run(search(query="amber"))
        assert asyncio.run(search(query="amber", guild_id="9"))[0]["id"] == mid
        writer.execute("UPDATE vectors SET metadata='{' WHERE id=?", (mid,))
        with pytest.raises(ValueError, match=f"{mid} metadata: JSONDecodeError"):
            asyncio.run(search(query="amber", guild_id="9"))
        writer.execute("DELETE FROM vectors WHERE id=?", (mid,))
        assert not asyncio.run(search(query="amber", guild_id="9"))


def test_expiry_and_permissions_are_live_and_returned_data_is_independent(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reuse the same metadata for different notes without sharing mutable values."""
    stamp = datetime.now().astimezone()
    expiry = stamp + timedelta(hours=2)
    for name in ("North", "South"):
        asyncio.run(
            memory.add_shared_context(
                {
                    "content": f"{name} sailing",
                    "source_user_id": "77",
                    "visibility": "private",
                    "expires_at": expiry.isoformat(),
                    "tags": [4123],
                    "details": {"pier": [3]},
                }
            )
        )

    class Clock(datetime):
        """Move the time past expiry without touching the database."""

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            """Return the chosen instant in the caller's zone."""
            return stamp.astimezone(tz)

    monkeypatch.setattr(rag, "datetime", Clock)
    search = memory.get_relevant_shared_context
    a, b = asyncio.run(search(query="sailing", user_id="1", is_admin=True))
    a["tags"].clear()
    a["details"]["pier"].clear()
    assert b["details"]["pier"] == [3]
    assert not asyncio.run(search(query="sailing", user_id="1"))
    own = asyncio.run(search(query="4123", user_id="77"))
    assert len(own) == 2 and all(
        r["tags"] == ["4123"] and r["details"]["pier"] == [3] for r in own
    )
    stamp = expiry + timedelta(seconds=1)
    assert not asyncio.run(search(query="sailing", user_id="77"))
    assert not asyncio.run(search(query="sailing", user_id="1", is_admin=True))


def test_alternating_speakers_reuse_only_their_own_scopes(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two active speakers can alternate without decoding the same room on every turn."""
    for person in ("1", "2", "3"):
        asyncio.run(
            memory.add_shared_context(
                {"content": f"Cabin {person}", "scope": f"user:{person}"}
            )
        )
    decode = Mock(wraps=rag._decode_shared_note)
    monkeypatch.setattr(rag, "_decode_shared_note", decode)
    monkeypatch.setattr(rag, "SHARED_NOTE_CACHE_ROWS", 2)
    for person in ("1", "2", "1", "2"):
        rows = asyncio.run(
            memory.get_relevant_shared_context(user_id=person, query="cabin")
        )
        assert [row["content"] for row in rows] == [f"Cabin {person}"]
    assert decode.call_count == 2
    memory._db.execute("CREATE TABLE unrelated (id INTEGER)")
    for person in ("3", "3", "2", "2", "1"):
        rows = asyncio.run(
            memory.get_relevant_shared_context(user_id=person, query="cabin")
        )
        assert [row["content"] for row in rows] == [f"Cabin {person}"]
    assert decode.call_count == 5
    assert sum(map(len, memory._recall_rows.shared.values())) == 2
