"""Read the chosen Discord channel or search recent text across this server."""

import asyncio
from dataclasses import dataclass, field
from itertools import batched
from typing import Any

import aiohttp
import discord

from error_reporting import capture_incident, describe_failure
from response_observability import FOOTER_MARKER, discord_message_excerpt
from tools import Tool
from utils import _safe_int

PAGE_SIZE = 100
OTHER_PAGE_SIZE = 50
PARALLEL_READS = 3
MAX_RESULTS = 25
EXCERPT_TOKENS = 160
READ_ERRORS = (discord.DiscordException, aiohttp.ClientError, OSError)


@dataclass(slots=True)
class Page:
    """Track messages inspected separately from the matches we can return."""

    channel: Any
    size: int
    scanned: int = 0
    last_id: int = 0
    full: bool = False
    matches: list[discord.Message] = field(default_factory=list)

    async def read(
        self, request: str, phrase: str, author: int | None, before: int | None
    ) -> None:
        """Read one live page. A failed room must not look like a literal miss."""
        options = {"before": discord.Object(id=before)} if before else {}
        fetched = 0
        try:
            async for post in self.channel.history(limit=self.size, **options):
                fetched += 1
                self.last_id = int(post.id)
                if str(post.id) == request:
                    continue
                self.scanned += 1
                if author is not None and post.author.id != author:
                    continue
                if phrase in str(post.content or "").replace(FOOTER_MARKER, "").lower():
                    self.matches.append(post)
        except READ_ERRORS as exc:
            name = getattr(self.channel, "name", "chat")
            raise RuntimeError(f"Cannot read #{name} ({self.channel.id})") from exc
        self.full = fetched == self.size


def _discord_id(key: str, value: str | None) -> int | None:
    """Reject invalid filters before any history call can run without them."""
    if value is None:
        return None
    digits = str(value)
    if not digits.isascii() or not digits.isdigit() or not 0 < int(digits) < 2**64:
        raise ValueError(f"{key} must be a positive Discord ID")
    return int(digits)


def _history_error(bot: Any, channel: Any, guild: discord.Guild) -> str:
    """Use the same checks for discovery and history. Blocked rooms stay unknown."""
    if bot._in_blacklisted_place(channel):
        return "Unknown Channel"
    permissions = channel.permissions_for(guild.me)
    if not permissions.read_messages:
        return "missing View Channel permission"
    if not permissions.read_message_history:
        return "missing Read Message History permission"
    return ""


async def _history_target(guild: discord.Guild, target: int, *, refresh: bool = False) -> Any:
    """Resolve archived threads and verify current access when a cached thread needs a fresh check."""
    channel = None if refresh else guild.get_channel_or_thread(target)
    if channel is not None:
        return channel
    try:
        return await guild.fetch_channel(target)
    except READ_ERRORS as exc:
        raise RuntimeError(
            f"Cannot resolve channel_id {target} on this server"
        ) from exc


DIRECTORY_PAGE = 50


class ListChannelsTool(Tool):
    """Look up room IDs on demand without putting a directory in every chat prompt."""

    def get_description(self) -> str:
        """Distinguish a name lookup from a search of posts."""
        return "List readable text channels and active threads on this server with their channel IDs. Filter by part of a name."

    async def execute(
        self,
        message: discord.Message,
        query: str = "",
        offset: int = 0,
        **kwargs: object,
    ) -> str:
        """Read only the current server's directory. Keep paging stable within a snapshot."""
        guild = message.guild
        if not guild:
            return "This conversation has no server channel directory."
        if type(offset) is not int or offset < 0:
            return "Error: offset must be a non-negative integer"
        if not isinstance(query, str):
            return "Error: query must be part of a channel name"
        name = query.casefold().lstrip("#")
        rooms = [
            (room, kind)
            for group, kind in (
                (guild.text_channels, "channel"),
                (guild.threads, "thread"),
            )
            for room in group
            if name in room.name.casefold()
            and not _history_error(self.bot, room, guild)
        ]
        rooms.sort(key=lambda pair: pair[0].id, reverse=True)
        end = offset + DIRECTORY_PAGE
        lines = [f"Readable rooms matching the name: {len(rooms)}."]
        lines.extend(
            f"#{room.name} ({room.id}) [{kind}]" for room, kind in rooms[offset:end]
        )
        if end < len(rooms):
            lines.append(f"Continue with the same query and offset={end}.")
        return "\n".join(lines)


def transcript_disabled_reason(control: dict) -> str:
    """Keep the live tool suggestions, catalog and retained search in agreement."""
    if "search_transcript" in (control.get("disabled_tools") or ()):
        return "search_transcript is disabled"
    if _safe_int(control.get("memory_history_messages"), 40) <= 0:
        return "The history limit is zero. Transcript lookup is off."
    return ""


class SearchMessagesTool(Tool):
    """Read live Discord history with the scope visible in every response."""

    def get_description(self) -> str:
        """Explain how to read a room even without knowing words from its messages."""
        return (
            "Read the latest live Discord posts. Use channel_id alone for another room, or omit for here. "
            f"Filters check one page of up to {PAGE_SIZE} posts. A query alone checks this page and up to "
            f"{OTHER_PAGE_SIZE} posts in each other readable text channel. It matches text and footers. "
            "A miss cannot establish absence."
        )

    def _history_hint(self) -> str:
        """A filtered miss can have a cheaper alternative to paging live Discord."""
        if "search_transcript" not in getattr(self.bot, "tools", {}) or transcript_disabled_reason(self.bot._control):
            return ""
        return " For earlier posts try search_transcript by author or phrase in one scan."

    async def _server(self, message: discord.Message, phrase: str, limit: int) -> str:
        """Bound concurrent reads, without letting local matches exclude later rooms."""
        guild = message.guild
        pages = [Page(message.channel, PAGE_SIZE)]
        pages.extend(
            Page(channel, OTHER_PAGE_SIZE)
            for channel in guild.text_channels
            if channel.id != message.channel.id
            and not _history_error(self.bot, channel, guild)
        )
        results = []
        matched = 0
        for batch in batched(pages, PARALLEL_READS, strict=False):
            async with asyncio.TaskGroup() as group:
                for page in batch:
                    group.create_task(page.read(str(message.id), phrase, None, None))
            for page in batch:
                matched += len(page.matches)
                results.extend((page.channel, post) for post in page.matches[:limit])
                page.matches.clear()
            results.sort(key=lambda hit: int(hit[1].id), reverse=True)
            del results[limit:]
        others = sum(p.scanned for p in pages[1:])
        coverage = (
            f"Read {pages[0].scanned} here and {others} posts in {len(pages) - 1} other readable text channels "
            f"(up to {OTHER_PAGE_SIZE} each). "
        )
        if not results:
            return coverage + "No matches on these pages." + self._history_hint()
        return (
            coverage
            + f"{matched} matches on these pages, newest {len(results)} shown.\n"
            + "\n".join(_excerpt(room, post, phrase, self.bot.user.id) for room, post in results)
        )

    async def execute(
        self,
        message: discord.Message,
        query: str | None = None,
        limit: str | int = 5,
        author_id: str | None = None,
        before_id: str | None = None,
        channel_id: str | None = None,
        **kwargs: object,
    ) -> str:
        """A specified room always stays local to the current server. Never substitute a different room."""
        if kwargs:
            return f"Error: unknown live history filters {', '.join(sorted(kwargs))}. Use author_id for a speaker ID."
        try:
            target = _discord_id("channel_id", channel_id)
            author = _discord_id("author_id", author_id)
            before = _discord_id("before_id", before_id)
            cap = max(1, min(int(limit), MAX_RESULTS))
            phrase = str(query or "").strip().lower()
            channel = message.channel
            guild = message.guild
            if target and target != channel.id:
                if not guild:
                    return f"Error: cannot resolve channel_id {target}. This conversation has no server."
                channel = await _history_target(guild, target)
                if reason := _history_error(self.bot, channel, guild):
                    return f"Error: cannot read channel_id {target}. {reason}"
            if not hasattr(channel, "history"):
                return (
                    f"Error: channel_id {channel.id} does not support message history"
                )
            if guild and phrase and not (target or author or before):
                return await self._server(message, phrase, cap)
            size = PAGE_SIZE if phrase or author else cap + 1
            page = Page(channel, size)
            await page.read(str(message.id), phrase, author, before)
            result = _room_result(page, cap, phrase, target is None, self.bot.user.id)
            if not page.matches and (phrase or author or before):
                result += self._history_hint()
            return result
        except (
            ValueError,
            TypeError,
            OverflowError,
            RuntimeError,
            ExceptionGroup,
        ) as exc:
            causes = exc.exceptions if isinstance(exc, ExceptionGroup) else [exc]
            detail = ". ".join(describe_failure(cause) for cause in causes)
            if isinstance(exc, (RuntimeError, ExceptionGroup)):
                capture_incident("tool.SearchMessagesTool", detail, exception=exc)
            return f"Error searching messages: {detail}"


def _room_result(page: Page, limit: int, phrase: str, here: bool, own_id: int) -> str:
    """The cursor follows the last returned hit when a page has additional results."""
    name = getattr(page.channel, "name", "chat")
    place = "here" if here else f"in #{name} ({page.channel.id})"
    shown = page.matches[:limit]
    heading = f"Read {page.scanned} {place}"
    if shown:
        heading += f", showing {len(shown)} newest matches"
        if page.size == limit + 1 and len(page.matches) > limit:
            heading += " (1 extra for paging)"
    if len(page.matches) > limit or page.full:
        cursor = shown[-1].id if len(page.matches) > limit else page.last_id
        heading += f" (older: before_id={cursor})"
    if not shown:
        return heading + ". No matches on this page."
    return (
        heading
        + ":\n"
        + "\n".join(_excerpt(page.channel, post, phrase, own_id) for post in shown)
    )


def _speaker_label(name: str, author_id: str, is_bot: bool, own_id: int) -> str:
    """Distinguish our own past replies from another speaker in live and stored chat."""
    label = f"{name} ({author_id})"
    if author_id == str(own_id):
        return f"you/{label}"
    return f"{label} [bot]" if is_bot else label


def _excerpt(channel: Any, post: discord.Message, phrase: str, own_id: int) -> str:
    """Identify both the room and speaker so the next lookup can use their IDs."""
    name = getattr(channel, "name", "chat")
    body = discord_message_excerpt(post, limit=EXCERPT_TOKENS, query=phrase)
    author = post.author
    speaker = _speaker_label(author.display_name, str(author.id), author.bot, own_id)
    return f"[#{name} ({channel.id}) - {post.id}] {speaker}: {body}"
