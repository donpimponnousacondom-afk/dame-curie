"""Search synthetic transcripts through the real memory writer and visibility checks."""

import asyncio
import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from bot import DameCurieBot, _message_created_at_iso
from rag_memory import RAGMemoryManager
from test_channel_search import room, setup
from transcript_search import Hit, SearchTranscriptTool

type Archive = tuple[SearchTranscriptTool, SimpleNamespace]


@pytest.fixture
def archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Archive]:
    """Use the same fake Discord rooms as live history without a gateway or provider."""
    monkeypatch.setattr("rag_memory.EMBEDDINGS_ENABLED", False)
    live, request = setup(room(48), room(49))
    guild = request.guild
    guild.threads = [room(51)]
    guild.get_channel_or_thread = lambda n: next(
        (ch for ch in guild.text_channels + guild.threads if ch.id == n), None
    )
    bot = live.bot
    bot.memory = RAGMemoryManager(str(tmp_path))
    bot._blacklist = set()
    bot._admins = set()
    bot._turn_observer = SimpleNamespace(test_message_ids=set())
    bot._in_blacklisted_place = lambda ch: str(ch.id) in bot._blacklist
    bot.get_channel = guild.get_channel_or_thread
    bot._is_admin = DameCurieBot._is_admin.__get__(bot)
    bot._summary_input_allowed = DameCurieBot._summary_input_allowed.__get__(bot)
    yield SearchTranscriptTool(bot), request
    bot.memory._db.close()


def retain(
    archive: Archive,
    mid: int | str,
    text: str,
    channel: int = 123,
    **details: object,
) -> None:
    """Give posts the same timestamp by default to exercise numeric ID ordering."""
    tool, _ = archive
    message = {
        "message_id": str(mid),
        "guild_id": "50",
        "author": "Hazel",
        "author_id": "31",
        "timestamp": datetime(2026, 4, 4, 12).astimezone().isoformat(),
        "content": text,
        **details,
    }
    asyncio.run(tool.bot.memory.add_to_channel_memory(str(channel), message))


def test_readable_server_rooms_only(archive: Archive) -> None:
    """Ignore other servers, DMs and unlisted rooms even when stored IDs overlap."""
    tool, request = archive
    retain(archive, 91, "in this room")
    retain(archive, 92, "other room", 48)
    retain(archive, 93, "active thread", 51)
    retain(archive, 94, "excluded DM", guild_id="")
    retain(archive, 95, "excluded server", guild_id="60")
    retain(archive, 96, "excluded unknown", 61)
    retain(archive, request.id, "excluded current input")
    result = asyncio.run(tool.execute(request))
    assert "in this room" in result and "other room" in result
    assert "active thread" in result and "excluded" not in result
    assert "#room-51 (51)" in result and "message_id=93" in result
    assert "Hazel (31)" in result and "incomplete" in result
    local = asyncio.run(tool.execute(request, channel_id="48"))
    assert "other room" in local and local.count("message_id=") == 1
    request.guild.fetch_channel.assert_not_awaited()
    for channel in request.guild.text_channels + request.guild.threads:
        channel.history.assert_not_called()


def test_self_paraphrases_stay_distinct_from_a_speakers_own_words(archive: Archive) -> None:
    """A later reply can give different wording from the speaker's own message."""
    tool, request = archive
    retain(archive, 91, "I'll take the green mug.", author="Lily", author_is_bot=True)
    retain(archive, 92, "Lily asked for a green mug.", author="Lily", author_id="1", author_is_bot=True)
    retain(archive, 93, "What mug?", author="Lily", author_id="93")
    page = asyncio.run(tool.execute(request, query="mug"))
    assert "you/Lily (1): Lily asked for a green mug." in page
    assert "Lily (31) [bot]: I'll take the green mug." in page
    assert "Lily (93): What mug?" in page
    own = asyncio.run(tool.execute(request, author="1"))
    assert "you/Lily (1):" in own and "Lily (31)" not in own
    speaker = asyncio.run(tool.execute(request, author="31"))
    assert "the green mug." in speaker and "a green mug." not in speaker


def test_id_filter_reaches_the_original_past_a_page_of_similar_names(archive: Archive) -> None:
    """Partial display names can refer to several authors. The exact ID skips the other replies."""
    tool, request = archive
    retain(archive, 91, "I'll take the green mug.", author="Lily", author_is_bot=True)
    for mid in range(92, 98):
        retain(archive, mid, "A green mug.", author="Miss Lily", author_id="1", author_is_bot=True)
    ambiguous = asyncio.run(tool.execute(request, author="Lily"))
    assert "offset=5" in ambiguous and "message_id=91" not in ambiguous
    exact = asyncio.run(tool.execute(request, author="31"))
    assert "Lily (31) [bot]: I'll take the green mug." in exact and "Miss Lily" not in exact


def test_voice_channel_text_includes_the_current_room(archive: Archive) -> None:
    """The current room need not appear in the text channel directory."""
    tool, request = archive
    request.channel = room(77)
    retain(archive, 91, "catch the ferry", 77)
    result = asyncio.run(tool.execute(request, query="ferry"))
    assert "catch the ferry" in result and "message_id=91" in result


def test_dm_scan_selects_the_room_in_the_index(archive: Archive) -> None:
    """The DM lookup must not visit all the global facts or other DM messages."""
    from transcript_search import SEARCH_SQL

    tool, _ = archive
    db = tool.bot.memory._db
    db.create_function("fold", 1, str.casefold)
    plan = db.execute(
        "EXPLAIN QUERY PLAN " + SEARCH_SQL,
        {
            "guild": "",
            "rooms": '["123"]',
            "current": "",
            "speaker": "",
            "name": "",
            "phrase": "",
            "around": "",
        },
    ).fetchall()
    assert any("SEARCH v " in r[3] and "channel_id=?" in r[3] for r in plan), [
        r[3] for r in plan
    ]


def test_dm_never_crosses_rooms_or_servers(archive: Archive) -> None:
    """An explicit channel ID cannot move a DM search into another conversation."""
    tool, request = archive
    request.guild = None
    retain(archive, 91, "same DM", guild_id="")
    retain(archive, 92, "private elsewhere", 48, guild_id="")
    retain(archive, 93, "server copy")
    result = asyncio.run(tool.execute(request))
    assert "DM (123)" in result and "same DM" in result
    assert "private elsewhere" not in result and "server copy" not in result
    assert "same DM" in asyncio.run(tool.execute(request, channel_id="123"))
    assert "No matches" in asyncio.run(tool.execute(request, around_id="92"))
    assert "Error" in asyncio.run(tool.execute(request, channel_id="48"))
    tool.bot._blacklist.add("123")
    assert "Unknown Channel" in asyncio.run(tool.execute(request))


@pytest.mark.parametrize(
    "reason", ["View Channel", "Read Message History", "Unknown Channel"]
)
def test_room_permission_applies_to_context_and_explicit_targets(
    archive: Archive, reason: str
) -> None:
    """A denied room cannot contribute matches, nearby posts or a substitute page."""
    tool, request = archive
    denied = request.guild.get_channel_or_thread(48)
    denied.permissions_for = lambda _: SimpleNamespace(
        read_messages=reason != "View Channel",
        read_message_history=reason != "Read Message History",
    )
    if reason == "Unknown Channel":
        tool.bot._blacklist.add("48")
    retain(archive, 90, "public")
    retain(archive, 91, "hidden", 48)
    assert "hidden" not in asyncio.run(tool.execute(request))
    assert "No matches" in asyncio.run(tool.execute(request, around_id="91"))
    failed = asyncio.run(tool.execute(request, channel_id="48"))
    assert reason in failed and "public" not in failed and "hidden" not in failed
    request.guild.fetch_channel.assert_not_awaited()


def test_only_explicit_targets_resolve_archived_threads(archive: Archive) -> None:
    """Use guild resolution for one missing thread and surface a failed lookup."""
    tool, request = archive
    retain(archive, 91, "retained thread", 59)
    old = room(59)
    old.archived = True
    request.guild.threads.append(old)
    assert "No matches" in asyncio.run(tool.execute(request))
    request.guild.threads.remove(old)
    request.guild.fetch_channel.assert_not_awaited()
    failed = asyncio.run(tool.execute(request, channel_id="60"))
    assert failed.startswith("Error") and "another server" in failed
    request.guild.fetch_channel = AsyncMock(return_value=old)
    result = asyncio.run(tool.execute(request, channel_id="59", around_id="91"))
    assert "retained thread" in result
    assert [call.args for call in request.guild.fetch_channel.await_args_list] == [
        (59,),
        (59,),
    ]
    old.history.assert_not_called()


def test_current_thread_membership_applies_to_the_selected_page(
    archive: Archive,
) -> None:
    """Parent room permissions cannot prove the bot still has access to a private thread."""
    tool, request = archive
    thread = Mock(spec=discord.Thread)
    thread.id = 51
    thread.name = "member thread"
    thread.archived = False
    thread.permissions_for = room(51).permissions_for
    thread.is_private.return_value = True
    request.guild.threads[:] = [thread]
    retain(archive, 91, "private post", 51)
    retain(archive, 92, "public post")
    result = asyncio.run(tool.execute(request, query="public post"))
    assert "public post" in result
    request.guild.fetch_channel.assert_not_awaited()
    request.guild.fetch_channel = AsyncMock(
        side_effect=discord.InvalidData("thread access lost")
    )
    result = asyncio.run(tool.execute(request, query="private post"))
    assert result.startswith("Error") and "thread access lost" in result
    assert "private post" not in result
    request.guild.fetch_channel = AsyncMock(return_value=thread)
    shown = asyncio.run(tool.execute(request, channel_id="51"))
    assert "private post" in shown
    request.guild.fetch_channel.assert_awaited_once_with(51)


def test_open_a_long_message_for_its_exact_final_words(archive: Archive) -> None:
    """The search preview can clip the end. Opening the hit must recover the stored wording."""
    tool, request = archive
    retain(archive, 91, "Longship " + "x" * 1700 + " entire last line.")
    preview = asyncio.run(tool.execute(request, query="Longship"))
    assert "entire last line" not in preview and "message_id=91" in preview
    focus = asyncio.run(tool.execute(request, around_id="91"))
    assert "entire last line." in focus


def test_archived_target_disappears_during_the_read(archive: Archive) -> None:
    """An uncached target has no gateway evidence at the end of the scan."""
    tool, request = archive
    retain(archive, 91, "retained thread", 59)
    old = room(59)
    old.archived = True
    request.guild.fetch_channel = AsyncMock(
        side_effect=[old, discord.InvalidData("thread removed")]
    )
    result = asyncio.run(tool.execute(request, channel_id="59", around_id="91"))
    assert "retained thread" not in result and "thread removed" in result


@pytest.mark.parametrize("replace", [False, True])
def test_dm_delivery_links_do_not_create_server_work(
    archive: Archive, replace: bool
) -> None:
    """Link a later chunk or edited progress post only to its own DM request."""
    from response_observability import record_delivery

    tool, request = archive
    request.guild = request.channel.guild = None
    retain(archive, 91, "before the pause", guild_id="")
    retain(archive, 92, "unrelated", guild_id="")
    retain(
        archive, 93, "after the pause", guild_id="", author_is_bot=True, author_id="1"
    )
    record_delivery(
        tool.bot,
        request.channel,
        SimpleNamespace(id=93),
        None,
        replace=replace,
        reply_source=SimpleNamespace(id=91),
    )
    result = asyncio.run(tool.execute(request, around_id="93", limit=2))
    assert "before the pause" in result and "reply_to=91" in result
    assert "unrelated" not in result
    assert not tool.bot.memory._summary_activity
    assert not tool.bot.memory._summary_links_changed


def test_blacklisted_authors_smoke_system_and_tool_rows_do_not_page(
    archive: Archive,
) -> None:
    """Only Discord posts count. Keep the existing administrator exception."""
    tool, request = archive
    tool.bot._blacklist.update({"41", "42"})
    tool.bot._admins.add("42")
    tool.bot._turn_observer.test_message_ids.add("104")
    retain(archive, 98, "older")
    retain(archive, 99, "excluded blocked", author_id="41")
    retain(archive, 100, "admin answer", author_id="42", author_is_bot=True)
    retain(archive, 101, "excluded tool", is_tool=True)
    retain(archive, 102, "excluded trace", tool_name="search_messages")
    retain(archive, 103, "excluded event")
    tool.bot.memory._db.execute("UPDATE vectors SET source='system' WHERE id='103'")
    retain(archive, 104, "excluded smoke")
    retain(archive, "bot_reply:105", "excluded synthetic", author_is_bot=True)
    retain(archive, 106, "excluded system", author_id="system")
    page = asyncio.run(tool.execute(request, limit=1))
    assert "admin answer" in page and "offset=1" in page
    page = asyncio.run(tool.execute(request, limit=1, offset=1))
    assert "older" in page and "offset=" not in page
    assert "excluded" not in asyncio.run(tool.execute(request))
    for target in ("99", "101", "104"):
        assert "No matches" in asyncio.run(tool.execute(request, around_id=target))


def test_literal_casefolded_text_and_display_name(archive: Archive) -> None:
    """A Unicode expansion before the match must not shift the displayed snippet."""
    tool, request = archive
    text = "ß" * 700 + " Straße_50% " + "y" * 700
    retain(archive, 101, text, author="Léa Z")
    retain(archive, 102, text, author="31", author_id="42")
    retain(archive, 103, "StraßeX50 apples", author="Léa Z")
    result = asyncio.run(tool.execute(request, query="STRASSE_50%", author="ÉA"))
    assert "Straße_50%" in result and "Léa Z (31)" in result
    assert "y" * 400 not in result and result.count("message_id=") == 1
    for author in ("31", 31):
        ids = asyncio.run(tool.execute(request, author=author))
        assert (
            "message_id=101" in ids
            and "message_id=103" in ids
            and "message_id=102" not in ids
        )


def test_literal_search_excludes_the_harness_date_only(archive: Archive) -> None:
    """A search by phrase must not match the stored timestamp on every post."""
    tool, request = archive
    when = datetime(2026, 4, 4, 12).astimezone()
    prefix = when.strftime("[%Y-%m-%d %H:%M:%S %Z] ")
    retain(archive, 91, prefix + "Hello")
    retain(archive, 92, prefix + "The date is 2026-04-04")
    retain(archive, 93, prefix + prefix + "Manual quote")
    result = asyncio.run(tool.execute(request, query="2026-04-04"))
    assert "message_id=91" not in result and "message_id=92" in result
    assert "message_id=93" in result and result.count(prefix) == 1
    assert prefix not in asyncio.run(tool.execute(request, query="hello"))


def test_local_calendar_boundaries(archive: Archive) -> None:
    """Convert stored Discord timestamps before applying the half-open date range."""
    tool, request = archive
    start, end = datetime(2026, 4, 4), datetime(2026, 4, 5)
    tick = timedelta(microseconds=1)
    for mid, when in enumerate((start - tick, start, end - tick, end), 91):
        stamp = _message_created_at_iso(SimpleNamespace(created_at=when.astimezone()))
        retain(archive, mid, "overnight", timestamp=stamp)
    result = asyncio.run(tool.execute(request, after="2026-04-04", before="2026-04-05"))
    assert "2026-04-04T00:00:00" in result and "2026-04-04T23:59:59" in result
    assert result.index("message_id=93") < result.index("message_id=92")
    assert "message_id=91" not in result and "message_id=94" not in result


def test_edited_parent_and_linked_reply_outrank_neighbors(archive: Archive) -> None:
    """Look up actual posts instead of the copied parent text in a reply."""
    tool, request = archive
    retain(archive, 101, "stale quotation")
    for mid in (102, 103, 104, 106, 107, 108):
        retain(archive, mid, f"neighbor {mid}")
    retain(
        archive,
        105,
        "focus",
        author_id="42",
        reply_to_message_id="101",
        reply_to_author_id="31",
        reply_to_content="stale quotation",
    )
    retain(archive, 109, "bot reply", author_is_bot=True, author_id="1")
    tool.bot.memory.record_summary_link("123", "109", "105")
    retain(archive, 110, "other room", 48, reply_to_message_id="105")
    retain(archive, 101, "edited parent")
    result = asyncio.run(tool.execute(request, around_id="105"))
    assert "stale quotation" not in result and "other room" not in result
    assert "reply_to=101" in result and "reply_to=105" in result
    expected = ["edited parent", "neighbor 104", "focus", "neighbor 106", "bot reply"]
    positions = [result.index(text) for text in expected]
    assert positions == sorted(positions) and result.count("message_id=") == 5
    assert "No matches" in asyncio.run(tool.execute(request, query="stale quotation"))
    assert "No matches" in asyncio.run(
        tool.execute(request, around_id="105", channel_id="48")
    )
    tool.bot._blacklist.add("31")
    page = asyncio.run(tool.execute(request, around_id="105"))
    assert "edited parent" not in page and "reply_to=101" not in page
    assert "bot reply" in page and "focus" in page


def test_mismatched_parent_author_and_wrong_link_room(archive: Archive) -> None:
    """Neither an incorrect attribution nor a cross-room delivery proves a reply."""
    tool, request = archive
    retain(archive, 91, "old post")
    retain(archive, 92, "closer neighbor")
    retain(archive, 93, "anchor", reply_to_message_id="91", reply_to_author_id="41")
    retain(archive, 94, "later neighbor")
    retain(archive, 95, "distant bot", author_is_bot=True)
    tool.bot.memory.record_summary_link("48", "95", "93")
    result = asyncio.run(tool.execute(request, around_id="93", limit=3))
    assert "closer neighbor" in result and "later neighbor" in result
    assert "old post" not in result and "distant bot" not in result
    assert "reply_to=" not in asyncio.run(tool.execute(request, around_id="93"))
    focus = asyncio.run(tool.execute(request, around_id="93", limit=1))
    assert "anchor" in focus and focus.count("message_id=") == 1


def test_limit_and_end_of_results(archive: Archive) -> None:
    """The continuation offset counts returned messages even at the hard cap."""
    tool, request = archive
    for mid in range(90, 110):
        retain(archive, mid, "aboard")
    first = asyncio.run(tool.execute(request, query="aboard"))
    assert first.count("message_id=") == 5 and "offset=5" in first
    rest = asyncio.run(tool.execute(request, query="aboard", offset=5, limit=90))
    assert rest.count("message_id=") == 15 and "offset=" not in rest
    assert rest.index("message_id=100") < rest.index("message_id=99")
    assert "message_id=105" not in rest and "message_id=104" in rest
    assert "No matches" in asyncio.run(tool.execute(request, offset=20))


@pytest.mark.parametrize(
    "filters",
    [
        {"query": " "},
        {"author": []},
        {"author": "0"},
        {"author": -1},
        {"author": True},
        {"channel_id": "0"},
        {"around_id": "x"},
        {"limit": False},
        {"limit": 0},
        {"offset": -1},
        {"offset": "1"},
        {"after": "20260401"},
        {"after": "2026-W04-1"},
        {"before": "2026-02-29"},
        {"before": 2026},
        {"before": ""},
        {"after": "2026-04-04", "before": "2026-04-04"},
        {"around_id": "92", "author": "31"},
        {"around_id": "92", "offset": 1},
    ],
)
def test_invalid_filters_cannot_widen_a_search(
    archive: Archive, filters: dict[str, object]
) -> None:
    """Reject malformed requests before a room lookup or an archive scan."""
    tool, request = archive
    result = asyncio.run(tool.execute(request, **{"channel_id": "99", **filters}))
    assert result.startswith("Error")
    request.guild.fetch_channel.assert_not_awaited()


@pytest.mark.parametrize(
    "setting",
    [{"memory_history_messages": 0}, {"disabled_tools": ["search_transcript"]}],
)
def test_operator_switches_apply_before_resolution(
    archive: Archive, setting: dict[str, object]
) -> None:
    """A disabled transcript tool makes no requests for missing threads."""
    tool, request = archive
    tool.bot._control.update(setting)
    result = asyncio.run(tool.execute(request, channel_id="99"))
    assert "disabled" in result or "off" in result
    request.guild.fetch_channel.assert_not_awaited()


@pytest.mark.parametrize("change", ["room", "author", "edit", "setting"])
def test_visibility_and_revision_rechecked(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Change the target on the event loop after the worker finishes."""
    tool, request = archive
    retain(archive, 91, "earlier evidence", 48)
    run = asyncio.to_thread

    async def scan(function: Callable[..., list[Hit]], *args: object) -> list[Hit]:
        """Simulate a concurrent update without touching Discord state from the worker."""
        hits = await run(function, *args)
        if change == "room":
            request.guild.text_channels.remove(request.guild.get_channel_or_thread(48))
        elif change == "author":
            tool.bot._blacklist.add("31")
        elif change == "setting":
            tool.bot._control["memory_history_messages"] = 0
        else:
            tool.bot.memory._db.execute(
                "UPDATE vectors SET updated_at=updated_at+1 WHERE id='91'"
            )
        return hits

    monkeypatch.setattr(asyncio, "to_thread", scan)
    result = asyncio.run(tool.execute(request, channel_id="48"))
    assert "earlier evidence" not in result
    if change == "edit":
        assert "changed during transcript search" in result


def test_worker_and_page_reads(
    archive: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scan read-only off the loop and fetch only selected bodies on it."""
    tool, request = archive
    for mid in range(90, 99):
        retain(archive, mid, "cargo", reply_to_content="z" * 100_000)
    db = tool.bot.memory._db
    calls: list[str] = []
    db.set_trace_callback(calls.append)
    connect = sqlite3.connect
    loop_thread = threading.get_ident()

    def read_only(source: str, *, uri: bool) -> sqlite3.Connection:
        """Require a private read-only connection in the worker thread."""
        assert threading.get_ident() != loop_thread
        assert uri and source.endswith("?mode=ro")
        return connect(source, uri=uri)

    monkeypatch.setattr(sqlite3, "connect", read_only)
    page = asyncio.run(tool.execute(request, query="cargo", limit=1))
    assert "cargo" in page and len(calls) == 1
    assert calls[0].startswith("SELECT") and "metadata" not in calls[0]


def test_broken_metadata_is_a_visible_error(
    archive: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A storage failure must never appear as an empty result."""
    tool, request = archive
    retain(archive, 90, "cargo")
    tool.bot.memory._db.execute("UPDATE vectors SET metadata='{' WHERE id='90'")
    report = Mock()
    monkeypatch.setattr("transcript_search.capture_incident", report)
    result = asyncio.run(tool.execute(request))
    assert result.startswith("Error") and "malformed JSON" in result
    report.assert_called_once()


def test_unknown_filter_cannot_silently_broaden_the_request(archive: Archive) -> None:
    """A misspelled author filter cannot retrieve every other speaker."""
    tool, request = archive
    result = asyncio.run(tool.execute(request, author_id="93"))
    assert result.startswith("Error") and "author_id" in result
