"""Warm semantic recall must keep SQLite's latest committed rows and access decisions."""

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import numpy as np
import pytest

import rag_memory as rag


@pytest.fixture()
def store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[rag.RAGMemoryManager]:
    """Use a tiny offline store with independent facts and messages on the same connection."""
    monkeypatch.setattr("config.Config.EMBED_DIM", 8)
    memory = rag.RAGMemoryManager(str(tmp_path))
    axes = np.eye(8, dtype=np.float32)
    memory._embed_for_query = AsyncMock(return_value=axes[0])
    rows = [
        ("f1", "ltm", "", "", 0),
        ("f2", "ltm", "", "", 1),
        ("p1", "message", "20", "12", 0),
        ("p2", "message", "20", "13", 1),
        ("other", "message", "21", "14", 0),
        ("dm", "message", "", "15", 0),
    ]
    with closing(memory._db) as db:
        db.executemany(
            "INSERT INTO vectors (id,kind,guild_id,channel_id,author_id,content,embedding,embedding_backend,timestamp,created_at) "
            "VALUES (?,?,?,?, '321', ?,?,?,'',1)",
            [
                (
                    mid,
                    kind,
                    guild,
                    channel,
                    mid,
                    axes[i].tobytes(),
                    memory.embedding_backend,
                )
                for mid, kind, guild, channel, i in rows
            ],
        )
        yield memory


def search(
    store: rag.RAGMemoryManager, kind: str = "ltm", **filters: object
) -> list[dict]:
    """Run the public path so every call applies source, backend and permission filters."""
    return asyncio.run(
        store.rag_search(
            "ticket", kinds=[kind], min_similarity=0, apply_recency=False, **filters
        )
    )


def test_repeated_search_reuses_only_unchanged_vectors(
    store: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing one message must not force another read of the whole fact or message archive."""
    original = rag._stored_similarities
    calls: list[list[bytes]] = []

    def track(
        blobs: list[bytes],
        query: np.ndarray,
        dimension: int,
        *records: list[rag._RecallRow],
    ) -> np.ndarray:
        """Keep references alive to distinguish actual reuse from equal bytes in another allocation."""
        calls.append(blobs)
        return original(blobs, query, dimension, *records)

    monkeypatch.setattr(rag, "_stored_similarities", track)
    facts = search(store)
    before = search(store, "message", guild_id="20", channel_id="12", exact_guild=True)
    store._db.execute("UPDATE vectors SET content='new text' WHERE id='p1'")
    assert search(store) == facts
    after = search(store, "message", guild_id="20", channel_id="12", exact_guild=True)
    assert [r["content"] for r in before] == ["p1", "p2"]
    assert [r["content"] for r in after] == ["new text", "p2"]
    assert all(a is b for a, b in zip(calls[0], calls[2], strict=True))
    assert sum(a is b for a, b in zip(calls[1], calls[3], strict=True)) == 1


def test_reuse_norms_but_always_score_the_current_query(
    store: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Precomputed vector lengths cannot turn a previous answer into the next result."""
    einsum = np.einsum
    norms = []

    def count(
        spec: str, left: np.ndarray, right: np.ndarray, **kwargs: object
    ) -> np.ndarray:
        """Count normalized rows independently of machine speed."""
        if spec == "ij,ij->i":
            norms.append(len(left))
        return einsum(spec, left, right, **kwargs)

    monkeypatch.setattr(np, "einsum", count)
    assert search(store)[0]["id"] == "f1"
    store._embed_for_query = AsyncMock(return_value=np.eye(8, dtype=np.float32)[1])
    assert search(store)[0]["id"] == "f2"
    assert sum(norms) == 2


def test_latest_name_breaks_timestamp_ties_and_follows_edits(
    store: rag.RAGMemoryManager,
) -> None:
    """Latest creation time wins a timestamp tie. A row ID breaks an exact tie."""
    db = store._db
    db.execute("UPDATE vectors SET author='Mallow' WHERE id='p1'")
    db.execute("UPDATE vectors SET author='Hazelnut' WHERE id='p2'")
    db.execute(
        "UPDATE vectors SET content='Hazelnut plays chess', scope='global' WHERE id='f2'"
    )
    query = rag.NoteQuery("Hazelnut", set(), set())
    found = search(store, guild_id="20", note_query=query)
    assert found[0]["id"] == "f2" and found[0]["subject_match"]
    db.execute("UPDATE vectors SET created_at=2 WHERE id='p1'")
    assert not any(
        hit.get("subject_match")
        for hit in search(store, guild_id="20", note_query=query)
    )


@pytest.mark.parametrize("external", [False, True])
def test_new_blob_and_metadata_replace_cached_evidence(
    store: rag.RAGMemoryManager, external: bool
) -> None:
    """An edit through either connection must change the rank and the retrieved evidence."""
    before = search(store)
    assert [row["id"] for row in before] == ["f1", "f2"]
    query = "UPDATE vectors SET content='edited',embedding=?,metadata=?,downvotes=1 WHERE id='f1'"
    axis = np.eye(8, dtype=np.float32)[1]
    values = ((axis * 5).tobytes(), '{"tag":"corrected"}')
    if external:
        with closing(sqlite3.connect(store.db_path, isolation_level=None)) as other:
            other.execute(query, values)
    else:
        store._db.execute(query, values)
    edited = next(row for row in search(store) if row["id"] == "f1")
    assert edited["content"] == "edited" and edited["similarity"] == 0
    assert edited["tag"] == "corrected" and edited["downvotes"] == 1
    store._embed_for_query = AsyncMock(return_value=axis)
    ranked = search(store)
    assert [row["id"] for row in ranked] == ["f2", "f1"]
    assert ranked[1]["similarity"] == pytest.approx(0.8)


def test_caller_rollback_and_reused_positions(store: rag.RAGMemoryManager) -> None:
    """Reads inside a transaction must not publish uncommitted text, commit it or break row reuse."""
    db = store._db
    old = search(store)
    db.execute("BEGIN")
    db.execute("UPDATE vectors SET content='uncommitted' WHERE id='f1'")
    assert search(store)[0]["content"] == "uncommitted"
    assert db.in_transaction
    db.rollback()
    assert search(store) == old
    rowid = db.execute("SELECT rowid FROM vectors WHERE id='f1'").fetchone()[0]
    db.execute("DELETE FROM vectors WHERE id='f1'")
    assert [row["id"] for row in search(store)] == ["f2"]
    db.execute(
        "INSERT INTO vectors (rowid,id,kind,content,embedding,embedding_backend,timestamp,created_at) "
        "SELECT ?,'f1',kind,'replacement',embedding,embedding_backend,timestamp,created_at FROM vectors WHERE id='f2'",
        (rowid,),
    )
    assert {row["content"] for row in search(store)} == {"f2", "replacement"}


def test_rank_scope_and_backends_are_rechecked(store: rag.RAGMemoryManager) -> None:
    """Do not reuse a candidate set across servers, DMs, backend changes, or a revision."""
    assert len(search(store, "message")) == 4
    ids = {
        row["id"]
        for row in search(
            store, "message", guild_id="20", channel_id="12", exact_guild=True
        )
    }
    assert ids == {"p1", "p2"}
    assert [row["id"] for row in search(store, "message", channel_id="15")] == ["dm"]
    store._db.execute("UPDATE vectors SET guild_id='21' WHERE id='p1'")
    assert [
        row["id"]
        for row in search(
            store, "message", guild_id="20", channel_id="12", exact_guild=True
        )
    ] == ["p2"]
    assert len(search(store)) == 2
    store._db.execute("UPDATE vectors SET kind='ltm_revision' WHERE id='f1'")
    assert [row["id"] for row in search(store)] == ["f2"]
    store._db.execute("UPDATE vectors SET embedding_backend='obsolete' WHERE id='f2'")
    assert search(store) == []


def test_nested_trigger_and_feedback_change_the_next_search(
    store: rag.RAGMemoryManager,
) -> None:
    """A source edit retires its auto fact. A new negative example then hides a second fact."""
    db = store._db
    db.execute(
        """UPDATE vectors SET metadata='{"source":"auto_summary"}' WHERE id='f1'"""
    )
    db.execute("INSERT INTO summary_evidence VALUES ('p1','f1')")
    assert len(search(store)) == 2
    db.execute("UPDATE vectors SET content='edited source' WHERE id='p1'")
    assert [r["id"] for r in search(store)] == ["f2"]
    db.execute(
        "INSERT INTO vectors (id,kind,content,embedding,embedding_backend,timestamp,created_at) "
        "SELECT 'neg','negative','example',embedding,embedding_backend,timestamp,created_at FROM vectors WHERE id='f2'"
    )
    assert search(store) == []


def test_query_plan_and_cache_cannot_reorder_tied_scores(
    store: rag.RAGMemoryManager,
) -> None:
    """The warm row index sorts by ID. The cold path must use the same insertion tie break."""
    db = store._db
    db.execute("UPDATE vectors SET id='z-last' WHERE id='f1'")
    db.execute(
        "UPDATE vectors SET embedding=(SELECT embedding FROM vectors WHERE id='z-last') WHERE id='f2'"
    )
    cold = search(store)
    assert [row["id"] for row in cold] == ["z-last", "f2"]
    assert search(store) == cold
    db.execute("UPDATE vectors SET content='edited' WHERE id='f2'")
    assert [row["id"] for row in search(store)] == ["z-last", "f2"]


def test_embedding_maintenance_needs_no_channel_columns(tmp_path: Path) -> None:
    """An explicit embedding database need not have the full bot schema."""
    db_path = tmp_path / "minimal.db"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(
            "CREATE TABLE vectors (id TEXT PRIMARY KEY, kind TEXT, content TEXT, metadata TEXT, embedding BLOB)"
        )
    manager = rag.RAGMemoryManager(str(tmp_path), db_path=db_path)
    with closing(manager._db) as db:
        assert "embedding_backend" in {
            r[1] for r in db.execute("PRAGMA table_info(vectors)")
        }


def test_memory_caps_do_not_limit_results(
    store: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both eviction and an oversized row preserve the full eligible result set."""
    monkeypatch.setattr(rag, "_RECALL_CACHE_ROWS", 1)
    first = search(store)
    assert len(first) == 2 and not store._recall_rows.rows
    assert search(store) == first
    store._db.execute("UPDATE vectors SET content=content")
    monkeypatch.setattr(rag, "_RECALL_CACHE_BYTES", 1)
    assert search(store) == first and store._recall_rows.size == 0


@pytest.mark.parametrize("constrain_by", ["count", "bytes"])
def test_broad_scan_does_not_evict_a_smaller_search(
    store: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch, constrain_by: str
) -> None:
    """A full chat scan must not displace the cached facts on every turn."""
    facts = search(store)
    cache = store._recall_rows
    kept = list(cache.rows.values())
    if constrain_by == "count":
        monkeypatch.setattr(rag, "_RECALL_CACHE_ROWS", 3)
    else:
        monkeypatch.setattr(rag, "_RECALL_CACHE_BYTES", cache.size + 1)
    for _ in range(2):
        assert len(search(store, "message")) == 4
        assert search(store) == facts
        assert all(cache.rows.get(item.row["rowid"]) is item for item in kept)
    assert (cache.capacity_bypasses, cache.bypassed_rows) == (2, 8)
    assert (cache.hits, cache.misses, cache.evictions) == (4, 2, 0)


def test_full_room_and_global_facts_stay_cached_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full room and a separate fact scan should both reuse their vectors on the next turn."""
    monkeypatch.setattr("config.Config.EMBED_DIM", 1536)
    memory = rag.RAGMemoryManager(str(tmp_path))
    vector = np.zeros(1536, dtype=np.float32)
    vector[0] = 1
    memory._embed_for_query = AsyncMock(return_value=vector)
    with closing(memory._db) as db:
        for kind, room, count in (("ltm", "", 3500), ("message", "12", 10000)):
            db.execute(
                "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<?) "
                "INSERT INTO vectors (id,kind,channel_id,content,embedding,embedding_backend,timestamp,created_at) "
                "SELECT ?||i,?,?, 'synthetic row '||i,?,?,'',i FROM n",
                (count, kind, kind, room, vector.tobytes(), memory.embedding_backend),
            )
        facts, chat = search(memory), search(memory, "message")
        cache = memory._recall_rows
        assert len(cache.rows) == 13500
        assert 48 * 1024**2 < cache.size <= 256 * 1024**2
        assert search(memory) == facts and search(memory, "message") == chat
        assert (cache.hits, cache.misses) == (13500, 13500)
        assert cache.evictions == cache.capacity_bypasses == 0


def test_recall_counts_distinguish_edits_evictions_and_bypassed_scans(
    store: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only capacity pressure counts as eviction. A direct scan never counts as a cache miss."""
    cache = store._recall_rows
    monkeypatch.setattr(rag, "_RECALL_CACHE_ROWS", 2)
    db = store._db
    search(store)
    db.execute("UPDATE vectors SET content='edited' WHERE id='f1'")
    search(store)
    assert (cache.hits, cache.misses, cache.invalidations) == (1, 3, 1)
    assert len(search(store, "message", channel_id="12")) == 1
    assert (cache.capacity_bypasses, cache.bypassed_rows) == (1, 1)
    db.execute("BEGIN")
    assert len(search(store)) == 2
    db.rollback()
    assert (cache.transaction_bypasses, cache.bypassed_rows) == (1, 3)
    assert (cache.hits, cache.misses, cache.evictions) == (1, 3, 0)
    cache.read(db, "id IN ('f2', 'p1')", [], store.embed_dim)
    assert (cache.hits, cache.misses, cache.evictions) == (2, 4, 1)
    assert cache.size == sum(row.cost for row in cache.rows.values())
    with closing(sqlite3.connect(store.db_path, isolation_level=None)) as other:
        other.execute("UPDATE vectors SET content='another edit' WHERE id='f2'")
    search(store)
    assert (cache.invalidations, cache.evictions, cache.misses) == (3, 1, 6)
