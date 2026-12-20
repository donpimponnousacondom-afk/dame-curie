"""Offline regressions for embedding identity, validation and resumable maintenance."""

import asyncio
import hashlib
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

import doctor
import rag_maintenance
import rag_memory as rag


class UnmockedNetwork(BaseException):
    pass


class Reply:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def json(self):
        if isinstance(self.payload, BaseException):
            raise self.payload
        return self.payload

    async def text(self):
        raise AssertionError("response bodies must not reach diagnostics")


class Transport:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return next(self.replies)


@pytest.fixture(autouse=True)
def embedding_config(monkeypatch):
    monkeypatch.setattr("config.Config.EMBED_DIM", 8)
    monkeypatch.setattr("config.Config.EMBED_MODEL", "test-model-a")
    monkeypatch.setattr("config.Config.EMBED_BASE_URL", "http://embedding.invalid/api/embed")
    monkeypatch.setattr("config.Config.EMBED_API_KEY", "")
    monkeypatch.setattr("config.Config.ENABLE_RAG", True)

    def forbidden_http(*args, **kwargs):
        raise UnmockedNetwork("unmocked embedding network request")

    monkeypatch.setattr(rag.aiohttp, "ClientSession", forbidden_http)


@pytest.fixture
def memory(tmp_path):
    manager = rag.RAGMemoryManager(str(tmp_path))
    yield manager
    manager._db.close()


def vector(dimension=8, index=0):
    values = [0.0] * dimension
    values[index] = 1.0
    return values


def insert(
    manager,
    row_id="fact",
    text="a durable synthetic fact",
    kind="ltm",
    blob=None,
    backend="",
):
    manager._db.execute(
        "INSERT INTO vectors (id, kind, content, embedding, embedding_backend, timestamp, created_at) "
        "VALUES (?, ?, ?, ?, ?, '', 1)",
        (row_id, kind, text, blob, backend),
    )


def install_transport(monkeypatch, *replies):
    transport = Transport(replies)
    monkeypatch.setattr(rag.aiohttp, "ClientSession", lambda: transport)
    return transport


@pytest.mark.parametrize(
    "values",
    [
        [],
        [1.0] * 7,
        [[1.0]] * 8,
        [float("nan")] * 8,
        [float("inf")] * 8,
        [float("-inf")] * 8,
        [0.0] * 8,
        ["1"] * 8,
        [True] * 8,
        [True] + [1.0] * 7,
        [None] * 8,
        [1e100] * 8,
    ],
)
def test_response_rejects_invalid_vectors(values):
    with pytest.raises(ValueError):
        rag.validate_embedding_response({"embeddings": [values]}, 8)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"error": "private server detail", "embeddings": [vector()]},
        {"embeddings": [vector(), vector()]},
        {"data": [{"embedding": vector()}, {"ignored": True}]},
        {"data": [{"embedding": vector(), "index": 1}]},
        {"data": [{"embedding": vector(), "index": False}]},
    ],
)
def test_response_rejects_partial_or_ambiguous_wrappers(payload):
    with pytest.raises(ValueError):
        rag.validate_embedding_response(payload, 8)


def test_legacy_vectors_and_cache_are_never_adopted(tmp_path, monkeypatch):
    memory = rag.RAGMemoryManager(str(tmp_path))
    content = "a durable synthetic fact"
    blob = rag._embedding_to_blob(np.array(vector(), dtype=np.float32))
    insert(memory, text=content, blob=blob)
    memory._db.execute("DROP INDEX idx_visible_vectors")
    memory._db.execute("ALTER TABLE vectors DROP COLUMN embedding_backend")
    memory._db.execute("ALTER TABLE embed_cache DROP COLUMN backend")
    memory._db.execute(
        "INSERT INTO embed_cache VALUES (?, 8, ?, 0, 0, 0)",
        (hashlib.sha256(content.encode()).hexdigest(), blob),
    )
    memory._db.close()
    reopened = rag.RAGMemoryManager(str(tmp_path))
    assert reopened.embedding_status()["stale"] == 1
    assert reopened._db.execute("SELECT content, embedding FROM vectors").fetchone()[
        :
    ] == (content, blob)
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector(index=1)]}))
    actual = asyncio.run(reopened._embed(content))
    assert np.array_equal(actual, vector(index=1))
    assert len(transport.calls) == 1
    reopened._db.close()


def test_current_cache_survives_restart_and_endpoint_outage(tmp_path, monkeypatch):
    first = rag.RAGMemoryManager(str(tmp_path))
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    expected = asyncio.run(first._embed("cached synthetic text"))
    first._db.close()
    second = rag.RAGMemoryManager(str(tmp_path))
    second._embed_endpoint_down_until = float("inf")
    assert np.array_equal(asyncio.run(second._embed("cached synthetic text")), expected)
    assert len(transport.calls) == 1
    second._db.close()


@pytest.mark.parametrize(
    "payload,status,reason",
    [
        ({"embeddings": [[float("nan")] * 8]}, 200, "invalid embedding response"),
        ({"embeddings": [[1.0] * 7]}, 200, "invalid embedding response"),
        ({"data": []}, 200, "invalid embedding response"),
        (ValueError("private malformed payload"), 200, "invalid embedding response"),
        ({"error": "private server detail"}, 503, "HTTP 503"),
        (None, None, "DAME_CURIE_EMBED_MODEL not configured"),
    ],
)
def test_failure_breaker_recovers_and_clears_query_cooldown(
    memory, monkeypatch, caplog, payload, status, reason
):
    clock = [100.0]
    monkeypatch.setattr(rag.time, "monotonic", lambda: clock[0])
    model = memory.embed_model
    if payload is None:
        # A missing setting is named as the cause, not as an invalid response.
        memory.embed_model = ""
        transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    else:
        transport = install_transport(
            monkeypatch, Reply(payload, status), Reply({"embeddings": [vector()]})
        )
    failed_calls = 0 if payload is None else 1
    assert asyncio.run(memory._embed("failed text")) is None
    assert asyncio.run(memory._embed("suppressed text")) is None
    assert len(transport.calls) == failed_calls
    assert f"Embedding failed ({reason}" in caplog.text
    memory.embed_model = model
    memory._query_embed_disabled_until = 1000
    clock[0] += memory._embedding_config.EMBED_ENDPOINT_COOLDOWN_SECONDS + 1
    assert asyncio.run(memory._embed("recovery text")) is not None
    assert memory._embed_endpoint_down_until == 0
    assert memory._query_embed_disabled_until == 0
    assert len(transport.calls) == failed_calls + 1
    assert "private" not in caplog.text
    assert memory._db.execute("SELECT COUNT(*) FROM embed_cache").fetchone()[0] == 1


def test_queued_requests_recheck_breaker_after_semaphore(memory, monkeypatch):
    transport = install_transport(monkeypatch, Reply({}, 503))

    async def run():
        await memory._embed_semaphore.acquire()
        tasks = [
            asyncio.create_task(memory._embed(f"queued text {index}"))
            for index in range(5)
        ]
        await asyncio.sleep(0)
        memory._embed_semaphore.release()
        return await asyncio.gather(*tasks)

    assert asyncio.run(run()) == [None] * 5
    assert len(transport.calls) == 1


@pytest.mark.parametrize("fault", ["read", "write", "count", "queued"])
def test_cache_failure_is_visible_without_an_extra_request(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch,
    fault: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """A broken cache cannot look like a miss or an endpoint failure."""
    text = "A preference for late trains."
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    failures: list[str] = []

    async def run() -> None:
        """Break each storage operation independently of the provider."""
        if fault == "queued":
            async with memory._embed_semaphore:
                task = asyncio.create_task(memory._embed(text))
                await asyncio.sleep(0)
                memory._db.execute("DROP TABLE embed_cache")
            assert await task is None
            return
        if fault == "read":
            memory._db.execute("DROP TABLE embed_cache")
        else:
            if fault == "count":
                assert await memory._embed(text) is not None
            action = "UPDATE" if fault == "count" else "INSERT"
            memory._db.execute(
                f"CREATE TRIGGER stop_cache BEFORE {action} ON embed_cache "
                "BEGIN SELECT RAISE(FAIL, 'cache unavailable'); END"
            )
        assert await memory._embed(text) is None

    with rag.EMBED_FAILURES.set(failures):
        asyncio.run(run())
    cause = "no such table: embed_cache" if fault in {"read", "queued"} else "cache unavailable"
    assert failures and cause in failures[0] and cause in caplog.text
    assert len(transport.calls) == (0 if fault in {"read", "queued"} else 1)
    assert not memory._embed_endpoint_paused()


@pytest.mark.parametrize("dimensions", [None, 8])
def test_shared_fact_and_entity_copy_reuse_one_embedding(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch, dimensions: int | None
) -> None:
    """Keep both rows and send one configured request when both writes miss the cache."""
    text = "A synthetic fact about the speaker."
    memory.embed_request_dimensions = dimensions
    monkeypatch.setattr("config.Config.MAX_BACKGROUND_EMBED_TASKS", 2)
    transport = install_transport(
        monkeypatch, Reply({"embeddings": [vector()]}), Reply({"embeddings": [vector()]})
    )

    async def write_pair() -> tuple[str, str]:
        """Hold the background lane until both writes have checked the empty cache."""
        async with memory._embed_semaphore:
            shared = await memory.add_shared_context(
                {"scope": "user:7", "content": text}
            )
            entity, created = await memory.add_entity_fact("7", text)
            assert created
            await asyncio.sleep(0)
        assert await asyncio.gather(*memory._embed_tasks) == [True, True]
        return shared, entity

    shared, entity = asyncio.run(write_pair())
    expected: dict[str, str | int] = {"model": "test-model-a", "input": text}
    if dimensions is not None:
        expected["dimensions"] = dimensions
    assert [options["json"] for _, options in transport.calls] == [expected]
    rows = memory._db.execute(
        "SELECT id, kind, embedding, embedding_backend FROM vectors"
    )
    blob = np.array(vector(), dtype=np.float32).tobytes()
    assert {tuple(row) for row in rows} == {
        (shared, "shared_context", blob, memory.embedding_backend),
        (entity, "entity", blob, memory.embedding_backend),
    }


def test_queued_cache_hit_rejects_an_edited_copy(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cache hit must still check the copy against its own snapshot."""
    text = "A fact with a pending edit."
    insert(memory, "one", text, "shared_context")
    insert(memory, "copy", text, "entity")
    transport = install_transport(
        monkeypatch, Reply({"embeddings": [vector()]}), Reply({"embeddings": [vector()]})
    )

    async def edit_copy() -> None:
        """Change only the metadata after the copy has read its snapshot."""
        failures: list[str] = []
        async with memory._embed_semaphore:
            first = asyncio.create_task(memory._embed_and_store("one", text))
            with rag.EMBED_FAILURES.set(failures):
                copy = asyncio.create_task(memory._embed_and_store("copy", text))
            await asyncio.sleep(0)
            memory._db.execute("UPDATE vectors SET metadata=NULL WHERE id='copy'")
        assert await asyncio.gather(first, copy) == [True, False]
        assert failures == ["the row changed or was deleted during the request"]

    asyncio.run(edit_copy())
    assert len(transport.calls) == 1
    row = memory._db.execute("SELECT embedding FROM vectors WHERE id='copy'").fetchone()
    assert row["embedding"] is None


def test_queued_write_reuses_query_result_after_peer_cancellation(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the query lane free and each waiting write independently cancellable."""
    text = "A query that matches a queued write."
    transport = install_transport(
        monkeypatch, Reply({"embeddings": [vector()]}), Reply({"embeddings": [vector()]})
    )

    async def cancel_one_write() -> None:
        """Run the query while the surviving write still waits for the background lane."""
        async with memory._embed_semaphore:
            first = asyncio.create_task(memory._embed(text))
            second = asyncio.create_task(memory._embed(text))
            await asyncio.sleep(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert np.array_equal(await memory._embed_for_query(text), vector())
        assert np.array_equal(await second, vector())

    asyncio.run(cancel_one_write())
    assert len(transport.calls) == 1


def test_slow_query_embedding_is_logged_with_its_lane_wait(memory, monkeypatch, caplog):
    # A fake clock for rag_memory only: the event loop keeps the real one.
    clock = [100.0]
    monkeypatch.setattr(
        rag, "time", SimpleNamespace(monotonic=lambda: clock[0], time=rag.time.time)
    )

    class SlowReply(Reply):
        async def json(self):
            clock[0] += 2.5
            return await super().json()

    caplog.set_level("INFO", logger=rag.logger.name)
    install_transport(monkeypatch, SlowReply({"embeddings": [vector()]}))
    assert asyncio.run(memory._embed("prompt query", query=True)) is not None
    assert (
        "Query embedding took 2.50s and returned a vector "
        "(query lane wait: 0.00s, 1 chunk(s), 12 chars)"
    ) in caplog.text

    # A background embedding is not logged.
    caplog.clear()
    install_transport(monkeypatch, SlowReply({"embeddings": [vector()]}))
    assert asyncio.run(memory._embed("background text")) is not None
    assert "Query embedding took" not in caplog.text

    # A query that waits for its lane logs that wait. A query that is still
    # waiting when it is cancelled (the 30 s deadline of _embed_for_query) is
    # logged too. Both run in one event loop: a semaphore binds to the first
    # loop that waits on it.
    caplog.clear()
    install_transport(monkeypatch, SlowReply({"embeddings": [vector()]}))

    async def lane_waits():
        await memory._embed_query_semaphore.acquire()
        task = asyncio.create_task(memory._embed("queued query", query=True))
        await asyncio.sleep(0)
        clock[0] += 1.5
        memory._embed_query_semaphore.release()
        assert await task is not None

        await memory._embed_query_semaphore.acquire()
        try:
            task = asyncio.create_task(memory._embed("waiting query", query=True))
            await asyncio.sleep(0)
            clock[0] += 3.0
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            memory._embed_query_semaphore.release()

    asyncio.run(lane_waits())
    assert (
        "Query embedding took 4.00s and returned a vector "
        "(query lane wait: 1.50s, 1 chunk(s), 12 chars)"
    ) in caplog.text
    assert (
        "Query embedding took 3.00s and ended without a vector "
        "(query lane wait: no lane yet, 1 chunk(s), 13 chars)"
    ) in caplog.text


def test_corrupt_vectors_and_cache_cannot_enter_search(memory, monkeypatch):
    content = "valid synthetic fact"
    corrupt = rag._embedding_to_blob(np.array([float("nan")] * 8, dtype=np.float32))
    insert(memory, text=content, blob=corrupt, backend=memory.embedding_backend)
    key = hashlib.sha256(f"{memory.embedding_backend}\0{content}".encode()).hexdigest()
    memory._db.execute(
        "INSERT INTO embed_cache VALUES (?, 8, ?, 0, 0, 0, ?)",
        (key, corrupt, memory.embedding_backend),
    )
    assert memory.embedding_status()["invalid"] == 1
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    assert asyncio.run(memory.rag_search(content, kinds=["ltm"])) == []
    assert len(transport.calls) == 1
    report = asyncio.run(memory.backfill_embeddings())
    assert report["embedded"] == 1
    assert report["counts"]["invalid"] == 0


def test_negative_background_embedding_uses_the_stored_snapshot(memory, monkeypatch):
    embed = AsyncMock(return_value=np.array(vector(), dtype=np.float32))
    monkeypatch.setattr(memory, "_embed", embed)
    content = "synthetic negative example " * 100

    async def run():
        negative_id = await memory.add_negative(content)
        await memory.flush()
        return negative_id

    negative_id = asyncio.run(run())
    row = memory._db.execute(
        "SELECT content, embedding_backend FROM vectors WHERE id=?", (negative_id,)
    ).fetchone()
    assert row["content"] == content[:1500]
    assert row["embedding_backend"] == memory.embedding_backend
    assert embed.call_args.args[0] == content[:1500]


def test_backfill_skips_malformed_web_metadata_without_starving_later_rows(
    memory, monkeypatch
):
    insert(memory, "broken", "synthetic web content", kind="web_result")
    memory._db.execute("UPDATE vectors SET metadata='[]' WHERE id='broken'")
    insert(memory)
    monkeypatch.setattr(
        memory, "_embed", AsyncMock(return_value=np.array(vector(), dtype=np.float32))
    )
    report = asyncio.run(memory.backfill_embeddings())
    assert report["failed"] == 1
    assert report["embedded"] == 1
    assert report["counts"]["total"] == 2


def test_backfill_deadline_leaves_interrupted_row_resumable(memory, monkeypatch):
    insert(memory)

    async def slow_embed(text):
        await asyncio.Event().wait()

    monkeypatch.setattr(memory, "_embed", slow_embed)
    report = asyncio.run(memory.backfill_embeddings(max_seconds=0.01))
    assert report["stopped"] == "deadline"
    assert report["cursor"] == 0
    assert report["counts"]["pending"] == 1
    monkeypatch.setattr(
        memory, "_embed", AsyncMock(return_value=np.array(vector(), dtype=np.float32))
    )
    assert asyncio.run(memory.backfill_embeddings())["embedded"] == 1


def test_cached_backfill_honors_deadline_and_cooperative_cancellation(
    memory, monkeypatch
):
    content = "synthetic cached fact"
    memory._db.execute("BEGIN")
    memory._db.executemany(
        "INSERT INTO vectors (id, kind, content, timestamp, created_at) VALUES (?, 'ltm', ?, '', 0)",
        [(str(index), content) for index in range(5000)],
    )
    memory._db.execute("COMMIT")
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    asyncio.run(memory._embed(content))
    report = asyncio.run(
        memory.backfill_embeddings(limit=5000, batch_size=64, max_seconds=0.01)
    )
    assert report["stopped"] == "deadline"
    assert report["embedded"] < 5000
    pending = report["counts"]["eligible_pending"]
    assert pending > 0
    assert len(transport.calls) == 1

    async def cancel_cached_pass():
        task = asyncio.create_task(memory.backfill_embeddings(limit=5000))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_cached_pass())
    assert memory.embedding_status()["eligible_pending"] == pending
    assert asyncio.run(memory.backfill_embeddings(limit=1))["embedded"] == 1


def test_disabled_rag_never_starts_network_and_keeps_raw_memory(memory, monkeypatch):
    monkeypatch.setattr("config.Config.ENABLE_RAG", False)
    insert(memory)

    async def run():
        coroutine = memory._embed("do not run")
        assert memory._spawn(coroutine) is None
        assert inspect.getcoroutinestate(coroutine) == inspect.CORO_CLOSED
        assert await memory._embed("do not embed") is None
        assert await memory._embed_for_query("do not query") is None
        assert not await memory._embed_and_store("fact", "a durable synthetic fact")
        assert (await memory._embed_pending_all())["stopped"] == "disabled"
        assert (await memory._embed_pending("ltm"))["stopped"] == "disabled"
        assert (await memory.backfill_embeddings())["attempted"] == 0
        await memory.add_to_channel_memory("channel", {"content": "preserved message"})
        assert (
            await memory.store_web_results(
                "query",
                [
                    {
                        "href": "https://example.invalid",
                        "title": "Synthetic title",
                        "body": "Synthetic body",
                    }
                ],
            )
            == 1
        )

    asyncio.run(run())
    assert memory.embedding_status()["total"] == 3
    assert memory.embedding_status()["unembedded"] == 3
    assert not memory._embed_tasks


def test_web_failure_is_preserved_and_backfill_uses_the_same_input(memory, monkeypatch):
    embed = AsyncMock(return_value=None)
    monkeypatch.setattr(memory, "_embed", embed)
    asyncio.run(
        memory.store_web_results(
            "query",
            [
                {
                    "href": "https://example.invalid",
                    "title": "Synthetic title",
                    "body": "Synthetic body",
                }
            ],
        )
    )
    assert memory.embedding_status()["unembedded"] == 1
    initial_input = embed.call_args.args[0]
    embed.return_value = np.array(vector(), dtype=np.float32)
    report = asyncio.run(memory.backfill_embeddings())
    assert report["embedded"] == 1
    assert (
        embed.call_args.args[0]
        == initial_input
        == "Synthetic title\nSynthetic title\nSynthetic body"
    )
    assert (
        memory._db.execute("SELECT content FROM vectors").fetchone()[0]
        == "Synthetic title\nSynthetic body"
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": 10001},
        {"batch_size": 0},
        {"batch_size": 65},
        {"max_seconds": 0},
        {"max_seconds": 601},
        {"max_seconds": float("nan")},
    ],
)
def test_backfill_bounds_are_enforced(memory, kwargs):
    with pytest.raises(ValueError):
        asyncio.run(memory.backfill_embeddings(**kwargs))


def test_cli_status_is_read_only_secret_free_and_requires_explicit_db(
    memory, capsys, tmp_path
):
    insert(memory, text="PRIVATE SYNTHETIC FACT MUST NEVER APPEAR")
    memory._db.execute("DROP INDEX idx_visible_vectors")
    memory._db.execute("ALTER TABLE vectors DROP COLUMN embedding_backend")
    columns_before = list(memory._db.execute("PRAGMA table_info(vectors)"))
    assert rag_maintenance.main(["status", "--db", str(memory.db_path)]) == 0
    output = capsys.readouterr().out
    assert "PRIVATE" not in output
    assert json.loads(output)["pending"] == 1
    assert list(memory._db.execute("PRAGMA table_info(vectors)")) == columns_before
    with pytest.raises(SystemExit) as error:
        rag_maintenance.main(["status"])
    assert error.value.code == 2
    missing = tmp_path / "missing.db"
    assert rag_maintenance.main(["status", "--db", str(missing)]) == 1
    assert not missing.exists()


def test_disabled_cli_backfill_does_not_even_migrate_schema(
    memory, monkeypatch, capsys
):
    insert(memory)
    memory._db.execute("DROP INDEX idx_visible_vectors")
    memory._db.execute("ALTER TABLE vectors DROP COLUMN embedding_backend")
    monkeypatch.setattr("config.Config.ENABLE_RAG", False)
    assert rag_maintenance.main(["backfill", "--db", str(memory.db_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["stopped"] == "disabled"
    assert "embedding_backend" not in {
        row[1] for row in memory._db.execute("PRAGMA table_info(vectors)")
    }


def test_cli_backfill_respects_explicit_db_and_reports_partial_failure(
    memory, monkeypatch, capsys
):
    insert(memory)
    install_transport(monkeypatch, Reply({}, 503))
    result = rag_maintenance.main(
        ["backfill", "--db", str(memory.db_path), "--limit", "1"]
    )
    assert result == 2
    report = json.loads(capsys.readouterr().out)
    assert report["failed"] == 1
    assert report["counts"]["pending"] == 1


def doctor_config(enabled=True):
    return SimpleNamespace(
        ENABLE_RAG=enabled,
        EMBED_BASE_URL="http://configured.invalid/v1",
        EMBED_MODEL="configured-model",
        EMBED_API_KEY="synthetic-key",
        EMBED_DIM=8,
        EMBED_REQUEST_DIMENSIONS=None,
    )


@pytest.mark.parametrize(
    "payload,status,expected",
    [
        ({"embeddings": [vector()]}, 200, "ok"),
        ({"data": [{"index": 0, "embedding": vector()}]}, 200, "ok"),
        ({"embeddings": [[1.0] * 7]}, 200, "warn"),
        ({"embeddings": [[float("nan")] * 8]}, 200, "warn"),
        ({"embeddings": [[0.0] * 8]}, 200, "warn"),
        ({"secret": "private error text"}, 503, "warn"),
        ({"embeddings": [vector()]}, 302, "warn"),
        ({"embeddings": [vector()]}, 307, "warn"),
        (ValueError("private error text"), 200, "warn"),
    ],
)
@pytest.mark.parametrize("api_key,authorization", [
    ("", None), ("", "header-key"), ("synthetic-chat-key", None),
    ("synthetic-chat-key", "header-key"), ("synthetic-chat-key", "Bearer synthetic-chat-key"),
])
@pytest.mark.parametrize("base,endpoint", [
    ("https://chat.invalid/v1?region=private#section", "https://chat.invalid/v1/models?region=private#section"),
    ("HTTPS://Chat.INVALID/v1/?#", "HTTPS://Chat.INVALID/v1/models?#"),
    ("https://chat.invalid/v1//?region=private#", "https://chat.invalid/v1//models?region=private#"),
])
def test_doctor_checks_real_vectors_and_configured_backend(
    monkeypatch, payload, status, expected, api_key, authorization, base, endpoint
):
    transport = install_transport(monkeypatch, Reply(payload, status))
    state, detail = asyncio.run(doctor._probe_embeddings(doctor_config()))
    assert state == expected
    assert "private" not in detail
    assert "synthetic-key" not in detail
    url, kwargs = transport.calls[0]
    assert url == "http://configured.invalid/v1/embeddings"
    assert kwargs["json"]["model"] == "configured-model"
    assert kwargs["headers"]["Authorization"] == "Bearer synthetic-key"
    assert kwargs["json"] == {"model": "configured-model", "input": "dame-curie doctor probe"}
    assert kwargs["allow_redirects"] is False
    assert len(transport.calls) == 1
    transport = install_transport(monkeypatch, Reply({}, status))
    transport.get = transport.post
    cfg = SimpleNamespace(
        OPENAI_BASE_URL=base,
        OPENAI_API_KEY=api_key,
        OPENAI_COMPAT_API_KEY="must-not-borrow",
        OPENAI_EXTRA_HEADERS={"X-Tenant": "configured"},
    )
    if authorization is not None:
        cfg.OPENAI_EXTRA_HEADERS["authorization"] = authorization
    original_headers = dict(cfg.OPENAI_EXTRA_HEADERS)
    if api_key and authorization is not None:
        with pytest.raises(ValueError, match="OPENAI_API_KEY conflicts with OPENAI_EXTRA_HEADERS Authorization"):
            asyncio.run(doctor._probe_chat(cfg))
        assert transport.calls == []
    else:
        state, detail = asyncio.run(doctor._probe_chat(cfg))
        assert state == ("ok" if 200 <= status < 300 else "bad")
        assert transport.calls[0][0] == endpoint
        expected_headers = dict(original_headers)
        if api_key:
            expected_headers["Authorization"] = f"Bearer {api_key}"
        assert transport.calls[0][1]["headers"] == expected_headers
        assert transport.calls[0][1]["allow_redirects"] is False
        assert len(transport.calls) == 1
    assert cfg.OPENAI_EXTRA_HEADERS == original_headers


def test_doctor_disabled_rag_does_not_probe():
    state, detail = asyncio.run(doctor._probe_embeddings(doctor_config(enabled=False)))
    assert state == "warn"
    assert "no request" in detail


def test_query_vector_override_serves_only_its_own_text(memory, monkeypatch):
    # Root, 1 November 2026: a warm turn searches with the previous vector.
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector(index=1)]}))
    warm = np.array(vector(index=2), dtype=np.float32)

    async def run():
        rag.QUERY_VECTOR_OVERRIDE.set(("new message", warm, memory.embedding_backend))
        same = await memory._embed_for_query("new message")
        other = await memory._embed_for_query("another text")
        return same, other

    same, other = asyncio.run(run())
    assert np.array_equal(same, warm)
    assert other is not None and not np.array_equal(other, warm)
    assert len(transport.calls) == 1


def test_history_ids_do_not_use_up_the_recall_slots(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Find older evidence even when the eight highest scores are already in chat."""
    axis = np.array(vector(), dtype=np.float32)
    monkeypatch.setattr(memory, "_embed_for_query", AsyncMock(return_value=axis))
    visible = {f"m{index}" for index in range(40)}
    for row_id in sorted(visible):
        insert(memory, row_id, row_id, "message", axis.tobytes(), memory.embedding_backend)
    other = np.array([0.8, 0.6, 0, 0, 0, 0, 0, 0], dtype=np.float32)
    insert(memory, "old", "the original ticket", "message", other.tobytes(), memory.embedding_backend)
    hits = asyncio.run(memory.rag_search(
        "ticket", kinds=["message"], exclude_ids=visible, top_k=5, apply_recency=False
    ))
    assert [row["id"] for row in hits] == ["old"]


@pytest.mark.parametrize("path", ["prompt", "refresh"])
def test_query_cache_failure_is_visible_to_the_turn(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch,
    path: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed cache counter must neither abort the prompt nor start another request."""
    from test_prompt_tiers import _bot, _prompt

    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    text = "Did Hazel rename the boat?"
    assert asyncio.run(memory._embed(text)) is not None
    memory._db.execute(
        "CREATE TRIGGER stop_count BEFORE UPDATE ON embed_cache "
        "BEGIN SELECT RAISE(FAIL, 'counter unavailable'); END"
    )
    if path == "prompt":
        prompt = _prompt(_bot(memory), text)
        assert "counter unavailable" in prompt and text in prompt
    else:
        assert asyncio.run(memory._embed_for_query(text)) is None
        assert "counter unavailable" in memory.query_embedding_gap()
    assert "counter unavailable" in caplog.text
    assert len(transport.calls) == 1
    assert not memory._embed_endpoint_paused()


def test_cached_embedding_reads_the_cache_without_a_request(memory, monkeypatch):
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    assert memory.cached_embedding("cached text") is None
    stored = asyncio.run(memory._embed("cached text"))
    assert np.array_equal(memory.cached_embedding("cached text"), stored)
    assert len(transport.calls) == 1


@pytest.mark.parametrize("private", [False, True])
def test_operator_reply_text_stays_out_of_the_embedding_request(
    memory: rag.RAGMemoryManager, monkeypatch: pytest.MonkeyPatch, private: bool,
) -> None:
    """Test the outgoing HTTP body for operator commands and private reports."""
    from operator_commands import PRIVATE_ERROR_REPORT_MARKER
    from test_prompt_tiers import _bot, _prompt

    bot = _bot(memory)
    parent = SimpleNamespace(
        author=bot.user if private else SimpleNamespace(id=456, bot=False),
        content="restricted report" + PRIVATE_ERROR_REPORT_MARKER if private else "!error 2",
    )
    bot._reply_parent = lambda message: parent
    memory.embed_request_dimensions = 8
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    _prompt(bot, "What failed?")
    assert [call[1]["json"] for call in transport.calls] == [
        {"model": "test-model-a", "input": "What failed?", "dimensions": 8},
    ]


def _recall_bot(memory, **control):
    from bot import DameCurieBot

    bot = SimpleNamespace(memory=memory, _control=dict(control))
    message = SimpleNamespace(
        channel=SimpleNamespace(id=100), author=SimpleNamespace(id=7)
    )
    return DameCurieBot, bot, message


@pytest.mark.parametrize(
    ("value", "error"),
    [
        ("soon", "recall_warm_seconds must be a number of seconds, not 'soon'"),
        ("nan", "recall_warm_seconds must be a finite number of seconds, not 'nan'"),
        ("inf", "recall_warm_seconds must be a finite number of seconds, not 'inf'"),
    ],
)
@pytest.mark.parametrize("cached", [False, True])
def test_turn_query_vector_names_a_bad_window_value(memory, monkeypatch, value, error, cached):
    DameCurieBot, bot, message = _recall_bot(memory, recall_warm_seconds=value)
    install_transport(monkeypatch, Reply({"embeddings": [vector(index=1)]}))
    if cached:
        # A cached message must not hide the bad value.
        asyncio.run(memory._embed("first message"))

    async def run():
        await DameCurieBot._prepare_turn_query_vector(bot, message, "first message")

    with pytest.raises(ValueError) as raised:
        asyncio.run(run())
    assert str(raised.value) == error


def test_turn_query_vector_uses_the_cache_without_a_request(memory, monkeypatch, caplog):
    DameCurieBot, bot, message = _recall_bot(memory)
    caplog.set_level("INFO")
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    asyncio.run(memory._embed("same message"))

    async def run():
        return await DameCurieBot._prepare_turn_query_vector(bot, message, "same message")

    assert asyncio.run(run()) is None
    assert len(transport.calls) == 1
    assert "the query vector of this message is cached" in caplog.text


def test_a_second_build_in_one_task_drops_a_stale_override(memory, monkeypatch):
    DameCurieBot, bot, message = _recall_bot(memory)
    install_transport(
        monkeypatch, Reply({"embeddings": [vector(index=1)]}), Reply({"embeddings": [vector(index=2)]})
    )

    async def run():
        await DameCurieBot._prepare_turn_query_vector(bot, message, "first message")
        warm = await DameCurieBot._prepare_turn_query_vector(bot, message, "second message")
        assert rag.QUERY_VECTOR_OVERRIDE.get() is not None
        # The same task prepares again, for example after a late edit: the
        # override of the earlier build is gone before anything else runs.
        await DameCurieBot._prepare_turn_query_vector(bot, message, "first message")
        return warm, rag.QUERY_VECTOR_OVERRIDE.get()

    warm, after = asyncio.run(run())
    assert warm is not None
    assert after is None


def test_turn_query_vector_is_silent_when_embeddings_are_off(memory, monkeypatch, caplog):
    DameCurieBot, bot, message = _recall_bot(memory)
    monkeypatch.setattr("config.Config.ENABLE_RAG", False)
    caplog.set_level("INFO")
    assert asyncio.run(DameCurieBot._prepare_turn_query_vector(bot, message, "a message")) is None
    assert "Memory recall" not in caplog.text


def test_query_pause_names_its_cause(memory, monkeypatch):
    async def never(_text, *, query=False):
        await asyncio.Event().wait()

    monkeypatch.setattr("config.Config.RAG_QUERY_TIMEOUT_SECONDS", 0.25)
    monkeypatch.setattr(memory, "_embed", never)
    assert asyncio.run(memory._embed_for_query("slow query")) is None
    gap = memory.query_embedding_gap()
    assert gap.startswith("query embedding is paused for ")
    assert gap.endswith("s because a query embedding timed out after 0.25s")


@pytest.mark.parametrize(
    ("message", "kind", "embedded"),
    [
        (
            {"author_is_bot": True, "author_id": "1545541390392369165", "content": "her reply to the channel"},
            "bot_output", True,
        ),
        (
            {"author_is_bot": True, "author_id": "1546469985340231800", "content": "another bot speaks here"},
            "bot_output", True,
        ),
        ({"tool_name": "shell", "content": "Called shell with {} -> output text"}, "bot_output", False),
        ({"author": "alice", "content": "a message from a user"}, "message", True),
    ],
)
def test_bot_messages_are_embedded_and_tool_records_are_not(memory, monkeypatch, message, kind, embedded):
    """Root, 2 November 2026: recall reads her messages and other bots' messages again.

    #31 stopped these embeddings to save the CPU embedder. A tool record has
    no author id, no search reads it, and it stays unembedded.
    """
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))

    async def run():
        await memory.add_to_channel_memory("chan", {"id": "m1", **message})
        for _ in range(20):
            await asyncio.sleep(0)

    asyncio.run(run())
    row = memory._db.execute("SELECT kind, embedding FROM vectors WHERE content=?", (message["content"],)).fetchone()
    assert row["kind"] == kind
    assert (row["embedding"] is not None) is embedded
    assert len(transport.calls) == (1 if embedded else 0)
    assert rag.embedding_eligible(
        kind, "bot" if kind == "bot_output" else "user", message["content"], message.get("author_id", "")
    ) is embedded


def test_cold_turn_without_a_vector_reports_the_gap_to_the_prompt(memory, monkeypatch):
    DameCurieBot, bot, message = _recall_bot(memory)
    install_transport(monkeypatch, Reply({}, 503))
    gaps = []
    assert asyncio.run(
        DameCurieBot._prepare_turn_query_vector(bot, message, "a message", gaps=gaps)
    ) is None
    assert len(gaps) == 1
    assert gaps[0].startswith("memory search did not run for this message (the embedding endpoint is paused for ")
    assert gaps[0].endswith(
        "older messages, cached web results and the relevance ranking of "
        "long-term memories and of this person's facts are missing from "
        "this prompt"
    )


def test_entity_recall_failure_is_returned_with_the_profile(memory, monkeypatch):
    async def broken(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(memory, "rag_search", broken)
    profile = asyncio.run(memory.get_user_profile("456", query="hello"))
    assert profile["recall_errors"] == [
        "the relevance search for this person's facts failed (OSError: disk)"
    ]


def test_a_cached_vector_is_served_during_the_query_pause(memory, monkeypatch):
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    stored = asyncio.run(memory._embed("cached query"))
    memory._query_embed_disabled_until = rag.time.monotonic() + 60
    memory._query_embed_pause_cause = "a query embedding returned no vector"
    assert np.array_equal(asyncio.run(memory._embed_for_query("cached query")), stored)
    assert asyncio.run(memory._embed_for_query("uncached query")) is None
    assert len(transport.calls) == 1


def test_search_row_failures_reach_the_prompt_build_list(memory, monkeypatch):
    blob = rag._embedding_to_blob(np.array(vector(), dtype=np.float32))
    insert(memory, row_id="bad-meta", text="a durable synthetic fact", blob=blob, backend=memory.embedding_backend)
    memory._db.execute("UPDATE vectors SET metadata='{broken' WHERE id='bad-meta'")
    install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    errors = []

    async def run():
        rag.SEARCH_ERRORS.set(errors)
        return await memory.rag_search("a durable synthetic fact", kinds=["ltm"], min_similarity=0.0)

    rows = asyncio.run(run())
    assert [row["id"] for row in rows] == ["bad-meta"]
    assert len(errors) == 1
    assert errors[0].startswith("memory row bad-meta has unreadable metadata (JSONDecodeError: ")
    assert errors[0].endswith("the row is used without it")


def test_a_failed_refresh_is_named_in_the_next_warm_prompt(memory, monkeypatch):
    DameCurieBot, bot, message = _recall_bot(memory)

    async def run():
        install_transport(monkeypatch, Reply({"embeddings": [vector(index=1)]}))
        await DameCurieBot._prepare_turn_query_vector(bot, message, "first message")
        install_transport(monkeypatch, Reply({}, 503))
        await DameCurieBot._prepare_turn_query_vector(bot, message, "second message")
        for _ in range(20):
            await asyncio.sleep(0)
        gaps = []
        warm = await DameCurieBot._prepare_turn_query_vector(bot, message, "third message", gaps=gaps)
        return warm, gaps

    warm, gaps = asyncio.run(run())
    assert warm is not None
    assert len(gaps) == 1
    assert gaps[0].startswith(
        "the query vector of the previous message could not be computed "
        "(the embedding endpoint is paused for "
    )
    assert "memory recall is ranked for a message " in gaps[0]


def test_dedupe_self_copies_removes_only_copies_a_gateway_row_holds(memory, tmp_path):
    # Root, 1 November 2026: one row per Discord message.
    def row(row_id, channel, author, content):
        memory._db.execute(
            "INSERT INTO vectors (id, kind, channel_id, author_id, content, timestamp, created_at) "
            "VALUES (?, 'bot_output', ?, ?, ?, '', 1)",
            (row_id, channel, author, content),
        )

    row("1001", "c1", "her", "[2026-11-01 17:00:00 CET] hello there")
    row("1002", "c1", "her", "[2026-11-01 17:01:00 CET] that is ok")
    # Same Discord id as a gateway row: matched even with other text.
    row("bot_reply:1001", "c1", "her", "hello there\n\n[Delivery incomplete: note]")
    # Exact text after the gateway prefix: matched.
    row("bot_send_message:9", "c1", "her", "hello there")
    # Only the end of a gateway row ("ok"): not a match.
    row("bot_update:5", "c1", "her", "ok")
    row("rem_backfill:x", "c2", "her", "hello there")
    # bot_send_message carries the id of the message she answered: the
    # user's row 777 must not make her copy look stored.
    row("777", "c1", "user", "[2026-11-01 16:59:00 CET] can you do it")
    row("bot_send_message:777", "c1", "her", "a reply no row of hers holds")
    # A same-id match needs the same author.
    row("bot_reply:777", "c1", "her", "another reply no row of hers holds")
    # A hex id that starts with a digit is no Discord id.
    row("3f2a9c", "c1", "her", "[2026-11-01 17:02:00 CET] a hex row")
    row("rem_backfill:y", "c1", "her", "a hex row")
    db_path = memory.db_path

    dry = rag_maintenance.dedupe_self_copies(db_path, apply=False)
    assert dry["deleted"] == 0
    assert dry["copies"]["bot_reply"] == {"matched": 1, "kept": 1}
    assert dry["copies"]["bot_send_message"] == {"matched": 1, "kept": 1}
    assert dry["copies"]["bot_update"] == {"matched": 0, "kept": 1}
    assert dry["copies"]["rem_backfill"] == {"matched": 0, "kept": 2}

    applied = rag_maintenance.dedupe_self_copies(db_path, apply=True)
    assert applied["deleted"] == 2
    left = {r[0] for r in memory._db.execute("SELECT id FROM vectors")}
    assert left == {
        "1001", "1002", "777", "3f2a9c", "bot_update:5", "rem_backfill:x", "rem_backfill:y",
        "bot_send_message:777", "bot_reply:777",
    }
    import sqlite3

    with sqlite3.connect(applied["backup"]) as backup:
        assert backup.execute("SELECT COUNT(*) FROM vectors").fetchone()[0] == 11
    import os
    import stat

    assert stat.S_IMODE(os.stat(applied["backup"]).st_mode) == 0o600


@pytest.mark.parametrize("dimensions,expected", [
    (None, {"model": "test-model-a", "input": "configured request fields"}),
    (8, {"model": "test-model-a", "input": "configured request fields", "dimensions": 8}),
])
def test_dimensions_field_is_on_the_wire_only_when_configured(
    memory, monkeypatch, dimensions, expected
):
    """Root, 3 October 2026: an optional request field that bot.env does not set stays absent."""
    memory.embed_request_dimensions = dimensions
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    assert asyncio.run(memory._embed("configured request fields")).shape == (8,)
    assert [call[1]["json"] for call in transport.calls] == [expected]


@pytest.mark.parametrize("dimensions", [None, 8])
def test_doctor_sends_the_configured_dimensions_field(monkeypatch, dimensions):
    transport = install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    cfg = doctor_config()
    cfg.EMBED_REQUEST_DIMENSIONS = dimensions
    assert asyncio.run(doctor._probe_embeddings(cfg))[0] == "ok"
    sent = transport.calls[0][1]["json"]
    assert sent.get("dimensions") == dimensions
    assert ("dimensions" in sent) is (dimensions is not None)


def test_catch_up_pass_embeds_the_facts_a_full_queue_deferred(memory, monkeypatch, caplog):
    """Root, 2 November 2026: 1,495 of 3,079 facts had no vector because the queue was full."""
    from bot import DameCurieBot

    monkeypatch.setattr("config.Config.MAX_BACKGROUND_EMBED_TASKS", 1)

    async def run():
        transport = install_transport(
            monkeypatch, *[Reply({"embeddings": [vector(index=i)]}) for i in range(3)]
        )
        result = await memory.apply_ltm_batch(
            [{"kind": "add", "content": f"synthetic fact {i}"} for i in range(3)]
        )
        assert result["added"] == 3
        await asyncio.gather(*memory._embed_tasks)
        assert memory.embedding_status()["eligible_pending"] == 2
        assert len(transport.calls) == 1
        await DameCurieBot._catch_up_embeddings(SimpleNamespace(memory=memory))
        assert memory.embedding_status()["eligible_pending"] == 0
        assert len(transport.calls) == 3

    with caplog.at_level("INFO"):
        asyncio.run(run())
    assert caplog.text.count("Background embed deferred to the catch-up pass: 1 tasks already queued") == 1
    assert (
        "Embedding catch-up pass: 2 embedded, 0 failed, stopped at scan_complete, "
        "0 rows still pending for the configured model, 2 embeds deferred since the last pass"
    ) in caplog.text
    assert memory.pop_deferred_embeds() == 0


def test_catch_up_pass_names_an_unexpected_error(caplog):
    from bot import DameCurieBot

    memory = SimpleNamespace(
        backfill_embeddings=AsyncMock(side_effect=RuntimeError("disk full")),
        pop_deferred_embeds=lambda: 3,
    )
    with caplog.at_level("INFO"):
        asyncio.run(DameCurieBot._catch_up_embeddings(SimpleNamespace(memory=memory)))
    memory.backfill_embeddings.assert_awaited_once_with(limit=10000, max_seconds=60)
    assert (
        "Embedding catch-up pass failed: RuntimeError: disk full "
        "(3 embeds deferred since the last pass)"
    ) in caplog.text


def test_negative_exclusion_uses_negative_similarity(memory, monkeypatch):
    insert(memory, "candidate", "a durable synthetic fact")
    insert(memory, "negative", "a durable synthetic fact again", kind="negative")
    blob = np.array([0.8, 0.6] + [0.0] * 6, dtype=np.float32).tobytes()
    memory._db.execute(
        "UPDATE vectors SET embedding=?, embedding_backend=? WHERE id='candidate'",
        (np.array(vector(), dtype=np.float32).tobytes(), memory.embedding_backend),
    )
    memory._db.execute(
        "UPDATE vectors SET embedding=?, embedding_backend=? WHERE id='negative'",
        (blob, memory.embedding_backend),
    )

    def search():
        install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
        memory._embed_cache.clear()
        memory._db.execute("DELETE FROM embed_cache")
        return [row["id"] for row in asyncio.run(
            memory.rag_search("a query", kinds=["ltm"], exclude_negatives=True)
        )]

    # The candidate has cosine 0.8 to the negative row.
    monkeypatch.setattr("config.Config.RAG_NEGATIVE_SIMILARITY", 0.85)
    assert search() == ["candidate"]
    monkeypatch.setattr("config.Config.RAG_NEGATIVE_SIMILARITY", 0.75)
    assert search() == []


def test_catch_up_pass_is_silent_when_nothing_is_pending(memory, caplog):
    from bot import DameCurieBot

    with caplog.at_level("INFO"):
        asyncio.run(DameCurieBot._catch_up_embeddings(SimpleNamespace(memory=memory)))
    assert "catch-up pass" not in caplog.text


def test_catch_up_pass_reports_a_pass_that_could_not_run(memory, caplog):
    """A paused endpoint is reported each pass, also with no attempt."""
    from bot import DameCurieBot

    insert(memory)
    memory._embed_endpoint_down_until = float("inf")
    with caplog.at_level("INFO"):
        asyncio.run(DameCurieBot._catch_up_embeddings(SimpleNamespace(memory=memory)))
    assert (
        "Embedding catch-up pass: 0 embedded, 0 failed, stopped at endpoint_paused, "
        "1 rows still pending for the configured model, 0 embeds deferred since the last pass"
    ) in caplog.text


def test_an_edit_during_the_request_is_named_as_an_edit(memory, monkeypatch):
    insert(memory)

    async def embed(text):
        memory._db.execute("UPDATE vectors SET content='edited' WHERE id='fact'")
        return np.array(vector(), dtype=np.float32)

    monkeypatch.setattr(memory, "_embed", embed)
    report = asyncio.run(memory.backfill_embeddings())
    assert report["failures"] == ["fact: the row changed or was deleted during the request"]


def test_catch_up_line_states_how_many_failed_rows_it_leaves_out(memory, monkeypatch, caplog):
    from bot import DameCurieBot

    for index in range(12):
        insert(memory, f"row{index:02d}", f"synthetic row number {index}")

    async def embed(text):
        rag._note_embed_failure(f"synthetic cause for {text[-2:].strip()}")
        return

    monkeypatch.setattr(memory, "_embed", embed)
    with caplog.at_level("INFO"):
        asyncio.run(DameCurieBot._catch_up_embeddings(SimpleNamespace(memory=memory)))
    line = next(r.getMessage() for r in caplog.records if "catch-up pass" in r.getMessage())
    assert line.count("synthetic cause for") == 10
    assert "row09: synthetic cause for 9" in line
    assert line.endswith("; and 2 more")


def test_a_success_resets_the_refusal_count(memory, monkeypatch):
    statuses = [400, 400, 200, 400, 400, 400]
    install_transport(monkeypatch, *[
        Reply({"embeddings": [vector()]}, status) if status == 200 else Reply({}, status)
        for status in statuses
    ])
    for index in range(5):
        asyncio.run(memory._embed(f"synthetic text {index}"))
        assert memory._embed_endpoint_down_until == 0
    asyncio.run(memory._embed("synthetic text 5"))
    assert memory._embed_endpoint_down_until > 0


def test_refusals_on_write_query_and_backfill_count_together(memory, monkeypatch):
    """The bound is process-wide: one refused write, query and backfill row open the breaker."""
    insert(memory, "backfill-row", "a synthetic backfill row")
    insert(memory, "write-row", "a synthetic written row")
    install_transport(monkeypatch, *[Reply({}, 422) for _ in range(3)])
    assert asyncio.run(memory._embed_and_store("write-row", "a synthetic written row")) is False
    assert asyncio.run(memory._embed_for_query("a synthetic query")) is None
    assert memory._embed_endpoint_down_until == 0
    report = asyncio.run(memory.backfill_embeddings())
    assert memory._embed_endpoint_down_until > 0
    assert report["failures"][0].endswith(
        "embedding failed (the embedding endpoint refused 3 inputs in a row; last: HTTP 422; "
        "the fault is not in one input)"
    )


def test_a_tool_record_with_an_old_vector_is_never_a_search_result(memory, monkeypatch):
    """Tool records from before #31 can hold vectors; search must not return them."""
    blob = np.array(vector(), dtype=np.float32).tobytes()
    insert(memory, "tool", "Called shell with {} -> output text", kind="bot_output",
           blob=blob, backend=memory.embedding_backend)
    insert(memory, "hers", "her reply in another channel", kind="bot_output",
           blob=blob, backend=memory.embedding_backend)
    memory._db.execute("UPDATE vectors SET author_id='1545541390392369165' WHERE id='hers'")
    install_transport(monkeypatch, Reply({"embeddings": [vector()]}))
    rows = asyncio.run(memory.rag_search("a query", kinds=["message", "bot_output"]))
    assert [row["id"] for row in rows] == ["hers"]
