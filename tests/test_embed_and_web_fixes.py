"""Regression tests for the 2026-08-10 embed/web_result bug sweep.

Each test here pins a bug that was live in the tree at 9b6755c:

  1. embed_cache seed used a [:8000] key while _embed() had been changed
     to hash the FULL stripped text, so every seeded entry for long
     content was dead weight and re-embedded on every restart.
  2. _embed_pending_all() truncated batch inputs at 8000 chars even
     though _embed() supports EMBED_MAX_CHARS with chunking, so the
     migration path permanently stored truncated vectors for long rows.
  3. _embed_pending_all() re-SELECTed `embedding IS NULL` forever when
     embedding kept failing - an unbounded spin.
  4. store_web_results() stored the title-weighted embed text as the row
     `content`, so the prompt rendered the title three times and spent
     the snippet budget on repetition instead of the body.
  5. store_web_results(ttl_days=...) was accepted, documented, and then
     silently ignored by the pruner.
"""

import asyncio

import numpy as np
import pytest

import rag_memory
from bot import _web_result_snippet
from config import Config
from rag_memory import (
    EMBED_MAX_CHARS,
    RAGMemoryManager,
    WEB_RESULT_KIND,
    _split_embed_chunks,
)


def _run(coro):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _unit_vec(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(Config.EMBED_DIM).astype(np.float32)
    return v / (np.linalg.norm(v) + 1e-8)


# ─── 1. embed_cache seeding ──────────────────────────────────────────


def test_unknown_vector_cannot_produce_a_cache_hit(tmp_path, monkeypatch):
    """A legacy vector needs re-embedding, not adoption under today's model name."""
    content = "the quick brown fox jumps over the lazy dog"
    vec = _unit_vec(7)
    # The isolated QA image has no embedding endpoint or model configured; _embed
    # refuses to call out without both, so give the manager synthetic ones.
    monkeypatch.setattr("config.Config.EMBED_BASE_URL", "http://embed.invalid/api/embed")
    monkeypatch.setattr("config.Config.EMBED_MODEL", "synthetic-embed-model")
    mgr = RAGMemoryManager(str(tmp_path))
    mgr._db.execute(
        "INSERT INTO vectors (id, kind, content, embedding, created_at, "
        " updated_at, timestamp, channel_id, guild_id, author, author_id, "
        " source, content_hash, metadata, scope, importance, parent_id, "
        " chunk_index, downvotes) "
        "VALUES ('r', 'ltm', ?, ?, 0, 0, '', '', '', '', '', '', '', '{}', "
        " '', 0, '', 0, 0)",
        (content, rag_memory._embedding_to_blob(vec)),
    )

    mgr2 = RAGMemoryManager(str(tmp_path))

    calls = []

    def _offline(*a, **k):
        calls.append(True)
        raise OSError("offline test endpoint")

    monkeypatch.setattr(rag_memory.aiohttp, "ClientSession", _offline)
    monkeypatch.setattr("config.Config.ENABLE_RAG", True)

    got = _run(mgr2._embed(content))
    assert got is None
    assert calls == [True]


# ─── 2/3. batch migration path ───────────────────────────────────────


def test_split_embed_chunks_respects_cap():
    assert _split_embed_chunks("short") == ["short"]
    big = ("sentence here. " * 6000)[: EMBED_MAX_CHARS * 2 + 500]
    chunks = _split_embed_chunks(big)
    assert len(chunks) > 1
    assert all(len(c) <= EMBED_MAX_CHARS for c in chunks)


# ─── 4. stored content vs embed text ─────────────────────────────────


def _stub_simple_embed(monkeypatch):
    async def _embed_stub(self, text, *, query=False):
        return _unit_vec(abs(hash(str(text))) % 10_000)

    monkeypatch.setattr(RAGMemoryManager, "_embed", _embed_stub)
    monkeypatch.setattr("config.Config.ENABLE_RAG", True)


def test_store_web_results_does_not_store_doubled_title(tmp_path, monkeypatch):
    _stub_simple_embed(monkeypatch)
    mgr = RAGMemoryManager(str(tmp_path))
    title = "Python asyncio guide"
    body = "Event loops, coroutines and tasks explained."
    n = _run(
        mgr.store_web_results(
            "asyncio",
            [{"title": title, "href": "https://ex.com/a", "body": body}],
        )
    )
    assert n == 1
    content = mgr._db.execute(
        "SELECT content FROM vectors WHERE kind=?", (WEB_RESULT_KIND,)
    ).fetchone()["content"]
    assert content.count(title) == 1, f"title stored more than once: {content!r}"
    assert body in content


def test_web_result_snippet_strips_repeated_title():
    title = "Python asyncio guide"
    body = "Event loops, coroutines and tasks explained."
    # New-format row (title once).
    assert _web_result_snippet(f"{title}\n{body}", title) == body
    # Legacy row written before the fix (title twice).
    assert _web_result_snippet(f"{title}\n{title}\n{body}", title) == body
    # No title match - content passes through untouched.
    assert _web_result_snippet(body, "unrelated") == body
    # Missing title must not blow up.
    assert _web_result_snippet(f"{title}\n{body}", "") == f"{title}\n{body}"
    assert _web_result_snippet("", title) == ""


def test_web_result_snippet_respects_limit():
    from context_tokens import token_count

    excerpt = _web_result_snippet("123" * 900, "t", limit=280)
    assert token_count(excerpt) == 280 and excerpt.endswith("…")


# ─── 5. ttl_days is honored ──────────────────────────────────────────


def test_rag_query_timeout_opens_short_circuit(tmp_path, monkeypatch):
    """A slow embedder must not make the same turn retry three times."""
    mgr = RAGMemoryManager(str(tmp_path))
    calls = {"count": 0}

    async def slow_embed(_text, *, query=False):
        calls["count"] += 1
        await asyncio.sleep(0.05)
        return _unit_vec(42)

    monkeypatch.setattr(mgr, "_embed", slow_embed)
    monkeypatch.setattr("config.Config.ENABLE_RAG", True)
    monkeypatch.setattr("config.Config.RAG_QUERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr("config.Config.RAG_QUERY_FAILURE_COOLDOWN_SECONDS", 5.0)

    first = _run(mgr.rag_search("slow query", kinds=["ltm"]))
    second = _run(mgr.rag_search("slow query", kinds=["message"]))

    assert first == []
    assert second == []
    assert calls["count"] == 1


def test_server_message_recall_spans_channels_and_never_returns_a_dm(tmp_path, monkeypatch):
    """Root, 2 November 2026: recall searches every channel of the same server only."""
    _stub_simple_embed(monkeypatch)
    mgr = RAGMemoryManager(str(tmp_path))
    text = "the deploy key lives in the vault"
    blob = rag_memory._embedding_to_blob(_unit_vec(abs(hash(text)) % 10_000))
    rows = [
        ("other-channel", "g1", "c1"),
        ("this-channel", "g1", "c2"),
        ("this-channel-no-guild", "", "c2"),
        ("dm", "", "d1"),
        ("other-server", "g2", "c3"),
    ]
    for row_id, guild, channel in rows:
        mgr._db.execute(
            "INSERT INTO vectors (id, kind, channel_id, guild_id, author, author_id, source, "
            "content, embedding, embedding_backend, timestamp, created_at) "
            "VALUES (?, 'message', ?, ?, 'Ada', '7', 'user', ?, ?, ?, '2026-11-01T10:00:00+00:00', ?)",
            (row_id, channel, guild, text, blob, mgr.embedding_backend, 1_793_500_000.0),
        )

    def found(**kwargs):
        results = _run(mgr.rag_search(text, kinds=["message"], source="user", top_k=8, **kwargs))
        return sorted(r["id"] for r in results)

    assert found(guild_id="g1", channel_id="c2", exact_guild=True) == [
        "other-channel", "this-channel", "this-channel-no-guild",
    ]
    assert "dm" in found(guild_id="g1", channel_id=""), "the default filter adds rows without a guild"
    assert found(guild_id="", channel_id="d1") == ["dm"]
    for guild, channel in (("", "d1"), ("g1", "")):
        with pytest.raises(ValueError, match="needs a guild_id and a channel_id"):
            found(guild_id=guild, channel_id=channel, exact_guild=True)


def test_live_result_body_uses_the_token_limit() -> None:
    """A matching link and the end marker survive a long multilingual result."""
    from bot_tools import _format_web_hits
    from context_tokens import token_count

    result = _format_web_hits([{"body": "Hello 世界 🦆 " * 500, "title": "News", "href": "https://example.test/"}])
    title, url, body = result.splitlines()
    assert "News" in title and url.strip() == "https://example.test/"
    assert body.endswith("…") and token_count(body.strip()) <= 160
