"""Tests for RAGMemoryManager.apply_ltm_batch."""
import asyncio
from pathlib import Path

from rag_memory import RAGMemoryManager


def _run(coro):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_adding_a_fact_keeps_prior_manual_and_automatic_facts(tmp_path: Path) -> None:
    """A fact write must keep the entire archive, even above the former cap."""
    mgr = RAGMemoryManager(str(tmp_path))
    mgr._db.executemany(
        "INSERT INTO vectors (id,kind,content,timestamp,created_at,metadata) "
        "VALUES (?,'ltm',?,'2026-10-12T10:00:00',?,?)",
        [
            (f"m{i}", f"lantern event {i}", i, '{"source":"auto_summary"}' if i else "{}")
            for i in range(3415)
        ],
    )
    old = mgr.get_long_term_memory()
    new_id = asyncio.run(mgr.add_long_term_memory("Another unique fact here."))
    current = mgr.get_long_term_memory()
    assert len(current) == len(old) + 1
    assert [row for row in current if row["id"] != new_id] == old
    mgr._db.close()


def test_apply_ltm_batch_edits(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        mid = await mgr.add_long_term_memory("original")
        result = await mgr.apply_ltm_batch([
            {"kind": "edit", "id": mid, "content": "edited"},
        ])
        assert result["edited"] == 1
        ltm = mgr.get_long_term_memory()
        assert ltm[0]["content"] == "edited"

    _run(run())


def test_apply_ltm_batch_mixed(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        # id unused - this entry is asserted by content below.
        await mgr.add_long_term_memory("keep me")
        mid2 = await mgr.add_long_term_memory("edit me")
        mid3 = await mgr.add_long_term_memory("delete me")
        result = await mgr.apply_ltm_batch([
            {"kind": "add", "content": "new fact"},
            {"kind": "edit", "id": mid2, "content": "edited"},
            {"kind": "delete", "id": mid3},
        ])
        assert result["added"] == 1
        assert result["edited"] == 1
        assert result["deleted"] == 1
        ltm = mgr.get_long_term_memory()
        contents = [e["content"] for e in ltm]
        assert "keep me" in contents
        assert "edited" in contents
        assert "new fact" in contents
        assert "delete me" not in contents

    _run(run())
