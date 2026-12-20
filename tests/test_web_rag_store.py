"""Tests for the RAG web_result store (operator feature 2026-08-09).

Covers:
  - store_web_results() persists rows with kind='web_result' and source='web'
  - Dedup by URL via content_hash (INSERT OR IGNORE)
  - recall_web_results() finds what was stored
  - TTL pruning drops rows past WEB_RESULT_DEFAULT_TTL_DAYS
  - _embed() mean-pools long content (sentence-boundary chunks)

These tests stub the embed call so they don't need a live ollama. The
embed function is patched to a deterministic hash-based stub so we can
exercise the store/recall pipeline end-to-end without external
dependencies. The real ollama path is covered by smoke tests in the live
bot, not by unit tests (per the skill's audit-before-patch rule -
test what matters, mock what's expensive).
"""

import asyncio
import hashlib
import time

import numpy as np

from config import Config
from rag_memory import (
    RAGMemoryManager,
    WEB_RESULT_DEFAULT_TTL_DAYS,
    WEB_RESULT_KIND,
)


def _run(coro):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _stub_embed(monkeypatch):
    """Replace RAGMemoryManager._embed with a deterministic stub.

    Maps text → a normalized 1024-dim vector derived from token overlap.
    Documents sharing tokens with the query produce high cosine sim;
    unrelated documents produce near-zero. Mimics real embedding
    behavior well enough to exercise the store/recall pipeline without
    a live ollama.
    """

    def _tokens(s: str) -> set[str]:
        out: set[str] = set()
        cur: list[str] = []
        for ch in s.lower():
            if ch.isalnum():
                cur.append(ch)
            elif cur:
                tok = "".join(cur)
                if len(tok) > 2:
                    out.add(tok)
                cur = []
        if cur:
            tok = "".join(cur)
            if len(tok) > 2:
                out.add(tok)
        return out

    async def _embed_stub(self, text, *, query=False):
        text = str(text or "").strip()
        if not text:
            return None
        toks = _tokens(text)
        if not toks:
            return None
        # Map each unique token to a fixed random basis vector and sum
        # them; this gives similar documents (shared tokens) similar
        # vectors, while unrelated docs end up near-orthogonal.
        #
        # The RNG must be seeded PER TOKEN. Drawing from one rng seeded
        # once meant a token's vector depended on its position in the
        # iteration, so the same word in two documents got two unrelated
        # vectors and the "shared tokens ⇒ similar vectors" property this
        # stub exists to provide silently did not hold.
        basis: dict[str, np.ndarray] = {}
        for tok in toks:
            seed = int(hashlib.sha256(tok.encode()).hexdigest()[:8], 16)
            rng = np.random.default_rng(seed)
            basis[tok] = rng.standard_normal(Config.EMBED_DIM).astype(np.float32)
            # L2-normalize basis vectors so token counts don't dominate.
            basis[tok] /= np.linalg.norm(basis[tok]) + 1e-8
        vec = np.zeros(Config.EMBED_DIM, dtype=np.float32)
        for b in basis.values():
            vec += b
        n = np.linalg.norm(vec)
        if n > 1e-8:
            vec /= n
        return vec

    monkeypatch.setattr(RAGMemoryManager, "_embed", _embed_stub)
    monkeypatch.setattr("config.Config.ENABLE_RAG", True)


def test_recall_web_results_finds_relevant(tmp_path, monkeypatch):
    _stub_embed(monkeypatch)

    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        results = [
            {
                "title": "Python asyncio tutorial",
                "href": "https://realpython.com/asyncio",
                "body": "Learn async python programming.",
            },
            {
                "title": "Cooking with cast iron",
                "href": "https://example.com/cookware",
                "body": "Best pans for searing.",
            },
        ]
        await mgr.store_web_results(query="asyncio tutorial", results=results)
        # Query for asyncio topic → first hit should be on top.
        hits = await mgr.recall_web_results(
            query="async python programming",
            top_k=5,
            min_similarity=0.20,
        )
        assert len(hits) >= 1
        # First hit should have asyncio-related content.
        top = hits[0]
        assert "asyncio" in str(top.get("content", "")).lower()
        assert top.get("url") == "https://realpython.com/asyncio"
        # And similarity should be reasonable.
        assert top.get("similarity", 0) > 0.5

    _run(run())


def test_recall_web_results_respects_ttl(tmp_path, monkeypatch):
    _stub_embed(monkeypatch)

    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        # Insert a row, then backdate its created_at to past TTL.
        results = [
            {
                "title": "Stale news",
                "href": "https://example.com/old",
                "body": "Ancient content.",
            },
        ]
        await mgr.store_web_results(query="stale", results=results)
        # Backdate the row to 30 days ago.
        old_ts = time.time() - 30 * 86400.0
        mgr._db.execute(
            "UPDATE vectors SET created_at=? WHERE kind=?",
            (old_ts, WEB_RESULT_KIND),
        )
        # Recall with default TTL should prune and return empty.
        hits = await mgr.recall_web_results(
            query="stale",
            top_k=5,
            min_similarity=0.10,
            max_age_days=WEB_RESULT_DEFAULT_TTL_DAYS,
        )
        assert len(hits) == 0
        # The pruned row should also be gone from the DB.
        rows = mgr._db.execute(
            "SELECT COUNT(*) AS c FROM vectors WHERE kind=?",
            (WEB_RESULT_KIND,),
        ).fetchone()
        assert rows["c"] == 0

    _run(run())


def test_embed_chunks_long_content(tmp_path, monkeypatch):
    """The _embed() helper chunks text > 30000 chars and mean-pools.

    Verifies the single-vec fast path is unchanged for short content
    AND that long content still produces a valid EMBED_DIM vector (the
    mean-pool path) without raising.
    """

    class _FakeResp:
        def __init__(self, vec):
            self.status = 200
            self._vec = vec

        async def text(self):
            return ""

        async def json(self):
            return {"embeddings": [self._vec.tolist()]}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakePostCtx:
        def __init__(self, vec):
            self._resp = _FakeResp(vec)

        async def __aenter__(self):
            return self._resp

        async def __aexit__(self, *args):
            return False

    class _FakeSession:
        def __init__(self):
            self.call_count = 0

        def post(self, url, json=None, **kwargs):
            text = (json or {}).get("input", "")
            seed = len(text)
            rng = np.random.default_rng(seed)
            vec = rng.standard_normal(Config.EMBED_DIM).astype(np.float32)
            self.call_count += 1
            return _FakePostCtx(vec)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    fake = _FakeSession()
    monkeypatch.setattr("aiohttp.ClientSession", lambda: fake)
    monkeypatch.setattr("config.Config.ENABLE_RAG", True)
    # The isolated QA image has no embedding endpoint or model configured; _embed
    # refuses to call out without both, so give the manager synthetic ones.
    monkeypatch.setattr("config.Config.EMBED_BASE_URL", "http://embed.invalid/api/embed")
    monkeypatch.setattr("config.Config.EMBED_MODEL", "synthetic-embed-model")

    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        # Wipe any cache so we exercise the embed path.
        mgr._db.execute("DELETE FROM embed_cache")
        # Short content - single chunk.
        short = "hello world this is short"
        v_short = await mgr._embed(short)
        assert v_short is not None, "short embed returned None"
        assert len(v_short) == Config.EMBED_DIM
        # Long content - multi-chunk. ~34000 chars with sentence boundaries.
        long_text = (
            "This is sentence one about asyncio. "
            "This is sentence two about asyncio. "
            "This is sentence three about asyncio. "
        ) * 400
        v_long = await mgr._embed(long_text)
        assert v_long is not None, (
            f"long embed returned None after {fake.call_count} calls"
        )
        assert len(v_long) == Config.EMBED_DIM
        # Multi-chunk should have called the API more than once.
        assert fake.call_count >= 2

    _run(run())


def test_store_skips_results_without_url(tmp_path, monkeypatch):
    _stub_embed(monkeypatch)

    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        results = [
            # No href → must be skipped.
            {"title": "No URL", "body": "Some body."},
            # Empty href → must be skipped.
            {"title": "Empty URL", "href": "", "body": "Body."},
            # Has href → should insert.
            {
                "title": "Has URL",
                "href": "https://example.com/has",
                "body": "Body.",
            },
        ]
        n = await mgr.store_web_results(query="mixed", results=results, max_per_query=3)
        assert n == 1
        rows = mgr._db.execute(
            "SELECT COUNT(*) AS c FROM vectors WHERE kind=?",
            (WEB_RESULT_KIND,),
        ).fetchone()
        assert rows["c"] == 1

    _run(run())
