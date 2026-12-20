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
    monkeypatch.setattr("config.Config.EMBED_DIM", 8)
    monkeypatch.setattr("config.Config.ENABLE_RAG", True)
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
    assert "Global notes (summaries" in text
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
    from memory_tools import SearchNotesTool

    tool = SearchNotesTool(_bot(archive, {"long_term_memory_enabled": True}))
    report = asyncio.run(tool.execute(_message(), query="Marigold"))
    assert "1 literal match." in report and "[downvoted]" in report
    db.execute("UPDATE vectors SET embedding_backend='obsolete' WHERE id='n1'")
    with pytest.raises(ValueError, match="negative feedback"):
        archive.find_global_notes("marigold")


@pytest.mark.parametrize(
    "case",
    ["match", "unrelated", "one term", "threshold", "downvote", "negative", "revision", "excluded", "ordinary", "scoped"],
)
def test_one_applicable_lesson_can_survive_a_crowded_archive(
    archive: rag.RAGMemoryManager, case: str
) -> None:
    """Keep feedback, relevance and the configured cap even when generic notes dominate the vector ranking."""
    from note_recall import NoteQuery

    text = "Please convert a diagram to a poster."
    if case == "unrelated":
        text = "Please display the price list."
    if case == "one term":
        text = "Which diagram is this?"
    vector = np.array([0.5, 0, 0, 0, 0, 0, 0, 0.866], dtype=np.float32).tobytes()
    db = archive._db
    for i in range(2):
        db.execute(
            "UPDATE vectors SET kind=?,metadata=?,content=?,embedding=?,downvotes=? WHERE id=?",
            (
                "ltm_revision" if case == "revision" else "ltm",
                json.dumps({"source": "manage_note" if case == "ordinary" else "tool_lesson"}),
                f"Diagram export method {i}. Size the poster before printing.",
                vector, int(case == "downvote"), f"n{i}",
            ),
        )
    if case == "negative":
        db.execute(
            "INSERT INTO vectors(id,kind,content,embedding,embedding_backend,timestamp,created_at) "
            "SELECT 'neg','negative','bad',embedding,embedding_backend,timestamp,created_at FROM vectors WHERE id='n0'"
        )
    if case == "scoped":
        db.execute("UPDATE vectors SET scope='user:99' WHERE id IN ('n0','n1')")
    hits = asyncio.run(
        archive.rag_search(
            "unrelated previous exchange",
            kinds=["ltm"],
            top_k=3,
            min_similarity=0.8 if case == "threshold" else 0.2,
            exclude_ids={"n0", "n1"} if case == "excluded" else set(),
            note_query=NoteQuery(text, set(), set()),
        )
    )
    assert len({hit["id"] for hit in hits}) == len(hits) == 3
    if case == "match":
        assert hits[0]["lesson_match"] and hits[0]["id"] in {"n0", "n1"}
        hits = hits[1:]
    assert all("Python" in hit["content"] for hit in hits)


def test_lessons_do_not_take_speaker_priority(archive: rag.RAGMemoryManager) -> None:
    """A person's name can also name a tool. Keep unrelated methods below the similarity cutoff."""
    from note_recall import NoteQuery

    archive._db.execute("UPDATE vectors SET author='Blender' WHERE id='50'")
    archive._db.execute(
        "UPDATE vectors SET metadata=?, content='Blender preview method ' || id WHERE id IN ('n0','n1')",
        (json.dumps({"source": "tool_lesson"}),),
    )
    archive._db.execute("UPDATE vectors SET content='Blender introduced the club.' WHERE id='n2'")
    hits = asyncio.run(
        archive.rag_search(
            "python", kinds=["ltm"], guild_id="20", top_k=3, min_similarity=0.8,
            note_query=NoteQuery("Blender?", set(), set()),
        )
    )
    assert hits[0]["id"] == "n2" and hits[0]["subject_match"]
    assert len(hits) == 3 and all("Python" in hit["content"] for hit in hits[1:])


@pytest.mark.parametrize("warm", [False, True])
def test_a_relevant_lesson_survives_the_final_note_limit(
    archive: rag.RAGMemoryManager, warm: bool
) -> None:
    """Keep the live topic in the prompt when the previous exchange still determines vector similarity."""
    msg = _message()
    bot = _bot(archive, {
        "long_term_memory_enabled": True, "entity_memory_enabled": False, "long_term_memory_max_items": 1,
    })
    bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
    bot._store_warm_query_vector = DameCurieBot._store_warm_query_vector.__get__(bot)
    archive._db.execute(
        "UPDATE vectors SET content=?,metadata=?,embedding=? WHERE id='n0'",
        (
            "For poster export, size the canvas before rendering.",
            json.dumps({"source": "tool_lesson"}),
            np.array([0.5, 0, 0, 0, 0, 0, 0, 0.866], dtype=np.float32).tobytes(),
        ),
    )
    if warm:
        previous = np.eye(8, dtype=np.float32)[0]
        bot._warm_query_vectors = OrderedDict({("123", "456"): (previous, time.monotonic())})
        archive.cached_embedding = lambda text: None
    messages = asyncio.run(DameCurieBot._build_messages(bot, msg, "Can you export the poster?"))
    prompt = "\n".join(m["content"] for m in messages)
    assert ("ranked for an earlier message" in prompt) == warm
    assert "[your lesson] For poster export" in prompt
    assert "1 long-term note" in prompt and "Python discussion" not in prompt


def test_missing_vector_cannot_be_a_false_literal_miss(
    archive: rag.RAGMemoryManager,
) -> None:
    """Keep feedback intact and explain why the lookup cannot finish."""
    from memory_tools import SearchNotesTool

    db = archive._db
    db.execute("UPDATE vectors SET embedding=NULL WHERE id='n0'")
    tool = SearchNotesTool(_bot(archive, {"long_term_memory_enabled": True}))
    assert "1 literal match" in asyncio.run(tool.execute(_message(), query="rules"))
    db.execute(
        "INSERT INTO vectors(id,kind,content,embedding,embedding_backend,timestamp,created_at) "
        "SELECT 'neg','negative','bad',embedding,embedding_backend,timestamp,created_at FROM vectors WHERE id='n1'"
    )
    with pytest.raises(ValueError, match="negative feedback.*embedding"):
        asyncio.run(tool.execute(_message(), query="rules"))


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
            < text.index("Related posts (selected excerpts):") + 400
        )


@pytest.mark.parametrize("by_id", [False, True])
@pytest.mark.parametrize("elsewhere", [False, True])
@pytest.mark.parametrize("busy", [False, True])
def test_speaker_words_beat_newer_paraphrases_after_a_topic_change(
    archive: rag.RAGMemoryManager, by_id: bool, elsewhere: bool, busy: bool,
) -> None:
    """A speaker plus a topic can find the original outside the recent transcript."""
    from test_channel_search import room

    msg = _message()
    msg.guild = SimpleNamespace(id=20, me=object())
    forum = room(32)
    msg.guild.text_channels = [forum]
    msg.channel_mentions = [forum] if elsewhere else []
    msg.mentions = [SimpleNamespace(id=84, display_name="Fern")] if by_id else []
    bot = _bot(archive, {
        "entity_memory_enabled": False, "long_term_memory_enabled": True, "memory_history_messages": 5,
    })
    bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
    bot._in_blacklisted_place = lambda place: False
    bot._store_warm_query_vector = DameCurieBot._store_warm_query_vector.__get__(bot)
    raw = np.eye(8, dtype=np.float32)
    target = "32" if elsewhere else "123"
    rows = [("410", "84", "Fern", "I'll bring the mug with the chip.", 1)]
    rows.extend((str(i), "1", "Queen", "Fern promised a chipped mug. A chip.", 0) for i in range(411, 423))
    rows.append(("423", "84", "Fern", "Is the chip still there?", 1))
    rows.append(("424", "84", "Fern", "Can we go sailing?", 1))
    if busy:
        rows.extend((str(i), "45", "Joy", "A different topic.", 0) for i in range(425, 490))
    archive._db.executemany(
        "INSERT INTO vectors (id,kind,content,embedding,embedding_backend,timestamp,created_at,"
        "guild_id,channel_id,author,author_id,source,metadata) "
        "VALUES (?,'bot_output',?,?,?,'2026-10-12T12:00:00Z',?,'20',?,?,?,'bot',?)",
        [(mid, text, raw[axis].tobytes(), archive.embedding_backend, int(mid), target, name, uid,
          json.dumps({"author_is_bot": True})) for mid, uid, name, text, axis in rows],
    )
    source = "<@84>" if by_id else "Fern"
    prompt = asyncio.run(DameCurieBot._build_messages(bot, msg, f"What did {source} say about the chip?"))
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model", extra_body=settings)
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    asyncio.run(provider.generate_response(prompt))
    payload = json.loads(json.dumps(provider._session.payloads[0]))
    assert payload == {"model": "model", "messages": prompt, **settings}
    text = "\n".join(row["content"] for row in payload["messages"])
    assert text.count("I'll bring the mug with the chip.") == 1
    line = next(line for line in text.splitlines() if "the mug with the chip" in line)
    assert "Fern(84) [bot]" in line and "post 410" in line
    assert ("in <#32>" in line) is elsewhere
    if elsewhere:
        for rooms, blocked in (([], False), ([forum, room(33)], False), ([forum], True)):
            msg.channel_mentions = rooms
            bot._in_blacklisted_place = lambda place, blocked=blocked: blocked
            another = asyncio.run(DameCurieBot._build_messages(bot, msg, f"What did {source} say about the chip?"))
            assert "the mug with the chip" not in str(another)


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


@pytest.mark.parametrize("at_end", [True, False])
def test_topic_preview_keeps_the_matching_line_when_it_fits(at_end: bool) -> None:
    """A long preamble or footer must not displace a short matching passage."""
    from note_recall import topic_excerpt

    line = "Galatea " + "with painted stars " * 11 + "sounds the foghorn at midnight."
    filler = "İ" * 330
    post = f"{filler}\n{line}" if at_end else f"{line}\n{filler}"
    excerpt = topic_excerpt(post, "galatea" if at_end else "midnight", 300)
    assert line in excerpt
    from context_tokens import token_count

    assert token_count(excerpt) <= 300 and "[...]" in excerpt


@pytest.mark.parametrize(
    "query,matched",
    [
        ("I will be late today", False),
        ("Will it rain?", False),
        ("Who is Will?", True),
        ("will minecraft", True),
        ("will", True),
        ("<@180000000000000031>", True),
    ],
)
def test_short_display_name_needs_independent_evidence(
    archive: rag.RAGMemoryManager, query: str, matched: bool
) -> None:
    """Do not mistake an ordinary verb for a player in unrelated chat."""
    from note_recall import NoteQuery

    db = archive._db
    db.execute("UPDATE vectors SET author='Will' WHERE id='50'")
    db.execute(
        "UPDATE vectors SET content='Will runs the Minecraft server.' WHERE id='n0'"
    )
    hits = asyncio.run(
        archive.rag_search(
            "python",
            kinds=["ltm"],
            guild_id="20",
            channel_id="123",
            min_similarity=0.8,
            note_query=NoteQuery(query, set(), set()),
        )
    )
    assert any(hit["id"] == "n0" for hit in hits) is matched


def test_newest_display_name_and_an_unrelated_mention(
    archive: rag.RAGMemoryManager,
) -> None:
    """Historical nicknames cannot seize slots. An unrelated ping must not hide a second subject."""
    from note_recall import NoteQuery

    db = archive._db
    db.execute(
        "INSERT INTO vectors (id,kind,author_id,author,guild_id,channel_id,content,timestamp,created_at) VALUES('51','bot_output','180000000000000031','Parsley','20','32','New name','2026-10-13T12:00:00Z',2)"
    )
    db.execute(
        "INSERT INTO vectors (id,kind,author_id,author,guild_id,channel_id,content,timestamp,created_at) VALUES('52','message','1122','Alice','20','32','hello','2026-10-13T12:00:00Z',3)"
    )
    db.execute("UPDATE vectors SET content='Parsley greets new bots.' WHERE id='n1'")
    for name in ("Marigold", "Parsley"):
        hits = asyncio.run(
            archive.rag_search(
                "python",
                kinds=["ltm"],
                guild_id="20",
                channel_id="123",
                min_similarity=0.8,
                note_query=NoteQuery(f"<@1122> what did {name} say?", {"1122"}, set()),
            )
        )
        assert [hit["id"] for hit in hits if hit.get("subject_match")] == (
            ["n1"] if name == "Parsley" else []
        )
    old = asyncio.run(
        archive.rag_search(
            "python",
            kinds=["ltm"],
            guild_id="20",
            channel_id="123",
            min_similarity=0.8,
            note_query=NoteQuery("Who is Marigold?", set(), set()),
        )
    )
    assert not any(hit.get("subject_match") for hit in old)


def test_date_evidence_cannot_outweigh_a_specific_topic(
    archive: rag.RAGMemoryManager,
) -> None:
    """A month can be an ordinary word too."""
    from note_recall import NoteQuery

    db = archive._db
    db.execute(
        "UPDATE vectors SET content='Marigold may prefer blue.',timestamp='2026-05-01T10:00:00Z' WHERE id='n0'"
    )
    db.execute(
        "UPDATE vectors SET content='Marigold reviewed the firmware fix.' WHERE id='n1'"
    )
    hits = asyncio.run(
        archive.rag_search(
            "python",
            kinds=["ltm"],
            guild_id="20",
            channel_id="123",
            min_similarity=0.8,
            note_query=NoteQuery("Marigold may know the firmware fix", set(), set()),
        )
    )
    assert hits[0]["id"] == "n1"


def test_direct_candidate_work_is_bounded(
    archive: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared name with hundreds of notes must not trigger hundreds of feedback checks."""
    from note_recall import NoteQuery

    db = archive._db
    db.execute(
        "INSERT INTO vectors(id,kind,content,embedding,embedding_backend,timestamp,created_at) SELECT 'neg','negative','bad',embedding,embedding_backend,timestamp,created_at FROM vectors WHERE id='n2'"
    )
    db.executemany(
        "INSERT INTO vectors(id,kind,scope,content,embedding,embedding_backend,timestamp,created_at) SELECT ?,kind,scope,content||?,embedding,embedding_backend,timestamp,created_at FROM vectors WHERE id='n0'",
        [(f"topic-{i}", str(i)) for i in range(500)],
    )
    count = 0
    original = rag.validate_embedding

    def validate(blob: np.ndarray, dimension: int) -> np.ndarray:
        """Count vector validation work on the calling thread."""
        nonlocal count
        count += 1
        return original(blob, dimension)

    monkeypatch.setattr(rag, "validate_embedding", validate)
    hits = asyncio.run(
        archive.rag_search(
            "python",
            kinds=["ltm"],
            guild_id="20",
            channel_id="123",
            top_k=3,
            min_similarity=0.8,
            note_query=NoteQuery("Who is Marigold?", set(), set()),
        )
    )
    assert len(hits) == 3 and hits[0].get("subject_match")
    assert count <= 20


@pytest.mark.parametrize(
    "column,value", [("metadata", "not json"), ("timestamp", "wrong time")]
)
def test_one_invalid_date_or_record_keeps_valid_evidence_visible(
    archive: rag.RAGMemoryManager, column: str, value: str
) -> None:
    """The failed record reports its own cause. A valid note about the same speaker still reaches chat."""
    msg = _message()
    msg.guild = SimpleNamespace(id=20)
    bot = _bot(
        archive, {"long_term_memory_enabled": True, "entity_memory_enabled": False}
    )
    bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
    archive._db.execute(f"UPDATE vectors SET {column}=? WHERE id='n0'", (value,))
    messages = asyncio.run(DameCurieBot._build_messages(bot, msg, "Who is Marigold?"))
    text = "\n".join(m["content"] for m in messages)
    assert "Marigold reminded us of her namesake" in text
    assert "saved note n0" in text and "Error:" in text
    assert "explained rules" not in text


def test_late_retry_cannot_put_older_evidence_first(
    archive: rag.RAGMemoryManager,
) -> None:
    """Use source dates for order. Interpret legacy timestamps as UTC."""
    from note_recall import note_time

    assert note_time("2026-10-25T01:02:03") == note_time("2026-10-25T01:02:03Z")
    archive._db.execute(
        "UPDATE vectors SET created_at=10000,timestamp='2026-12-19T13:02:00Z',metadata=? WHERE id='n0'",
        (json.dumps({"source_timestamp": "2026-10-15T13:02:00Z"}),),
    )
    hits = archive.find_global_notes("Marigold")
    assert [row["id"] for row in hits] == ["n2", "n1", "n0"]


@pytest.mark.parametrize("reason", ["ambiguous", "rename", "downvote", "blocked", "feedback", "ordinary"])
def test_speaker_match_requires_current_independent_evidence(
    archive: rag.RAGMemoryManager, reason: str,
) -> None:
    """An ID can disambiguate a speaker. It cannot restore a disallowed or downvoted source."""
    from note_recall import NoteQuery

    uid = "180000000000000031"
    db = archive._db
    vector = np.eye(8, dtype=np.float32)[1].tobytes()
    db.execute(
        "UPDATE vectors SET author='Will',embedding=?,embedding_backend=?, content='The seagull flew away.' WHERE id='50'",
        (vector, archive.embedding_backend),
    )
    if reason in {"ambiguous", "rename"}:
        db.execute(
            "INSERT INTO vectors (id,kind,author_id,author,guild_id,channel_id,content,timestamp,created_at) "
            "VALUES('51','bot_output',?,?,'20','32','Another sentence.','2026-10-13T12:00:00Z',2)",
            (uid, "Cashew") if reason == "rename" else ("876", "Will"),
        )
    if reason == "blocked":
        archive._summary_input_allowed = lambda g, c, u, mid: mid != "50"
    if reason == "downvote":
        db.execute("UPDATE vectors SET downvotes=1 WHERE id='50'")
    if reason == "feedback":
        db.execute(
            "INSERT INTO vectors (id,kind,content,timestamp,created_at,embedding_backend,embedding) VALUES ('n','negative','example','',3,?,?)",
            (archive.embedding_backend, vector),
        )

    def find(text: str) -> list[dict]:
        """Run the same literal ranking and feedback filter as the Discord turn."""
        return asyncio.run(archive.rag_search(
            "python", kinds=["message", "bot_output"], guild_id="20", channel_id="123", exact_guild=True,
            min_similarity=0.8, note_query=NoteQuery(text, set(), set(), "32"),
        ))

    name = "I will feed a seagull" if reason == "ordinary" else "Ask Will about the seagull"
    assert not find(name)
    assert bool(find(f"Ask {uid} about the seagull")) is (reason in {"ambiguous", "rename", "ordinary"})


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Where was the cracked teapot before we moved to <#32>?", ["200"]),
        ("Can Fern tell me about the mug?", ["201"]),
        ("Can Fern tell me about the ship?", []),
    ],
)
def test_topic_recall_needs_evidence_beyond_the_request(
    archive: rag.RAGMemoryManager, question: str, expected: list[str]
) -> None:
    """A room mention alone keeps local topic recall. A speaker can identify a three-letter topic."""
    from note_recall import NoteQuery

    rows = [
        ("200", "The cracked teapot is upstairs."),
        ("201", "I found the mug in the attic."),
        ("202", "I can tell you tomorrow."),
    ]
    archive._db.executemany(
        "INSERT INTO vectors (id,kind,content,embedding,embedding_backend,timestamp,created_at,"
        "guild_id,channel_id,author,author_id,source) "
        "VALUES (?,'message',?,?,?,'2026-10-12T12:00:00Z',?,'20','123','Fern','84','user')",
        [(mid, text, np.eye(8, dtype=np.float32)[1].tobytes(), archive.embedding_backend, int(mid))
         for mid, text in rows],
    )
    query = NoteQuery(question, set(), set(), "32" if "<#32>" in question else "")
    hits = asyncio.run(archive.rag_search(
        "python", kinds=["message", "bot_output"], guild_id="20", channel_id="123", exact_guild=True,
        min_similarity=0.8, note_query=query,
    ))
    assert [row["id"] for row in hits] == expected


@pytest.mark.parametrize("leading", ["123", "Straße "])
def test_multiline_excerpt_includes_the_whole_literal_hit(leading: str) -> None:
    """A search match can span a line break and include an expanding casefold."""
    from context_tokens import token_count
    from note_recall import topic_excerpt

    phrase = "START\nStraße " + "123" * 24
    body = leading * 145 + phrase + " tail" * 400
    result = topic_excerpt(body, phrase.upper(), 160)
    assert phrase in result
    assert token_count(result) <= 160
