"""Tests for RAGMemoryManager.apply_ltm_batch."""
import asyncio

from rag_memory import RAGMemoryManager


def _run(coro):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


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
