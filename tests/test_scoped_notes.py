"""Search and correct visible watcher facts through the chat tools."""

import asyncio
import json
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import DameCurieBot
from memory_tools import SearchNotesTool
from rag_memory import RAGMemoryManager
from test_generation_policy import shared_bot as shared_bot
from test_memory_writes import change
from test_prompt_tiers import _bot, _message
from test_watch_adaptation import FakeDM


@pytest.fixture
def bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """Give the test speaker access to both archives without background requests."""
    monkeypatch.setattr("rag_memory.EMBEDDINGS_ENABLED", False)
    memory = RAGMemoryManager(str(tmp_path))
    control = {
        "cross_context_enabled": True,
        "cross_context_max_items": 10,
        "long_term_memory_enabled": True,
    }
    admin = _bot(memory, control)
    admin._is_admin = lambda uid: uid == 456
    with closing(memory._db):
        yield admin


@pytest.mark.parametrize("direct", [True, False])
def test_search_uses_the_current_conversation(
    bot: SimpleNamespace, direct: bool
) -> None:
    """An administrator can search only the scopes that apply to this conversation."""
    message = _message()
    if direct:
        message.channel = FakeDM(123)
    else:
        message.guild = SimpleNamespace(id=22)
    scopes = {
        "global": ("Fennel", True),
        "user:456": ("Sage", True),
        "channel:123": ("Parsley", True),
        "guild:22": ("Cumin", not direct),
        "dm:456": ("Basil", direct),
        "user:78": ("Thyme", False),
        "channel:65": ("Mint", False),
        "guild:51": ("Clover", False),
        "dm:78": ("Oregano", False),
    }
    for scope, (name, _) in scopes.items():
        note = {
            "content": f"Boat named {name}.",
            "scope": scope,
            "source_kind": "guild",
        }
        asyncio.run(bot.memory.add_shared_context(note))
    report = asyncio.run(SearchNotesTool(bot).execute(message, query="boat named"))
    for scope, (name, visible) in scopes.items():
        assert (name in report) is visible
        if scope != "global":
            assert scope not in report


@pytest.mark.parametrize("admin", [True, False])
def test_private_notes_and_edit_tokens(bot: SimpleNamespace, admin: bool) -> None:
    """A speaker can read their private fact without permission to change it."""
    bot._is_admin = lambda uid: admin
    add = bot.memory.add_shared_context
    own = {"scope": "user:456", "visibility": "private", "source_user_id": "456"}
    cid = asyncio.run(add({**own, "content": "Boat Hazel"}))
    asyncio.run(add({**own, "content": "Boat Ash", "source_user_id": "81"}))
    asyncio.run(add({**own, "content": "Boat Oak", "visibility": "admin_only"}))
    asyncio.run(add({**own, "content": "Boat Elm", "expires_at": "2000-01-01"}))
    report = asyncio.run(SearchNotesTool(bot).execute(_message(), query="Boat"))
    assert "Hazel" in report and "Elm" not in report
    assert ("Ash" in report) is admin and ("Oak" in report) is admin
    if admin:
        assert f"note_id=shared:{cid}" in report
    else:
        assert cid not in report and "note_id=" not in report
        before = asyncio.run(bot.memory.list_shared_context())
        for action, text in (("retire", ""), ("replace", "New boat")):
            result = change(bot, action=action, note_id=f"shared:{cid}", content=text)
            assert "administrator" in result and cid not in result
        assert asyncio.run(bot.memory.list_shared_context()) == before


def test_identical_notes_keep_independent_controls(bot: SimpleNamespace) -> None:
    """Saving a global note leaves the matching watcher fact independently editable."""
    text = "Hazel sails on Sundays."
    cid = asyncio.run(bot.memory.add_shared_context({"content": text}))
    assert "Saved" in change(bot, action="save", content=text)
    (saved,) = bot.memory.find_global_notes(text)
    search = SearchNotesTool(bot)
    report = asyncio.run(search.execute(_message(), query="Hazel"))
    assert report.count(text) == 2
    assert "1 global, 1 shared" in report
    assert f"note_id={saved['id']}" in report and f"note_id=shared:{cid}" in report
    bot._control["cross_context_enabled"] = False
    report = asyncio.run(search.execute(_message(), query="Hazel"))
    assert saved["id"] in report and cid not in report
    assert change(bot, action="retire", note_id=f"shared:{cid}").startswith("Error")
    bot._control.update(cross_context_enabled=True, long_term_memory_enabled=False)
    report = asyncio.run(search.execute(_message(), query="Hazel"))
    assert saved["id"] not in report and f"note_id=shared:{cid}" in report
    assert change(bot, action="save", content="Clover").startswith("Error")
    assert "Retired" in change(bot, action="retire", note_id=f"shared:{cid}")
    assert not asyncio.run(bot.memory.list_shared_context())
    assert bot.memory.find_global_notes(text) == [saved]


def test_watcher_correction_updates_the_profile(
    bot: SimpleNamespace, shared_bot: DameCurieBot
) -> None:
    """The old mirror cannot restore the original wording or its attribution."""
    memory = shared_bot.memory = bot.memory
    post = _message()
    post.content = "Hazel owns Oregano."
    post.guild = SimpleNamespace(id=192845673019284567)
    now = datetime.now().astimezone()
    post.created_at = now - timedelta(days=2)
    shared_bot.ai_provider.generate_response.return_value = json.dumps(
        {
            "should_store": True,
            "summary": post.content,
            "importance": 8,
            "tags": ["boats"],
        }
    )
    asyncio.run(shared_bot._extract_shared_context_fact(post))
    (note,) = asyncio.run(memory.list_shared_context())
    old = note["id"]
    expiry = (now + timedelta(days=1)).isoformat()
    assert asyncio.run(memory.update_shared_context(old, {"expires_at": expiry}))
    (original,) = asyncio.run(memory.get_entity_facts("456"))
    assert original["origin"] == "entity"
    search = SearchNotesTool(bot)
    report = asyncio.run(
        search.execute(_message(), query="Oregano", before=now.date().isoformat())
    )
    assert f"note_id=shared:{old}" in report and str(post.guild.id) not in report
    text = "Hazel owns Clover."
    result = change(bot, action="replace", note_id=f"shared:{old}", content=text)
    (current,) = asyncio.run(memory.list_shared_context())
    token = f"shared:{current['id']}"
    assert current["id"] != old and f"note_id={token}" in result
    for key in ("scope", "source_user_id", "visibility", "importance", "tags"):
        assert current[key] == note[key]
    assert "user:456" not in result and current["expires_at"] == expiry
    assert current["source_kind"] == "admin" and current["content"] == text
    assert "source_timestamp" not in current and "source_message_id" not in current
    report = asyncio.run(search.execute(_message(), query="Hazel"))
    assert token in report and text in report and "Oregano" not in report
    (profile,) = asyncio.run(memory.get_entity_facts("456"))
    assert profile["content"] == text
    assert change(bot, action="retire", note_id=f"shared:{old}").startswith("Error")
    assert "Retired" in change(bot, action="retire", note_id=token)
    assert not asyncio.run(memory.get_entity_facts("456"))
    assert not asyncio.run(memory.list_shared_context())
    assert not memory.find_global_notes("Hazel")


@pytest.mark.parametrize(
    "updates", [{"scope": "guild:22"}, {"expires_at": "2000-01-01"}]
)
def test_edit_rechecks_visibility(
    bot: SimpleNamespace, updates: dict[str, str]
) -> None:
    """A token from an earlier search cannot override a move or an expiry."""
    note = {"content": "Boat Hazel", "scope": "user:456"}
    cid = asyncio.run(bot.memory.add_shared_context(note))
    search = SearchNotesTool(bot)
    assert f"note_id=shared:{cid}" in asyncio.run(
        search.execute(_message(), query="Hazel")
    )
    assert asyncio.run(bot.memory.update_shared_context(cid, updates))
    assert note["content"] not in asyncio.run(search.execute(_message(), query="Hazel"))
    before = asyncio.run(bot.memory.list_shared_context())
    for action, text in (("retire", ""), ("replace", "New boat")):
        result = change(bot, action=action, note_id=f"shared:{cid}", content=text)
        assert (
            result.startswith("Error")
            and "Hazel" not in result
            and "guild:22" not in result
        )
    assert asyncio.run(bot.memory.list_shared_context()) == before


def test_command_and_tool_ids(
    bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A context command uses the raw row ID. The tool requires its shared prefix."""
    monkeypatch.setattr("bot.send_harness", AsyncMock())
    message = _message()
    command = DameCurieBot._handle_context_command
    asyncio.run(command(bot, message, "add channel:123 Boat Hazel"))
    (row,) = asyncio.run(bot.memory.list_shared_context())
    cid = row["id"]
    report = asyncio.run(SearchNotesTool(bot).execute(message, query="Hazel"))
    assert f"note_id=shared:{cid}" in report and "channel:123" not in report
    assert change(bot, action="retire", note_id=cid).startswith("Error")
    asyncio.run(command(bot, message, f"forget {cid}"))
    assert "Boat Hazel" not in asyncio.run(
        SearchNotesTool(bot).execute(message, query="Hazel")
    )
    assert change(bot, action="retire", note_id=f"shared:{cid}").startswith("Error")


def test_revision_retains_evidence_and_survives_restart(
    bot: SimpleNamespace, tmp_path: Path
) -> None:
    """A restart must keep the correction, the source record and the permission actor."""
    source = {
        "scope": "channel:123",
        "content": "The ferry sails on Thursday.",
        "source_message_id": "314",
        "source_timestamp": "2026-02-01",
        "source_kind": "guild",
        "tags": ["ferry"],
    }
    old = asyncio.run(bot.memory.add_shared_context(source))
    edit = {
        "action": "replace",
        "note_id": f"shared:{old}",
        "content": "The ferry sails on Sunday.",
    }
    assert "Replaced" in change(bot, **edit)
    reopened = RAGMemoryManager(str(tmp_path))
    bot.memory = reopened
    with closing(reopened._db):
        (active,) = asyncio.run(reopened.list_shared_context())
        cid = active["id"]
        assert cid != old and active["supersedes"] == [old]
        rev = reopened._db.execute(
            "SELECT * FROM shared_note_revisions WHERE id=?", (old,)
        ).fetchone()
        assert rev["superseded_by"] == cid and rev["content"] == source["content"]
        assert json.loads(rev["metadata"])["source_message_id"] == "314"
        record = json.loads(rev["retirement"])
        assert record["actor_id"] == "456" and record["message_id"] == "789"
        assert record["action"] == "replace" and record == active["change"]
        result = asyncio.run(SearchNotesTool(bot).execute(_message(), query="ferry"))
        assert (
            "Sunday" in result and "Thursday" not in result and "[admin note]" in result
        )
        assert change(bot, **edit).startswith("Error")
        assert "Unchanged" in change(bot, **(edit | {"note_id": f"shared:{cid}"}))
        assert "Retired" in change(bot, action="retire", note_id=f"shared:{cid}")
        assert (
            reopened._db.execute(
                "SELECT COUNT(*) FROM shared_note_revisions"
            ).fetchone()[0]
            == 2
        )


def test_shared_change_rolls_back_both_writes(bot: SimpleNamespace) -> None:
    """No revision can commit when the active update fails."""
    old = asyncio.run(bot.memory.add_shared_context({"content": "Rusty lighthouse"}))
    db = bot.memory._db
    db.execute(
        "CREATE TRIGGER stop_edit BEFORE UPDATE OF content ON vectors "
        "BEGIN SELECT RAISE(ABORT,'cannot replace shared fact'); END"
    )
    result = change(
        bot, action="replace", note_id=f"shared:{old}", content="Blue lighthouse"
    )
    assert result.startswith("Error") and "cannot replace shared fact" in result
    assert db.execute("SELECT COUNT(*) FROM shared_note_revisions").fetchone()[0] == 0
    report = asyncio.run(SearchNotesTool(bot).execute(_message(), query="lighthouse"))
    assert "Rusty" in report and "Blue" not in report


def test_page_both_collections_by_source_date(bot: SimpleNamespace) -> None:
    """Search one timeline, even with no shared embeddings and a one-note page."""
    bot._control["long_term_memory_max_items"] = 1
    bot._control["disabled_tools"] = ["manage_note"]
    assert "Saved" in change(bot, action="save", content="Hazel booked the ferry.")
    for day, colour in ((3, "orange"), (2, "blue")):
        asyncio.run(
            bot.memory.add_shared_context(
                {
                    "content": f"Hazel painted it {colour}.",
                    "source_timestamp": f"2000-03-{day:02d}",
                }
            )
        )
    search = SearchNotesTool(bot)
    for index, expected in enumerate(("booked", "orange", "blue")):
        result = asyncio.run(search.execute(_message(), query="HAZEL", offset=index))
        assert expected in result and "note_id=" not in result
        assert ("offset=" in result) == (index < 2)
    result = asyncio.run(search.execute(_message(), query="Hazel", before="2000-03-03"))
    assert "blue" in result and "orange" not in result and "booked" not in result


@pytest.mark.parametrize("configured", [0, -1, "0"])
def test_shared_search_follows_prompt_limits(
    bot: SimpleNamespace, configured: int | str
) -> None:
    """The prompt clamps the count. Only the switch disables the shared collection."""
    bot._control["cross_context_max_items"] = configured
    cid = asyncio.run(bot.memory.add_shared_context({"content": "Boat Hazel"}))
    report = asyncio.run(SearchNotesTool(bot).execute(_message(), query="Boat"))
    assert f"note_id=shared:{cid}" in report
    assert "Retired" in change(bot, action="retire", note_id=f"shared:{cid}")


def test_replace_conflict_keeps_both_originals(bot: SimpleNamespace) -> None:
    """An existing administrator note can have an older content key."""
    memory = bot.memory
    target = asyncio.run(memory.add_shared_context({"content": "Maple"}))
    other = asyncio.run(
        memory.add_shared_context({"content": "Gorse", "source_kind": "admin"})
    )
    memory._db.execute("UPDATE vectors SET content_hash='legacy' WHERE id=?", (other,))
    before = asyncio.run(memory.list_shared_context())
    result = change(bot, action="replace", note_id=f"shared:{target}", content="Gorse")
    assert result.startswith("Error") and "already exists" in result
    assert asyncio.run(memory.list_shared_context()) == before
    assert (
        memory._db.execute("SELECT COUNT(*) FROM shared_note_revisions").fetchone()[0]
        == 0
    )


@pytest.mark.parametrize("action", ["retire", "replace"])
def test_watcher_cannot_restore_the_same_evidence(
    bot: SimpleNamespace, action: str
) -> None:
    """A later post can confirm the fact. Reprocessing the original cannot."""
    entry = {
        "scope": "user:456",
        "source_user_id": "456",
        "source_message_id": "4563",
        "source_kind": "guild",
        "content": "Hazel owns the Oregano.",
    }
    memory = bot.memory
    original = asyncio.run(memory.add_shared_context(entry))
    text = "Hazel owns the Clover." if action == "replace" else ""
    assert not change(
        bot, action=action, note_id=f"shared:{original}", content=text
    ).startswith("Error")
    with pytest.raises(ValueError, match="retired"):
        asyncio.run(memory.add_shared_context(entry))
    assert all(
        row["content"] != entry["content"]
        for row in asyncio.run(memory.list_shared_context())
    )
    next_id = asyncio.run(
        memory.add_shared_context(entry | {"source_message_id": "4564"})
    )
    assert next_id and next_id != original


def test_save_with_shared_id_explains_the_argument(bot: SimpleNamespace) -> None:
    """An administrator needs the correct action, not different permissions."""
    cid = asyncio.run(bot.memory.add_shared_context({"content": "Boat Hazel"}))
    result = change(bot, action="save", content="Boat Oak", note_id=f"shared:{cid}")
    assert result.startswith("Error") and "only for replace or retire" in result
    assert "only an administrator" not in result
    assert not bot.memory.find_global_notes("Boat Oak")
    assert asyncio.run(bot.memory.list_shared_context())[0]["id"] == cid
