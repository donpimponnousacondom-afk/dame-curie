"""Exercise reversible edits in a temporary global archive."""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import DameCurieBot
from memory_tools import SearchNotesTool
from rag_memory import RAGMemoryManager
from test_conversation_memory import NOTE, RESPONSE, populate
from test_prompt_tiers import _bot, _message
from tool_policy import tool_authorized


@pytest.fixture
def admin(tmp_path: Path) -> Iterator[SimpleNamespace]:
    """Give the test speaker permission to manage notes and one real summary to correct."""
    memory = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(memory))
    memory._ltm_summarizer_fn = AsyncMock(return_value=RESPONSE)
    assert asyncio.run(memory.summarize_recent_to_ltm()) == 1
    bot = _bot(memory, {"long_term_memory_enabled": True})
    bot._is_admin = lambda uid: uid == 456
    yield bot
    memory._db.close()


def change(bot: SimpleNamespace, **fields: object) -> str:
    """Use the chat entry point and the same permission actor as the catalog."""
    from memory_tools import ManageNoteTool

    tool = ManageNoteTool(bot)
    return asyncio.run(tool.execute(_message(), **fields))


def test_unknown_scope_does_not_save_or_return_a_global_note(
    admin: SimpleNamespace,
) -> None:
    """An unsupported filter must not appear to restrict a global operation."""
    result = change(admin, action="save", content="Clover", channel_id="99")
    assert result.startswith("Error") and "channel_id" in result
    assert not admin.memory.find_global_notes("Clover")
    lookup = asyncio.run(
        SearchNotesTool(admin).execute(_message(), query="Oregano", author_id="99")
    )
    assert (
        lookup.startswith("Error") and "author_id" in lookup and "Oregano" not in lookup
    )


def test_edit_accepts_the_same_token_range_as_a_compacted_fact(admin: SimpleNamespace) -> None:
    """An admin can correct a long fact without losing the last words."""
    from context_tokens import token_count
    from conversation_memory import MAX_FACT_TOKENS
    from tool_schemas import TOOL_PARAMETERS

    description = TOOL_PARAMETERS["manage_note"]["properties"]["content"]["description"]
    assert f"{MAX_FACT_TOKENS} tokens" in description
    body = "123" * MAX_FACT_TOKENS
    assert token_count(body) == MAX_FACT_TOKENS
    old = admin.memory.get_long_term_memory()[0]["id"]
    result = change(admin, action="replace", note_id=old, content=body)
    assert body in result and admin.memory.get_long_term_memory()[0]["content"] == body
    before = admin.memory._db.total_changes
    result = change(admin, action="save", content=body + "456")
    assert result.startswith("Error") and "tokens" in result
    assert admin.memory._db.total_changes == before


def test_search_edit_retire_and_restart(admin: SimpleNamespace, tmp_path: Path) -> None:
    """Keep earlier evidence but serve only the current wording to future chats."""
    search = SearchNotesTool(admin)
    initial = asyncio.run(search.execute(_message(), query="Oregano"))
    old = admin.memory.get_long_term_memory()[0]["id"]
    assert f"note_id={old}" in initial
    content = "Hazel named her boat Clover."
    result = change(admin, action="replace", note_id=old, content=content)
    current = admin.memory.find_global_notes("Clover")[0]["id"]
    assert current != old and f"note_id={current}" in result and content in result
    assert not admin.memory.find_global_notes("Oregano")
    assert change(admin, action="retire", note_id=old).startswith("Error")
    db = admin.memory._db
    row = db.execute(
        "SELECT kind, content, metadata FROM vectors WHERE id=?", (old,)
    ).fetchone()
    assert row["kind"] == "ltm_revision" and row["content"] == NOTE["summary"]
    meta = json.loads(row["metadata"])
    assert meta["superseded_by"] == current
    assert meta["retirement"]["actor_id"] == "456"
    assert meta["retirement"]["message_id"] == "789"
    assert (
        db.execute(
            "SELECT message_id FROM summary_evidence WHERE note_id=?", (old,)
        ).fetchone()[0]
        == "101"
    )
    reopened = RAGMemoryManager(str(tmp_path))
    try:
        assert reopened.find_global_notes("Clover")[0]["id"] == current
        admin.memory = reopened
        result = change(admin, action="retire", note_id=current)
        assert "Retired" in result and current in result
        assert not reopened.get_long_term_memory()
        assert (
            reopened._db.execute(
                "SELECT COUNT(*) FROM vectors WHERE kind='ltm_revision'"
            ).fetchone()[0]
            == 2
        )
    finally:
        reopened._db.close()


def test_save_deduplicates_without_rewriting_existing_evidence(
    admin: SimpleNamespace,
) -> None:
    """The same fact can survive retiring an obsolete version."""
    source = admin.memory.get_long_term_memory()[0]
    content = "Hazel changed the name to Clover."
    assert "Saved" in change(admin, action="save", content=content)
    current = admin.memory.get_long_term_memory()[-1]
    result = change(admin, action="save", content=content)
    assert "Already saved" in result and current["id"] in result
    result = change(admin, action="replace", content=content, note_id=source["id"])
    assert current["id"] in result and "Replaced" in result
    assert admin.memory.get_long_term_memory() == [current]
    assert "Unchanged" in change(
        admin, action="replace", content=content, note_id=current["id"]
    )


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"action": "drop"},
        {"action": "save", "content": "   "},
        {"action": "save", "content": "123" * 129},
        {"action": "save", "content": "a", "note_id": "abc"},
        {"action": "replace", "content": "new"},
        {"action": "replace", "note_id": "abc"},
        {"action": "retire", "note_id": "abc", "content": "new"},
        {"action": "retire", "note_id": None},
        {"action": "retire", "note_id": "101"},
    ],
)
def test_bad_calls_cannot_mutate_the_archive(
    admin: SimpleNamespace, fields: dict
) -> None:
    """Reject malformed calls before a partial write can become visible."""
    before = admin.memory._db.total_changes
    assert change(admin, **fields).startswith("Error")
    assert before == admin.memory._db.total_changes


def test_storage_failure_leaves_previous_fact_active(admin: SimpleNamespace) -> None:
    """A failed retirement rolls back the replacement as well."""
    old = admin.memory.get_long_term_memory()[0]["id"]
    admin.memory._db.execute(
        "CREATE TRIGGER stop_edit BEFORE UPDATE OF kind ON vectors "
        "BEGIN SELECT RAISE(ABORT,'cannot write archive'); END"
    )
    result = change(admin, action="replace", note_id=old, content="Clover")
    assert result.startswith("Error") and "cannot write archive" in result
    assert admin.memory.find_global_notes("Oregano")[0]["id"] == old
    assert not admin.memory.find_global_notes("Clover")


def test_only_the_administrator_can_change_global_notes(admin: SimpleNamespace) -> None:
    """The prompt, dispatch gate and direct call must agree on who can write."""
    from memory_tools import ManageNoteTool

    admin.tools = {"manage_note": ManageNoteTool(admin)}
    admin._compatible_tool_names = lambda platform: set(admin.tools)
    request = _message()
    assert "manage_note" in DameCurieBot._turn_tool_names(admin, "discord", request)
    assert not tool_authorized(admin, None, "manage_note")
    admin._is_admin = lambda uid: False
    assert not DameCurieBot._turn_tool_names(admin, "discord", request)
    assert not tool_authorized(admin, request, "manage_note")
    assert "administrator" in change(admin, action="save", content="Clover")
    assert not admin.memory.find_global_notes("Clover")
    assert "note_id=" not in asyncio.run(
        SearchNotesTool(admin).execute(request, query="Oregano")
    )


def test_foreign_scopes_and_disabled_recall_keep_their_contents(
    admin: SimpleNamespace,
) -> None:
    """A copied ID does not turn a profile or server note into an editable global note."""
    memory = admin.memory
    old = memory.get_long_term_memory()[0]["id"]
    for field, value in (
        ("scope", "user:31"),
        ("channel_id", "10"),
        ("guild_id", "20"),
        ("kind", "entity"),
    ):
        memory._db.execute(
            "INSERT INTO vectors (id,kind,scope,content,timestamp,created_at) VALUES (?, 'ltm','global','other','',0)",
            (field,),
        )
        memory._db.execute(f"UPDATE vectors SET {field}=? WHERE id=?", (value, field))
        assert change(admin, action="replace", note_id=field, content="new").startswith(
            "Error"
        )
        assert change(admin, action="retire", note_id=field).startswith("Error")
    for flag in ("long_term_memory_enabled", "long_term_memory_max_items"):
        admin._control[flag] = 0
        assert change(admin, action="retire", note_id=old).startswith("Error")
        del admin._control[flag]
    assert memory.find_global_notes("Oregano")[0]["id"] == old


def test_change_updates_literal_and_semantic_results(
    admin: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The embedded old version disappears before the new background vector arrives."""
    import numpy as np
    import rag_memory

    memory = admin.memory
    monkeypatch.setattr(rag_memory, "EMBEDDINGS_ENABLED", True)
    unit = np.ones(memory.embed_dim, dtype=np.float32)
    memory._embed_for_query = AsyncMock(return_value=unit)
    memory._embed = AsyncMock(return_value=unit)

    async def check() -> None:
        """Exercise the real background task and query with a fake embedding service."""
        from memory_tools import ManageNoteTool

        tool = ManageNoteTool(admin)
        old = memory.get_long_term_memory()[0]["id"]
        assert await memory._embed_and_store(old, NOTE["summary"])
        assert (await memory.rag_search("boat", kinds=["ltm"]))[0]["id"] == old
        await tool.execute(
            _message(), action="replace", note_id=old, content="Clover is the new name."
        )
        current = memory.find_global_notes("Clover")[0]["id"]
        assert not await memory.rag_search("boat", kinds=["ltm"])
        await asyncio.gather(*memory._embed_tasks)
        assert [
            hit["id"] for hit in await memory.rag_search("boat", kinds=["ltm"])
        ] == [current]
        await tool.execute(_message(), action="retire", note_id=current)
        assert not await memory.rag_search("boat", kinds=["ltm"])
        assert not memory.find_global_notes("Clover")

    asyncio.run(check())


def test_other_scope_conflict_keeps_previous_note(admin: SimpleNamespace) -> None:
    """The unique key can belong to a legacy row outside the global archive."""
    old = admin.memory.get_long_term_memory()[0]
    content = "A different scope owns this one."
    hidden = asyncio.run(admin.memory.add_long_term_memory(content))
    admin.memory._db.execute("UPDATE vectors SET scope='user:31' WHERE id=?", (hidden,))
    result = change(admin, action="replace", note_id=old["id"], content=content)
    assert result.startswith("Error") and "outside the global archive" in result
    assert hidden not in result
    assert admin.memory.find_global_notes("Oregano")[0]["id"] == old["id"]
