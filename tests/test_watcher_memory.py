"""Preserve attribution and make unsuccessful extractions visible to the bot."""

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import DameCurieBot
from error_reporting import FailureNotices
from providers import OpenAICompatibleProvider
from rag_memory import RAGMemoryManager
from test_generation_policy import _watcher_message, shared_bot as shared_bot
from test_providers import FakeResponse, FakeSequenceSession


@pytest.fixture()
def watcher(shared_bot: DameCurieBot) -> DameCurieBot:
    """Bound the test to one speaker and one extraction."""
    bot = shared_bot
    bot.memory = SimpleNamespace(
        add_shared_context=AsyncMock(return_value="saved"),
        add_entity_fact=AsyncMock(return_value=("entity", True)),
        graph=Mock(),
    )
    bot._failure_notices = FailureNotices()
    return bot


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ("I cannot decide", "JSONDecodeError"),
        (
            'Here is the fact: {"should_store":true,"summary":"Hidden"}',
            "JSONDecodeError",
        ),
        ('{"should_store":"false","summary":"A made-up fact"}', "boolean should_store"),
        ('{"summary":"no decision"}', "boolean should_store"),
        ('{"should_store":true}', "without a text summary"),
        ('{"should_store":true,"summary":"a","expires_in_hours":"later"}', "float"),
    ],
)
def test_bad_extraction_is_a_visible_failure(
    watcher: DameCurieBot, reply: str, error: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Invalid watcher data cannot masquerade as an intentional skip or write."""
    watcher.ai_provider.generate_response.return_value = reply
    asyncio.run(watcher._extract_shared_context_fact(_watcher_message()))
    watcher.memory.add_shared_context.assert_not_awaited()
    watcher.memory.add_entity_fact.assert_not_awaited()
    _, report = watcher._failure_notices.pending("8")
    assert report and error in report and error in caplog.text
    assert watcher._failure_notices.pending("9") == (0, None)


def test_real_decision_and_origin_at_http_boundary(watcher: DameCurieBot) -> None:
    """Use the verified Discord identity instead of an ID supplied in the model answer."""
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider(
        "https://provider.invalid/v1", "model", extra_body=settings
    )
    provider.available = True
    response = FakeResponse()
    decision = json.dumps(
        {
            "should_store": True,
            "summary": "Prefers Python.",
            "source_message_id": "wrong",
        }
    )
    response.json = AsyncMock(
        return_value={
            "choices": [{"message": {"role": "assistant", "content": decision}}]
        }
    )
    session = FakeSequenceSession([response])
    provider._session = session
    watcher.ai_provider = provider
    message = _watcher_message()
    message.id = 21
    message.created_at = datetime.now(timezone.utc)
    asyncio.run(watcher._extract_shared_context_fact(message))
    (payload,) = session.payloads
    system, post = payload["messages"]
    assert payload == {"model": "model", **settings, "messages": [system, post]}
    assert "explicitly said" in system["content"] and message.content in post["content"]
    watcher.memory.add_shared_context.assert_awaited_once()
    (entry,) = watcher.memory.add_shared_context.await_args.args
    assert (
        entry["source_message_id"] == "21"
        and entry["source_timestamp"] == message.created_at.isoformat()
    )
    assert entry["scope"] == "user:7" and entry["visibility"] == "private"
    assert watcher._failure_notices.pending("8") == (0, None)


@pytest.mark.parametrize("stage", ["mirror", "graph"])
def test_watcher_identifies_the_successful_write_on_failure(
    watcher: DameCurieBot, stage: str
) -> None:
    """Stop at a failed mirror. A failed graph write cannot look successful either."""
    watcher.ai_provider.generate_response.return_value = json.dumps(
        {
            "should_store": True,
            "summary": "Prefers Python.",
            "triples": [{"s": "root", "rel": "PREFERS", "o": "Python"}],
        }
    )
    if stage == "mirror":
        watcher.memory.add_entity_fact.side_effect = OSError("could not write mirror")
    else:
        watcher.memory.graph.ingest_triples.side_effect = RuntimeError(
            "could not write graph"
        )
    asyncio.run(watcher._extract_shared_context_fact(_watcher_message()))
    watcher.memory.add_shared_context.assert_awaited_once()
    _, report = watcher._failure_notices.pending("8")
    assert (
        report
        and "shared fact was saved" in report
        and f"could not write {stage}" in report
    )
    if stage == "mirror":
        watcher.memory.graph.ingest_triples.assert_not_called()


def test_preserve_shared_authors_links_and_scopes_across_restart(
    tmp_path: Path,
) -> None:
    """A message link, a speaker and a scope can each change the meaning of a note."""
    memory = RAGMemoryManager(str(tmp_path))
    first = {
        "scope": "user:1",
        "content": "Site https://example.invalid/a",
        "source_user_id": "1",
        "visibility": "private",
    }
    cid = asyncio.run(memory.add_shared_context(first))
    old = hashlib.sha256(b"Site").hexdigest()
    memory._db.execute("UPDATE vectors SET content_hash=? WHERE id=?", (old, cid))
    for changes in (
        {"scope": "user:2", "source_user_id": "2"},
        {"content": "Site https://example.invalid/b"},
        {"scope": "guild:3"},
        {"source_user_id": "2"},
        {"visibility": "admin_only"},
        {"source_kind": "admin"},
    ):
        asyncio.run(memory.add_shared_context({**first, **changes}))
    again = asyncio.run(memory.add_shared_context({**first, "source_message_id": "32"}))
    assert again == cid
    memory._db.close()
    memory = RAGMemoryManager(str(tmp_path))
    notes = asyncio.run(memory.list_shared_context())
    assert len(notes) == 7
    assert (
        next(item["source_message_id"] for item in notes if item["id"] == cid) == "32"
    )
    memory._db.close()


def test_edit_all_metadata_once_and_refresh_the_hash(tmp_path: Path) -> None:
    """The edited row keeps each field and no longer owns its old content hash."""
    memory = RAGMemoryManager(str(tmp_path))
    original = {
        "content": "Likes blue",
        "source_message_id": "42",
        "source_timestamp": "2026-03-01T10:00:00Z",
    }
    changed = {
        "content": "Likes silver",
        "scope": "user:13",
        "visibility": "private",
        "tags": ["choice"],
        "expires_at": "2030-01-01",
    }
    cid = asyncio.run(memory.add_shared_context(original))
    assert asyncio.run(memory.update_shared_context(cid, changed))
    assert asyncio.run(memory.add_shared_context(original)) != cid
    notes = asyncio.run(memory.list_shared_context())
    assert len(notes) == 2
    edited = next(item for item in notes if item["id"] == cid)
    assert changed.items() <= edited.items()
    assert "source_message_id" not in edited and "source_timestamp" not in edited
    assert asyncio.run(memory.add_shared_context(changed)) == cid
    memory._db.close()


@pytest.mark.parametrize("kind", ["ltm", "entity"])
def test_embedding_cleanup_cannot_define_fact_identity(
    tmp_path: Path, kind: str
) -> None:
    """A repeat must find an older entry. Different links and mentions keep distinct IDs."""
    memory = RAGMemoryManager(str(tmp_path))

    async def write(text: str) -> tuple[str, bool]:
        """Run the same sequence against both durable stores."""
        if kind == "ltm":
            return await memory.add_long_term_memory_dedup(text)
        return await memory.add_entity_fact("7", text)

    first = "Website https://example.invalid/a"
    cid, created = asyncio.run(write(first))
    assert created
    prefix = "entity:7\x00" if kind == "entity" else ""
    old = hashlib.sha256((prefix + "Website").encode()).hexdigest()
    memory._db.execute("UPDATE vectors SET content_hash=? WHERE id=?", (old, cid))
    ids = {cid}
    for topic in (
        "Website",
        "Website https://example.invalid/b",
        "Website <@123>",
        "Website <@321>",
        "Website 🌱",
    ):
        mid, created = asyncio.run(write(topic))
        assert created and mid not in ids
        ids.add(mid)
        assert asyncio.run(write(topic)) == (mid, False)
    assert asyncio.run(write(first)) == (cid, False)
    memory._db.close()


@pytest.mark.parametrize("admin", [True, False])
def test_profile_honours_the_same_saved_settings_as_shared_recall(
    tmp_path: Path, admin: bool
) -> None:
    """An old profile copy must respect the original note's visibility and expiry."""
    from test_prompt_tiers import _bot, _message

    memory = RAGMemoryManager(str(tmp_path))
    bot = _bot(memory, {"cross_context_enabled": False})
    bot._is_admin = lambda uid: admin
    for name, extra in (
        ("visible choice", {}),
        ("private choice", {"source_user_id": "11", "visibility": "private"}),
        ("admin choice", {"visibility": "admin_only"}),
        ("expired choice", {"expires_at": "2000-01-01T10:00:00Z"}),
    ):
        asyncio.run(
            memory.add_shared_context({"content": name, "scope": "user:456", **extra})
        )
    shared = asyncio.run(
        memory.get_relevant_shared_context(user_id="456", is_admin=admin)
    )
    _, profile = asyncio.run(
        DameCurieBot._entity_profile_for(bot, _message(), "", 1200)
    )
    expected = (
        {"visible choice", "private choice", "admin choice"}
        if admin
        else {"visible choice"}
    )
    assert (
        {row["content"] for row in shared}
        == {row["content"] for row in profile}
        == expected
    )
    memory._db.close()


@pytest.mark.parametrize("expires", [False, True])
def test_repeating_a_fact_preserves_tags_and_expiry(
    tmp_path: Path, expires: bool
) -> None:
    """A watcher default must not erase a saved expiry or make an expiring fact permanent in a profile."""
    memory = RAGMemoryManager(str(tmp_path))
    row = {"scope": "user:1", "source_user_id": "1", "content": "Uses a bike"}
    cid = asyncio.run(memory.add_shared_context(row))
    fields = {"tags": ["travel"], "expires_at": "2030-01-01"}
    assert asyncio.run(memory.update_shared_context(cid, fields))
    entry = {**row, "source_message_id": "23"}
    if expires:
        entry.update(tags=[], expires_at="")
    assert asyncio.run(memory.add_shared_context(entry)) == cid
    (saved,) = asyncio.run(memory.list_shared_context())
    assert fields.items() <= saved.items()
    assert saved["source_message_id"] == "23" and entry["expires_at"] == "2030-01-01"
    memory._db.close()


@pytest.mark.parametrize("command", ["private", "global"])
def test_context_edit_conflict_is_reported_without_losing_either_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """A conflicting visibility request gets a direct answer. Neither row changes."""
    memory = RAGMemoryManager(str(tmp_path))
    one = {
        "scope": "global",
        "source_user_id": "1",
        "content": "Uses a bike",
        "visibility": "shared",
    }
    shared = asyncio.run(memory.add_shared_context(one))
    private = asyncio.run(memory.add_shared_context({**one, "visibility": "private"}))
    before = asyncio.run(memory.list_shared_context())
    bot = SimpleNamespace(memory=memory, _is_admin=lambda _id: True)
    msg = SimpleNamespace(
        channel=SimpleNamespace(id=1),
        guild=SimpleNamespace(id=2),
        author=SimpleNamespace(id=1),
    )
    output = AsyncMock()
    monkeypatch.setattr("bot.send_harness", output)
    target = shared if command == "private" else private
    asyncio.run(DameCurieBot._handle_context_command(bot, msg, f"{command} {target}"))
    assert (
        "already exists" in output.await_args.args[2]
        and "unchanged" in output.await_args.args[2]
    )
    assert asyncio.run(memory.list_shared_context()) == before
    memory._db.close()
