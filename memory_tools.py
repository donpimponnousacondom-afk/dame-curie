"""Inspect compaction, search the global archive and commit deliberate revisions."""

import sqlite3
from datetime import date, datetime
from typing import Any

from discord import Message

from context_budget import DEFAULT_PASSIVE_FACTS
from conversation_memory import (
    BATCH_POSTS,
    SUMMARY_IDLE_SECONDS,
    SUMMARY_MAX_WAIT_MINUTES,
    SUMMARY_POLL_SECONDS,
)
from error_reporting import capture_incident, describe_failure
from jobs import JOB_TURN
from note_recall import note_line
from tool_policy import tool_authorized
from tools import Tool
from turn_budget import current_foreground_turn
from utils import _safe_int

NOTE_PREVIEW_CHARS = 480


def watcher_status(bot: Any, channel: str, *, details: bool = False) -> str:
    """Distinguish queued single-post checks from the server compaction ledger."""
    control = bot._control
    if not control.get("cross_context_enabled", True) or not control.get("cross_context_extract_enabled", True):
        return "Fact watcher is off."
    pending = len(bot._deferred_context.get(channel, ()))
    status = f"Fact watcher checks selected messages separately. {pending} pending here."
    if details:
        status += (
            " Includes any active check. The auxiliary profile uses main settings when unset."
            " It may skip a message or save a scoped note. This queue resets on restart."
            " A compaction receipt does not confirm a watcher save."
        )
    return status


class ContextStatusTool(Tool):
    """Read compaction evidence for the room that supplies this conversation."""

    def get_description(self) -> str:
        """Tell the model which evidence the status can confirm."""
        return (
            "Check request size, the fact watcher and compaction here. Returns the last batch, receipts, backlog, active work, pending failure, "
            "retry time and local recap source message IDs. Does not change memory."
        )

    async def execute(self, message: Message, **kwargs: Any) -> str:
        """Use the same settings, channel and eligible points as the chat prompt."""
        watcher = watcher_status(self.bot, str(message.channel.id), details=True)
        if not message.guild:
            return f"Direct messages are outside server compaction. {watcher}"
        control = self.bot._control
        if not control.get("long_term_memory_enabled", True):
            return f"Long-term recall is disabled here. {watcher}"
        if _safe_int(control.get("memory_history_messages"), 40) <= 0:
            return f"The history limit is zero. Room recaps are off. {watcher}"
        if (
            _safe_int(control.get("long_term_memory_max_items"), DEFAULT_PASSIVE_FACTS)
            <= 0
        ):
            return f"The long-term note limit is zero. Room recaps are off. {watcher}"
        guild, channel = str(message.guild.id), str(message.channel.id)
        status = self.bot.memory.compaction_status(guild, channel, details=True)
        points = self.bot.memory.get_channel_recap(guild, channel)
        lines = [
            watcher,
            status,
            f"Full checks start {SUMMARY_IDLE_SECONDS} seconds after startup and repeat daily after 04:00 local time. "
            f"Between passes, changed rooms are checked about every {SUMMARY_POLL_SECONDS} seconds. "
            f"A room qualifies after {SUMMARY_IDLE_SECONDS} seconds of silence, {BATCH_POSTS} eligible posts "
            f"or {SUMMARY_MAX_WAIT_MINUTES} minutes of waiting. Retry delays still apply.",
            f"{len(points)} eligible recap points here. Times below refer to source posts. "
            "The current prompt can show fewer points. Each line shows up to three source IDs.",
        ]
        turn = current_foreground_turn()
        if turn is not None and turn.context_usage is not None and not JOB_TURN.get():
            total, schemas, rounds = turn.context_usage
            lines.insert(
                0,
                (
                    f"Last fitted request: {total} characters excluding media. "
                    f"Includes {schemas} for tool schemas and {rounds} for earlier tool rounds."
                ),
            )
        for point in points:
            stamp = (
                datetime.fromisoformat(point.time)
                .astimezone()
                .isoformat(timespec="seconds")
            )
            ids = ", ".join(mid for mid, _ in point.sources[-3:])
            lines.append(
                f"{stamp} ({len(point.sources)} sources, latest IDs {ids}) {point.text}"
            )
        return "\n".join(lines)


class ManageNoteTool(Tool):
    """Apply a deliberate global note change using the existing administrator role."""

    def get_description(self) -> str:
        """Distinguish these durable changes from a promise to remember."""
        return (
            "Save, replace or retire one global note for an admin. Every chat can recall active global notes. "
            "Get an exact current note_id from search_notes before replacing or retiring. "
            "Keeps earlier versions. Does not edit messages, profiles or channel recaps."
        )

    async def execute(
        self,
        message: Message,
        action: str = "",
        note_id: str = "",
        content: str = "",
        **kwargs: Any,
    ) -> str:
        """Return the committed ID. Give the exact reason when the archive cannot change."""
        if not tool_authorized(self.bot, message, "manage_note"):
            return "Error: only an administrator can change global notes"
        if kwargs:
            return f"Error: unknown global note arguments {', '.join(sorted(kwargs))}. No note changed."
        control = self.bot._control
        if not control.get("long_term_memory_enabled", True) or (
            _safe_int(control.get("long_term_memory_max_items"), DEFAULT_PASSIVE_FACTS)
            <= 0
        ):
            return "Error: long-term note recall is off"
        try:
            result, current = self.bot.memory.manage_global_note(
                action,
                note_id=note_id,
                content=content,
                actor=str(message.author.id),
                message_id=str(message.id or ""),
            )
        except (ValueError, sqlite3.Error) as exc:
            detail = describe_failure(exc)
            if isinstance(exc, sqlite3.Error):
                capture_incident("tool.ManageNoteTool", detail, exception=exc)
            return f"Error changing a global note: {detail}"
        if result == "Retired":
            return (
                f"Retired global note {current}. It stays in the revision history only."
            )
        return f"{result}. Active global note_id={current}: {' '.join(content.split())}"


class SearchNotesTool(Tool):
    """Read global notes privately available to the model through long-term recall."""

    def get_description(self) -> str:
        """Distinguish a saved summary from a chat quotation."""
        return (
            "Search saved global notes by a literal name or phrase. Use for older memories missing from this prompt. "
            "These are dated summaries, not exact messages. No profile, DM or Discord history lookup. Read only."
        )

    async def execute(
        self,
        message: Message,
        query: str = "",
        before: str = "",
        offset: int = 0,
        **kwargs: Any,
    ) -> str:
        """Keep pages within the configured fact count. Exclude source channel IDs and internal metadata."""
        control = self.bot._control
        cap = min(
            DEFAULT_PASSIVE_FACTS,
            _safe_int(control.get("long_term_memory_max_items"), DEFAULT_PASSIVE_FACTS),
        )
        if not control.get("long_term_memory_enabled", True) or cap <= 0:
            return "Long-term note lookup is off."
        if kwargs:
            return f"Error: unknown global note filters {', '.join(sorted(kwargs))}. Use query, before and offset."
        if not isinstance(query, str) or not query.strip():
            return "Error: supply a nonempty name or phrase in query."
        if not isinstance(before, str) or type(offset) is not int or offset < 0:
            return "Error: before must be a date string and offset must be a nonnegative integer."
        if before:
            try:
                if date.fromisoformat(before).isoformat() != before:
                    raise ValueError("use the calendar date with hyphens")
            except ValueError:
                return (
                    "Error: before must be an existing local date in YYYY-MM-DD format."
                )
        hits = self.bot.memory.find_global_notes(query.strip(), before=before)
        matches = "match" if len(hits) == 1 else "matches"
        lines = [
            f"Global summaries. {len(hits)} literal {matches}. Source dates refer to posts. "
            "Save dates can be later. A miss does not rule out an event."
        ]
        editable = tool_authorized(
            self.bot, message, "manage_note"
        ) and "manage_note" not in (control.get("disabled_tools") or ())
        for hit in hits[offset : offset + cap]:
            text = note_line(hit, self.bot.memory._summary_self_id)
            if hit["downvotes"]:
                text = "[downvoted] " + text
            if len(text) > NOTE_PREVIEW_CHARS:
                text = text[:NOTE_PREVIEW_CHARS] + " [shortened]"
            label = f"note_id={hit['id']} " if editable else ""
            lines.append("- " + label + text)
        if offset + cap < len(hits):
            lines.append(f"More matches with the same query and offset={offset + cap}.")
        return "\n".join(lines)
