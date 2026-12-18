"""Look up retained Discord messages without embedding or fetching posts."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from itertools import chain, islice
from pathlib import Path
from typing import Any

import discord

from discord_history import (
    MAX_EXCERPT,
    _discord_id,
    _history_error,
    _history_target,
    _speaker_label,
)
from error_reporting import capture_incident, describe_failure
from note_recall import note_time
from tools import Tool
from utils import _safe_int, _stored_chat_text

MAX_RESULTS = 15
SEARCH_SQL = """
SELECT v.id, v.channel_id, v.author_id, v.timestamp, v.updated_at,
       CASE WHEN :around != '' THEN coalesce(
           nullif(json_extract(v.metadata,'$.reply_to_message_id'),''),
           CASE WHEN v.kind='bot_output' THEN (
               SELECT parent_id FROM summary_links
               WHERE message_id=v.id AND channel_id=v.channel_id
           ) END) END,
       CASE WHEN :around != '' THEN json_extract(v.metadata,'$.reply_to_author_id') END,
       CASE WHEN :phrase != '' THEN v.content END
FROM vectors v
WHERE v.guild_id=:guild AND v.channel_id IN (SELECT value FROM json_each(:rooms))
  AND v.kind IN ('message','bot_output')
  AND ((v.kind='message' AND v.source='user') OR (v.kind='bot_output' AND v.source='bot'))
  AND v.id != :current AND v.id GLOB '[1-9]*' AND v.id NOT GLOB '*[^0-9]*'
  AND v.author_id GLOB '[1-9]*' AND v.author_id NOT GLOB '*[^0-9]*'
  AND (:speaker='' OR v.author_id=:speaker)
  AND (:name='' OR instr(fold(v.author),:name))
  AND (:phrase='' OR instr(fold(v.content),:phrase))
  AND coalesce(json_extract(v.metadata,'$.is_tool'),0)=0
  AND coalesce(json_extract(v.metadata,'$.tool_name'),'')=''
"""


@dataclass(frozen=True, slots=True)
class Search:
    """Pass only immutable scope and filter values to the database worker."""

    guild: str
    current: str
    phrase: str
    author: str
    after: date | None
    before: date | None
    around: str
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class Hit:
    """Keep identifiers and revisions until the event loop checks the page."""

    id: str
    room: str
    author: str
    time: datetime
    revision: float
    parent: str
    expected: str

    def answers(self, post: Hit) -> bool:
        """Verify the actual parent and its author before attributing a reply."""
        return (
            self.parent == post.id
            and self.room == post.room
            and int(self.id) > int(post.id)
            and (not self.expected or self.expected == post.author)
        )


def _day(key: str, value: str | None) -> date | None:
    """Reject alternate ISO formats so a filter always means a local calendar day."""
    if value is None:
        return None
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a local date in YYYY-MM-DD format") from exc
    if day.isoformat() != value:
        raise ValueError(f"{key} must be a local date in YYYY-MM-DD format")
    return day


def _speaker(author: str | int | None) -> str:
    """Distinguish a numeric Discord ID from a partial display name."""
    if author is None:
        return ""
    if type(author) is int:
        return str(_discord_id("author", str(author)))
    if not isinstance(author, str) or not author.strip():
        raise ValueError("author must be a Discord ID or part of a name")
    name = author.strip().casefold()
    return str(_discord_id("author", name)) if name.isdecimal() else name


def _rooms(bot: Any, message: discord.Message, target: Any) -> dict[str, str]:
    """Check current room permissions both before a search and before disclosure."""
    guild = message.guild
    if not guild:
        if bot._in_blacklisted_place(message.channel):
            raise ValueError("Unknown Channel")
        return {str(message.channel.id): "DM"}
    if target:
        if reason := _history_error(bot, target, guild):
            raise ValueError(f"cannot read channel_id {target.id}. {reason}")
        if not hasattr(target, "history"):
            raise ValueError(f"channel_id {target.id} does not support message history")
        return {str(target.id): f"#{target.name}"}
    return {
        str(room.id): f"#{room.name}"
        for room in chain((message.channel,), guild.text_channels, guild.threads)
        if not getattr(room, "archived", False) and not _history_error(bot, room, guild)
    }


def _nearby(hits: list[Hit], around: str) -> list[Hit]:
    """Give distant parents and replies priority over unrelated adjacent messages."""
    index = next((i for i, hit in enumerate(hits) if hit.id == around), None)
    if index is None:
        return []
    anchor = hits[index]

    def distance(item: tuple[int, Hit]) -> tuple[int, int]:
        """Resolve ties within a relationship by distance from the anchor."""
        i, hit = item
        if i == index:
            return 0, 0
        if anchor.answers(hit):
            return 1, 0
        return (2 if hit.answers(anchor) else 3), abs(i - index)

    return [hit for _, hit in sorted(enumerate(hits), key=distance)]


def _find(path: Path, search: Search, rooms: tuple[str, ...]) -> list[Hit]:
    """Scan retained chat and return only the matching references to the event loop."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.create_function("fold", 1, str.casefold)
        if search.around:
            row = db.execute(
                "SELECT channel_id FROM vectors WHERE id=? AND guild_id=? "
                "AND channel_id IN (SELECT value FROM json_each(?))",
                (search.around, search.guild, json.dumps(rooms)),
            ).fetchone()
            if not row:
                return []
            rooms = (row[0],)
        rows = db.execute(
            SEARCH_SQL,
            {
                "guild": search.guild,
                "rooms": json.dumps(rooms),
                "current": search.current,
                "speaker": search.author if search.author.isdecimal() else "",
                "name": "" if search.author.isdecimal() else search.author,
                "phrase": search.phrase,
                "around": search.around,
            },
        )
        hits = []
        for mid, room, author, stamp, revision, parent, expected, body in rows:
            try:
                when = note_time(stamp)
            except (TypeError, ValueError, OverflowError) as exc:
                raise RuntimeError(
                    f"invalid timestamp for transcript message {mid}"
                ) from exc
            if (search.after and when.date() < search.after) or (
                search.before and when.date() >= search.before
            ):
                continue
            if search.phrase:
                text = _stored_chat_text({"timestamp": when, "content": body})
                if search.phrase not in text.casefold():
                    continue
            parent, expected = str(parent or ""), str(expected or "")
            hits.append(Hit(mid, room, author, when, revision, parent, expected))
    hits.sort(key=lambda hit: (hit.time, int(hit.id)), reverse=True)
    return _nearby(hits, search.around) if search.around else hits


def _snippet(text: str, phrase: str) -> str:
    """Map a casefolded match back to the original text before clipping it."""
    if len(text) <= MAX_EXCERPT:
        return text
    folded = text.casefold()
    position = folded.index(phrase)
    if len(folded) != len(text):
        used = 0
        for position_in_text, character in enumerate(text):
            used += len(character.casefold())
            if used > position:
                position = position_in_text
                break
    padding = max(0, MAX_EXCERPT - len(phrase)) // 2
    start = max(0, min(len(text) - MAX_EXCERPT, position - padding))
    end = start + MAX_EXCERPT
    return (
        ("..." if start else "") + text[start:end] + ("..." if end < len(text) else "")
    )


def _render(
    db: sqlite3.Connection, search: Search, page: list[Hit], rooms: dict[str, str], own_id: int
) -> str:
    """Read only the selected revisions so a concurrent edit cannot change the evidence."""
    links = {hit.id: hit for hit in page}
    lines = []
    for hit in page:
        row = db.execute(
            "SELECT author, content, kind FROM vectors WHERE id=? AND guild_id=? "
            "AND channel_id=? AND author_id=? AND updated_at=?",
            (hit.id, search.guild, hit.room, hit.author, hit.revision),
        ).fetchone()
        if row is None:
            raise ValueError(
                f"message {hit.id} changed during transcript search. Retry the search"
            )
        link = ""
        if hit.parent in links and hit.answers(links[hit.parent]):
            link = f" reply_to={hit.parent}"
        text = _stored_chat_text({"timestamp": hit.time, "content": row[1]})
        body = text if hit.id == search.around else _snippet(text, search.phrase)
        speaker = _speaker_label(row[0], hit.author, row[2] == "bot_output", own_id)
        lines.append(
            f"[{hit.time.isoformat(timespec='seconds')} {rooms[hit.room]} ({hit.room}) "
            f"message_id={hit.id}{link}] {speaker}: {body}"
        )
    return "\n".join(lines)


class SearchTranscriptTool(Tool):
    """Search the current server's readable transcript or the current DM."""

    def get_description(self) -> str:
        """Separate retained evidence from recent live posts and global summaries."""
        return (
            "Find earlier Discord messages and quotes. Use author for the speaker, query for literal text. "
            "Omit channel_id for readable server rooms and active threads, or this DM. "
            "Use around_id with optional channel_id and limit for the full saved post, its replies and nearby messages. "
            "Retention is incomplete. A miss cannot establish absence."
        )

    async def execute(
        self,
        message: discord.Message,
        query: str | None = None,
        author: str | int | None = None,
        channel_id: str | None = None,
        after: str | None = None,
        before: str | None = None,
        around_id: str | None = None,
        limit: int = 5,
        offset: int = 0,
        **kwargs: object,
    ) -> str:
        """Validate all filters before resolving a room or opening the archive."""
        if kwargs:
            return f"Error: unknown transcript filters {', '.join(sorted(kwargs))}. Use author for an ID or name."
        if type(limit) is not int or limit <= 0:
            return "Error: limit must be a positive integer"
        if type(offset) is not int or offset < 0:
            return "Error: offset must be a nonnegative integer"
        if query is not None and (not isinstance(query, str) or not query.strip()):
            return "Error: query must contain text"
        try:
            target = _discord_id("channel_id", channel_id)
            around = str(_discord_id("around_id", around_id) or "")
            speaker = _speaker(author)
            start, end = _day("after", after), _day("before", before)
            if start and end and start >= end:
                raise ValueError("after must precede before")
            if around and (query or speaker or start or end or offset):
                raise ValueError("use around_id with only channel_id and limit")
            search = Search(
                str(message.guild.id) if message.guild else "",
                str(message.id or ""),
                (query or "").strip().casefold(),
                speaker,
                start,
                end,
                around,
                min(limit, MAX_RESULTS),
                offset,
            )
            return await self._read(message, target, search)
        except (ValueError, sqlite3.Error, RuntimeError, OSError) as exc:
            detail = describe_failure(exc)
            if not isinstance(exc, ValueError):
                capture_incident("tool.SearchTranscriptTool", detail, exception=exc)
            return f"Error searching transcript: {detail}"

    def _check_enabled(self) -> None:
        """Respect operator changes while a background lookup runs."""
        control = self.bot._control
        if "search_transcript" in (control.get("disabled_tools") or ()):
            raise ValueError("search_transcript is disabled")
        if _safe_int(control.get("memory_history_messages"), 40) <= 0:
            raise ValueError("The history limit is zero. Transcript lookup is off.")

    async def _read(
        self, message: discord.Message, target: int | None, search: Search
    ) -> str:
        """Keep Discord objects on this loop and recheck cached targets after the scan."""
        self._check_enabled()
        guild = message.guild
        room = None
        if target == message.channel.id:
            room = message.channel
        elif target:
            if not guild:
                raise ValueError("cannot resolve another channel_id in a DM")
            room = await _history_target(guild, target)
        cached = target and guild and guild.get_channel_or_thread(target) is not None
        rooms = _rooms(self.bot, message, room)
        hits = await asyncio.to_thread(
            _find, self.bot.memory.db_path, search, tuple(rooms)
        )
        if cached:
            room = guild.get_channel_or_thread(target)
            if room is None:
                raise ValueError("Unknown Channel")
        elif target and guild:
            # A fetched thread can disappear without a gateway event while the worker runs.
            room = await _history_target(guild, target)
        self._check_enabled()
        rooms = _rooms(self.bot, message, room)
        page = self._select(search, hits, rooms)
        if guild and (cached or not target):
            # A private thread inherits its parent's permission bits even after membership ends.
            checked = False
            for cid in dict.fromkeys(hit.room for hit in page[: search.limit]):
                thread = guild.get_channel_or_thread(int(cid))
                if isinstance(thread, discord.Thread) and thread.is_private():
                    current = await _history_target(guild, int(cid), refresh=True)
                    _rooms(self.bot, message, current)
                    checked = True
            if checked:
                self._check_enabled()
                if target:
                    room = guild.get_channel_or_thread(target)
                    if room is None:
                        raise ValueError("Unknown Channel")
                rooms = _rooms(self.bot, message, room)
                if self._select(search, hits, rooms) != page:
                    raise ValueError("Transcript visibility changed during the search")
        return self._page(search, page, rooms)

    def _select(
        self, search: Search, hits: list[Hit], rooms: dict[str, str]
    ) -> list[Hit]:
        """Page only visible evidence. A hidden focus cannot expose its neighbors."""
        visible = (
            hit
            for hit in hits
            if hit.room in rooms
            and self.bot._summary_input_allowed(
                search.guild, hit.room, hit.author, hit.id
            )
        )
        limit, offset = search.limit, min(search.offset, len(hits))
        page = list(islice(visible, offset, offset + limit + 1))
        if search.around and page and page[0].id != search.around:
            return []
        return page

    def _page(self, search: Search, page: list[Hit], rooms: dict[str, str]) -> str:
        """Report pagination and return the evidence in the requested order."""
        limit, offset = search.limit, search.offset
        heading = "Retained messages only. History may be incomplete."
        if not page:
            return heading + " No matches on this page."
        more = len(page) > limit
        page = page[:limit]
        if search.around:
            page.sort(key=lambda hit: (hit.time, int(hit.id)))
            heading += f" Around {search.around}, oldest first."
        else:
            heading += " Newest first."
            if more:
                heading += (
                    f" Continue with the same filters and offset={offset + limit}."
                )
        return heading + "\n" + _render(self.bot.memory._db, search, page, rooms, self.bot.user.id)
