"""Exercise topic changes, active note searches and bounded vector scoring."""

import asyncio
import json
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

import rag_memory as rag
from bot import DameCurieBot
from test_prompt_tiers import _bot, _message
from test_providers import FakeResponse, FakeSequenceSession
from providers import OpenAICompatibleProvider


@pytest.fixture()
def archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[rag.RAGMemoryManager]:
    """The warm vector points to Python. Older conversations have orthogonal vectors."""
    monkeypatch.setattr(rag, "EMBED_DIM", 8)
    monkeypatch.setattr(rag, "EMBEDDINGS_ENABLED", True)
    manager = rag.RAGMemoryManager(str(tmp_path))
    axes = np.eye(8, dtype=np.float32)
    blob = axes[0].tobytes()
    manager._embed_for_query = AsyncMock(return_value=axes[0])
    manager.cached_embedding = lambda text: axes[0]
    db = manager._db
    db.execute(
        "INSERT INTO vectors (id,kind,author_id,author,guild_id,channel_id,content,timestamp,created_at) VALUES('50','bot_output','180000000000000031','✨Marigold✨','20','32','Just around the corner.','2026-10-12T12:00:00Z',1)"
    )
    with db:
        db.execute("BEGIN")
        db.executemany(
            "INSERT INTO vectors (id,kind,scope,content,embedding,embedding_backend,timestamp,created_at) VALUES (?,'ltm','global',?,?,?,'2026-11-17T12:00:00Z',?)",
            [
                (
                    f"decoy-{i}",
                    f"Python discussion {i}",
                    blob,
                    manager.embedding_backend,
                    i + 10,
                )
                for i in range(474)
            ],
        )
        for i, (text, day, metadata) in enumerate(
            (
                ("Marigold explained rules to arriving bots.", "2026-10-15", {}),
                (
                    "Marigold reminded us of her namesake.",
                    "2026-12-18",
                    {
                        "source_guild_id": "20",
                        "source_author_ids": ["180000000000000031"],
                        "source_timestamp": "2026-12-17T12:00:00Z",
                    },
                ),
                ("Today we shared a photo of a marigold.", "2026-12-18", {}),
            )
        ):
            db.execute(
                "INSERT INTO vectors (id,kind,scope,content,embedding,embedding_backend,metadata,timestamp,created_at) VALUES (?,'ltm','global',?,?,?,?,?,?)",
                (
                    f"n{i}",
                    text,
                    axes[i + 1].tobytes(),
                    manager.embedding_backend,
                    json.dumps(metadata),
                    day + "T12:00:00Z",
                    500 + i,
                ),
            )
    yield manager
    manager._db.close()


def test_old_and_new_evidence_survive_a_cold_topic_change_at_http(
    archive: rag.RAGMemoryManager,
) -> None:
    """Show an earlier and a newer date even when both semantic similarities are zero."""
    msg = _message()
    msg.guild = SimpleNamespace(id=20)
    bot = _bot(
        archive,
        {
            "long_term_memory_enabled": True,
            "entity_memory_enabled": False,
            "long_term_memory_max_items": 5,
        },
    )
    bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
    bot._store_warm_query_vector = DameCurieBot._store_warm_query_vector.__get__(bot)
    messages = asyncio.run(
        DameCurieBot._build_messages(bot, msg, "Who's Marigold again?")
    )
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider(
        "https://provider.invalid/v1", "model", extra_body=settings
    )
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    asyncio.run(provider.generate_response(messages))
    payload = json.loads(json.dumps(provider._session.payloads[0]))
    assert payload == {"model": "model", "messages": messages, **settings}
    text = "\n".join(m["content"] for m in payload["messages"])
    assert "[saved 2026-10-15] Marigold explained rules" in text
    assert "[source 2026-12-17] Marigold reminded" in text
    assert text.count("Python discussion") == 3
    assert "photo of a marigold" not in text and "Just around the corner" not in text
    assert "5 long-term notes" in text


@pytest.mark.parametrize(
    "query,expected",
    [
        ("Marigold and the rules", ["n0", "n1"]),
        ("180000000000000031", ["n1", "n0"]),
        ("Marigol", []),
        ("can you search Friday's Python discussion?", []),
    ],
)
def test_subject_matching_obeys_the_cap(
    archive: rag.RAGMemoryManager, query: str, expected: list[str]
) -> None:
    """Match full display names or IDs without spending the other semantic slots."""
    from note_recall import NoteQuery

    hits = asyncio.run(
        archive.rag_search(
            "python",
            kinds=["ltm"],
            guild_id="20",
            channel_id="123",
            top_k=3,
            min_similarity=0.8,
            note_query=NoteQuery(query, set(), {"1", "456"}),
        )
    )
    assert [r["id"] for r in hits if r.get("subject_match")] == expected
    assert len(hits) == 3
    assert all(r["similarity"] == 0 for r in hits if r.get("subject_match"))
    assert any("Python" in r["content"] for r in hits)


@pytest.mark.parametrize(
    "guild,excluded,duplicate",
    [
        ("21", set(), False),
        ("", set(), False),
        ("20", {"180000000000000031"}, False),
        ("20", set(), True),
    ],
)
def test_ambiguous_names_cannot_import_a_profile(
    archive: rag.RAGMemoryManager, guild: str, excluded: set[str], duplicate: bool
) -> None:
    """Ignore nonmembers and ambiguous names even if a private profile exists."""
    from note_recall import NoteQuery

    if duplicate:
        archive._db.execute(
            "INSERT INTO vectors(id,kind,guild_id,channel_id,author_id,author,content,timestamp,created_at) VALUES('new','message','20','12','32','Marigold','private','',1)"
        )
    archive._db.execute(
        "INSERT INTO user_entities(user_id,display_names) VALUES ('180000000000000031','[\"Marigold\"]')"
    )
    hits = asyncio.run(
        archive.rag_search(
            "python",
            kinds=["ltm"],
            guild_id=guild,
            channel_id="123",
            top_k=3,
            min_similarity=0.8,
            note_query=NoteQuery("Marigold?", set(), excluded),
        )
    )
    assert all("Python" in hit["content"] for hit in hits)


def test_name_matches_cannot_resurrect_revisions_or_downvoted_vectors(
    archive: rag.RAGMemoryManager,
) -> None:
    """All candidates go through the same negative-example check."""
    from note_recall import NoteQuery

    db = archive._db
    db.execute(
        "INSERT INTO vectors(id,kind,content,embedding,embedding_backend,timestamp,created_at) SELECT 'neg','negative','bad',embedding,embedding_backend,timestamp,created_at FROM vectors WHERE id='n0'"
    )
    db.execute("UPDATE vectors SET downvotes=1 WHERE id='n1'")
    db.execute("UPDATE vectors SET kind='ltm_revision' WHERE id='n2'")
    hits = asyncio.run(
        archive.rag_search(
            "python",
            kinds=["ltm"],
            guild_id="20",
            channel_id="123",
            top_k=3,
            min_similarity=0.8,
            note_query=NoteQuery("Marigold?", set(), set()),
        )
    )
    assert all("Python" in hit["content"] for hit in hits)
    assert [r["id"] for r in archive.find_global_notes("marigold")] == ["n1"]
    db.execute("UPDATE vectors SET embedding_backend='obsolete' WHERE id='n1'")
    assert not archive.find_global_notes("marigold")


def test_negative_filter_failure_does_not_return_unfiltered_candidates(
    archive: rag.RAGMemoryManager,
) -> None:
    """Surface a failed exclusion query instead of returning rows that bypassed it."""

    def authorize(
        op: int,
        table: str | None,
        column: str | None,
        db: str | None,
        trigger: str | None,
    ) -> int:
        """Simulate an inaccessible second read of vector blobs."""
        if op == sqlite3.SQLITE_READ and table == "vectors" and column == "embedding":
            reads.append(column)
            if len(reads) > 2:
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    reads = []
    archive._db.set_authorizer(authorize)
    with pytest.raises(sqlite3.DatabaseError):
        asyncio.run(archive.rag_search("python", kinds=["ltm"], top_k=3))


def test_active_note_search_is_scoped_dated_and_paged(
    archive: rag.RAGMemoryManager,
) -> None:
    """Page only active global notes and apply the source date before a save date."""
    from memory_tools import SearchNotesTool

    for i, (scope, guild, channel, kind) in enumerate(
        (
            ("guild:20", "20", "", "ltm"),
            ("global", "", "13", "ltm"),
            ("user:31", "", "", "entity"),
            ("global", "", "", "ltm_revision"),
        )
    ):
        archive._db.execute(
            "INSERT INTO vectors(id,kind,scope,guild_id,channel_id,content,timestamp,created_at) VALUES(?,?,?,?,?,'Marigold private','',800)",
            (f"other{i}", kind, scope, guild, channel),
        )
    bot = _bot(
        archive, {"long_term_memory_enabled": True, "long_term_memory_max_items": 1}
    )
    tool = SearchNotesTool(bot)
    first = asyncio.run(tool.execute(_message(), query="Marigold"))
    assert "3 literal matches" in first and "offset=1" in first
    assert "private" not in first
    second = asyncio.run(tool.execute(_message(), query="marigold", offset=1))
    assert "source 2026-12-17" in second and "namesake" in second
    assert "namesake" in asyncio.run(
        tool.execute(_message(), query="marigold", before="2026-12-18")
    )
    last = asyncio.run(tool.execute(_message(), query="marigold", before="2026-11-01"))
    assert "saved 2026-10-15" in last and "offset=" not in last
    assert "0 literal matches" in asyncio.run(
        tool.execute(_message(), query="lemongrass")
    )
    archive._embed_for_query.assert_not_awaited()


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"query": "a", "offset": -1},
        {"query": "a", "offset": True},
        {"query": "a", "before": "2026-02-31"},
        {"query": "a", "before": "2026-1-2"},
    ],
)
def test_invalid_note_search_cannot_start_a_read(params: dict) -> None:
    """Malformed dates and offsets must produce a tool error."""
    from memory_tools import SearchNotesTool

    bot = _bot(None, {"long_term_memory_enabled": True})
    assert asyncio.run(SearchNotesTool(bot).execute(_message(), **params)).startswith(
        "Error:"
    )
    bot._control["long_term_memory_max_items"] = 0
    assert "off" in asyncio.run(
        SearchNotesTool(bot).execute(_message(), query="Marigold")
    )


def test_cosine_never_allocates_a_full_float64_matrix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bound intermediate storage. Check row positions, invalid blobs and both extremes of float32."""
    dim = 1536
    rng = np.random.default_rng(42)
    query = rag.validate_embedding(rng.normal(size=dim), dim)
    values = rng.standard_normal((391, dim), dtype=np.float32)
    values[8, 1] = np.inf
    values[23, 3] = np.nan
    values[70] = 0
    values[150] = np.finfo(np.float32).max
    values[272] = np.finfo(np.float32).tiny
    blobs = [row.tobytes() for row in values]
    blobs[12] = None
    blobs[80] = b"wrong"
    expected = np.full(len(values), np.nan, dtype=np.float32)
    for i, row in enumerate(values.astype(np.float64)):
        if i not in (8, 12, 23, 70, 80):
            expected[i] = np.dot(row / np.linalg.norm(row), query)
    data_sizes = []
    original = np.frombuffer

    def track(data: bytes, **kwargs: object) -> np.ndarray:
        """Record actual matrix input sizes, including the partial final chunk."""
        data_sizes.append(len(data))
        return original(data, **kwargs)

    monkeypatch.setattr(np, "frombuffer", track)
    actual = rag._stored_similarities(blobs, query, dim)
    np.testing.assert_allclose(actual, expected, rtol=1e-6, atol=1e-8, equal_nan=True)
    assert actual.dtype == np.float32
    assert max(data_sizes) <= 128 * dim * 4 and len(data_sizes) == 4


@pytest.mark.parametrize(
    ("question", "winner"),
    [
        ("What did Marigold do in October?", "saved 2026-10-15"),
        ("What did Marigold do in December?", "source 2026-12-17"),
    ],
)
def test_named_month_survives_a_slow_refresh(
    archive: rag.RAGMemoryManager, question: str, winner: str
) -> None:
    """Rank the current name and month even while last turn's vector points at Python."""
    msg = _message()
    msg.guild = SimpleNamespace(id=20)
    bot = _bot(
        archive,
        {
            "long_term_memory_enabled": True,
            "entity_memory_enabled": False,
            "long_term_memory_max_items": 1,
        },
    )
    bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
    warm = np.eye(8, dtype=np.float32)[0]
    bot._warm_query_vectors = OrderedDict({("123", "456"): (warm, time.monotonic())})
    archive.cached_embedding = lambda text: None
    refresh = asyncio.Event()

    async def blocked(text: str) -> np.ndarray:
        """Only the independent background refresh waits for the endpoint."""
        override = rag.QUERY_VECTOR_OVERRIDE.get()
        if override is not None and override[0] == text:
            return override[1]
        refresh.set()
        await asyncio.Event().wait()
        raise AssertionError("the refresh should be cancelled")

    async def run() -> str:
        """The foreground call must complete without waiting for the refresh."""
        archive._embed_for_query = blocked
        messages = await asyncio.wait_for(
            DameCurieBot._build_messages(bot, msg, question), timeout=2
        )
        await asyncio.wait_for(refresh.wait(), timeout=1)
        assert rag.QUERY_VECTOR_OVERRIDE.get() is None
        return "\n".join(m["content"] for m in messages)

    prompt = asyncio.run(run())
    assert winner in prompt and "1 long-term note" in prompt
    assert "ranked for an earlier message" in prompt
    assert "Python discussion" not in prompt


@pytest.mark.parametrize("fails", [False, True])
def test_old_refresh_cannot_undo_a_new_hit(
    archive: rag.RAGMemoryManager, fails: bool
) -> None:
    """Resolve the newer embedding before the old question returns."""
    key = ("123", "456")
    bot = _bot(archive)
    bot._warm_query_vectors = OrderedDict({key: ("original", time.monotonic())})
    archive.cached_embedding = lambda text: "latest" if text == "new" else None
    archive.query_embedding_gap = lambda: "late timeout"
    release = asyncio.Event()
    entered = asyncio.Event()

    async def delayed(text: str) -> str | None:
        """Simulate an earlier slow miss."""
        entered.set()
        await release.wait()
        return None if fails else "stale"

    async def run() -> None:
        """The cached question completes while the request is still in flight."""
        archive._embed_for_query = delayed
        old = await DameCurieBot._prepare_turn_query_vector(bot, _message(), "old")
        assert old is not None
        rag.QUERY_VECTOR_OVERRIDE.reset(old[1])
        await asyncio.wait_for(entered.wait(), timeout=1)
        await DameCurieBot._prepare_turn_query_vector(bot, _message(), "new")
        release.set()
        await asyncio.sleep(0)

    asyncio.run(run())
    assert bot._warm_query_vectors[key][0] == "latest"
    assert key not in getattr(bot, "_warm_refresh_failures", {})
    if fails:
        assert "late timeout" in bot._failure_notices.pending("123")[1]


@pytest.mark.parametrize("direct", [True, False])
def test_topic_recall_finds_the_matching_passage_after_154_posts(
    archive: rag.RAGMemoryManager, direct: bool
) -> None:
    """Find an old correction without a name. Omit a copy from another room and a downvoted note."""
    msg = _message()
    msg.guild = SimpleNamespace(id=20)
    bot = _bot(
        archive,
        {
            "long_term_memory_enabled": True,
            "entity_memory_enabled": False,
            "memory_history_messages": 40,
        },
    )
    bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
    archive.cached_embedding = lambda text: None
    warm = np.eye(8, dtype=np.float32)[0]
    bot._warm_query_vectors = OrderedDict({("123", "456"): (warm, time.monotonic())})
    db = archive._db
    old = ("İ " * 350) + "The brass token moved to the cracked teapot." + " x" * 400
    other = "The brass token moved to a different room."
    rows = [
        ("123", old, 1, 0),
        ("42", other, 1, 0),
        ("123", "The brass token is a red herring.", 1, 1),
    ]
    rows += [("123", f"Today we counted the arrivals {i}", 0, 0) for i in range(154)]
    with db:
        db.execute("BEGIN")
        db.executemany(
            "INSERT INTO vectors (id,kind,content,embedding,embedding_backend,timestamp,created_at,guild_id,channel_id,author,author_id,downvotes) VALUES (?,'message',?,?,?,'2026-12-17T15:00:00Z',?,'20',?,'Lemon','424',?)",
            [
                (
                    str(5001 + i),
                    text,
                    np.eye(8, dtype=np.float32)[axis].tobytes(),
                    archive.embedding_backend,
                    5001 + i,
                    channel,
                    down,
                )
                for i, (channel, text, axis, down) in enumerate(rows)
            ],
        )
    question = (
        "Where did we leave the brass token?"
        if direct
        else "Did we get any arrivals today?"
    )
    prompt = asyncio.run(DameCurieBot._build_messages(bot, msg, question))
    text = "\n".join(row["content"] for row in prompt)
    assert ("brass token moved to the cracked teapot." in text) is direct
    assert other not in text and "red herring" not in text
    assert "Today we counted the arrivals 153" in text
    if direct:
        assert "[...]" in text
        assert (
            text.index("cracked teapot")
            < text.index("Recent relevant messages (background):") + 400
        )


def test_new_text_cannot_contaminate_other_rooms(archive: rag.RAGMemoryManager) -> None:
    """With a warm vector and no eligible text evidence, preserve the semantic result order."""
    from note_recall import NoteQuery

    archive._db.execute(
        "UPDATE vectors SET content='under the northern bridge' WHERE id='50'"
    )
    hits = asyncio.run(
        archive.rag_search(
            "python",
            kinds=["message", "bot_output"],
            guild_id="20",
            channel_id="123",
            exact_guild=True,
            note_query=NoteQuery("northern bridge", set(), set()),
        )
    )
    assert all("topic_anchor" not in row for row in hits)
