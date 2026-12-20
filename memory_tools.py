"""Inspect compaction, find visible notes and commit deliberate revisions."""

import sqlite3
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from discord import DMChannel, Message

from context_budget import DEFAULT_PASSIVE_FACTS
from context_tokens import TOKENIZER_NAME, memory_tokens, prompt_tokens, token_prefix
from conversation_memory import (
    BATCH_POSTS,
    MAX_RECAP_POINTS,
    MAX_RECAP_TOKENS,
    SUMMARY_IDLE_SECONDS,
    SUMMARY_MAX_WAIT_MINUTES,
    SUMMARY_POLL_SECONDS,
)
from error_reporting import capture_incident, describe_failure
from jobs import JOB_TURN
from note_recall import SHARED_SCOPE_LABELS, SharedScope, note_line, note_order
from tool_policy import tool_authorized
from tool_schemas import TOOL_TAIL_MAX_TOKENS
from tools import Tool
from turn_budget import current_foreground_turn
from utils import _safe_int

if TYPE_CHECKING:
    from bot import DameCurieBot

NOTE_PREVIEW_TOKENS = 256
RECAP_LIMITS = f"Recap limits are {MAX_RECAP_POINTS} points and {MAX_RECAP_TOKENS} prompt tokens."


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
            "retry time and local recap source message IDs. Admins can also check vector cache usage in RAM. "
            "Does not change memory."
        )

    async def execute(self, message: Message, **kwargs: Any) -> str:
        """Use the same settings, channel and eligible points as the chat prompt."""
        details = watcher_status(self.bot, str(message.channel.id), details=True)
        if self.bot._is_admin(message.author.id):
            details += "\n" + self.bot.memory.recall_cache_status()
        control = self.bot._control
        turn = current_foreground_turn()
        if turn is not None and turn.context_usage is not None and not JOB_TURN.get():
            total, schemas, rounds = turn.context_usage
            details += (
                f"\nLast fitted request: {total} text tokens ({TOKENIZER_NAME} estimate, excluding media and provider framing). "
                f"Includes {schemas} for tool schemas and {rounds} for earlier tool rounds."
            )
        details += (
            f"\nToken limits: {prompt_tokens(control)} base, including up to {memory_tokens(control)} for recent posts. "
            f"Tool rounds can add {TOOL_TAIL_MAX_TOKENS}."
        )
        if not message.guild:
            return f"Direct messages are outside server compaction. {details}"
        if not control.get("long_term_memory_enabled", True):
            return f"Long-term recall is disabled here. {details}"
        if _safe_int(control.get("memory_history_messages"), 40) <= 0:
            return f"The history limit is zero. Room recaps are off. {details}"
        if (
            _safe_int(control.get("long_term_memory_max_items"), DEFAULT_PASSIVE_FACTS)
            <= 0
        ):
            return f"The long-term note limit is zero. Room recaps are off. {details}"
        guild, channel = str(message.guild.id), str(message.channel.id)
        status = self.bot.memory.compaction_status(guild, channel, details=True)
        points = self.bot.memory.get_channel_recap(guild, channel)
        lines = [
            details,
            status,
            f"Full checks start {SUMMARY_IDLE_SECONDS} seconds after startup and repeat daily after 04:00 local time. "
            f"Between passes, changed rooms are checked about every {SUMMARY_POLL_SECONDS} seconds. "
            f"A room qualifies after {SUMMARY_IDLE_SECONDS} seconds of silence, {BATCH_POSTS} eligible posts "
            f"or {SUMMARY_MAX_WAIT_MINUTES} minutes of waiting. Retry delays still apply.",
            f"{len(points)} eligible recap points here. {RECAP_LIMITS} "
            "Times below refer to source posts. "
            "The current prompt can show fewer points. Each line shows up to three source IDs.",
        ]
        for point in points:
            stamp = (
                datetime.fromisoformat(point.time)
                .astimezone()
                .isoformat(timespec="seconds")
            )
            ids = ", ".join(mid for mid, _ in point.sources[-3:])
            state = " [open]" if point.open else ""
            lines.append(
                f"{stamp} ({len(point.sources)} sources, latest IDs {ids}){state} {point.text}"
            )
        return "\n".join(lines)


def _note_scope(message: Message, admin: bool) -> SharedScope:
    """Use only the permission actor and the actual conversation when selecting watcher notes."""
    return SharedScope(
        str(message.author.id),
        str(message.guild.id) if message.guild else "",
        str(message.channel.id),
        isinstance(message.channel, DMChannel),
        admin,
    )


def note_limits(control: dict) -> tuple[int, int]:
    """A disabled collection cannot supply either lookup results or edit targets."""
    global_limit = _safe_int(control.get("long_term_memory_max_items"), DEFAULT_PASSIVE_FACTS)
    shared_limit = _safe_int(control.get("cross_context_max_items", 10) or 10, 10)
    return (
        max(0, min(global_limit, 100)) if control.get("long_term_memory_enabled", True) else 0,
        max(1, min(shared_limit, 50)) if control.get("cross_context_enabled", True) else 0,
    )


def lesson_disabled_reason(bot: DameCurieBot) -> str:
    """Keep the conversation tool under the same operator switches as global note writes."""
    if JOB_TURN.get() or current_foreground_turn() is None:
        return "save_lesson requires an active chat turn"
    control = bot._control
    if not control.get("tools_enabled", True):
        return "tools are disabled"
    if not control.get("native_tool_calls", True) and not getattr(bot.config, "CUSTOM_TOOL_CALLS", False):
        return "native and custom tool calls are both off"
    disabled = control.get("disabled_tools") or ()
    for name in ("manage_note", "save_lesson"):
        if name in disabled:
            return f"{name} is disabled"
    if not note_limits(control)[0]:
        return "long-term note recall is off"
    return ""


class SaveLessonTool(Tool):
    """Let the model keep its own methods without granting the speaker administrative edits."""

    def get_description(self) -> str:
        """Explain the only allowed write in a conversation with a non-admin."""
        return (
            "Save your own tested method globally in content. Supply lesson_id only to revise your own lesson. "
            "Leave out user requests, preferences and private details."
        )

    async def execute(
        self, message: Message, content: str = "", lesson_id: str = "", **kwargs: Any
    ) -> str:
        """Only the method and an optional lesson ID can reach the global learning operation."""
        if not tool_authorized(self.bot, message, "save_lesson"):
            return "Error: save_lesson requires a non-admin chat speaker"
        if reason := lesson_disabled_reason(self.bot):
            return f"Error: {reason}"
        if kwargs:
            return f"Error: unknown lesson arguments {', '.join(sorted(kwargs))}. No lesson changed."
        try:
            result, current = self.bot.memory.manage_global_note(
                "learn", note_id=lesson_id, content=content, actor=str(message.author.id),
                message_id=str(message.id or ""),
            )
        except (ValueError, sqlite3.Error) as exc:
            detail = describe_failure(exc)
            if isinstance(exc, sqlite3.Error):
                capture_incident("tool.SaveLessonTool", detail, exception=exc)
            return f"Error saving your lesson: {detail}"
        current_foreground_turn().review_recovery = False
        return f"{result}. Active lesson_id={current}: {' '.join(content.split())}"


class ManageNoteTool(Tool):
    """Apply a deliberate note change using the existing administrator role."""

    def get_description(self) -> str:
        """Distinguish these durable changes from a promise to remember."""
        return (
            "Save a global fact for an admin, learn from a verified fix, or replace or retire a visible note. "
            "Edits keep scope and archive the previous version."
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
            return "Error: only an administrator can change notes"
        if kwargs:
            return f"Error: unknown note arguments {', '.join(sorted(kwargs))}. No note changed."
        global_limit, shared_limit = note_limits(self.bot._control)
        shared = isinstance(note_id, str) and note_id.startswith("shared:")
        if shared and not shared_limit:
            return "Error: shared note recall is off"
        if not shared and not global_limit:
            return "Error: long-term note recall is off"
        kind = "shared" if shared else "global"
        try:
            if shared:
                result, current = self.bot.memory.manage_shared_note(
                    action, note_id=note_id.removeprefix("shared:"), content=content,
                    access=_note_scope(message, True), message_id=str(message.id or ""),
                )
                current = "shared:" + current
            else:
                result, current = self.bot.memory.manage_global_note(
                    action, note_id=note_id, content=content, actor=str(message.author.id),
                    message_id=str(message.id or ""),
                )
        except (ValueError, sqlite3.Error) as exc:
            detail = describe_failure(exc)
            if isinstance(exc, sqlite3.Error):
                capture_incident("tool.ManageNoteTool", detail, exception=exc)
            return f"Error changing a {kind} note: {detail}"
        if (action == "learn" or result == "Revised lesson") and not JOB_TURN.get():
            turn = current_foreground_turn()
            if turn is not None:
                turn.review_recovery = False
        if result == "Retired":
            return f"Retired {kind} note {current}. It stays in the revision history only."
        return f"{result}. Active {kind} note_id={current}: {' '.join(content.split())}"


class SearchNotesTool(Tool):
    """Find active notes that apply to this conversation."""

    def get_description(self) -> str:
        """Distinguish a saved summary from a chat quotation."""
        return (
            "Search global summaries and shared notes visible here by a literal name or phrase. "
            "Includes notes from the background fact watcher. No transcript or profile lookup. Read only."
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
        global_limit, shared_limit = note_limits(control)
        if not global_limit and not shared_limit:
            return "Global and shared note lookup is off."
        if kwargs:
            return f"Error: unknown note filters {', '.join(sorted(kwargs))}. Use query, before and offset."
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
        admin = tool_authorized(self.bot, message, "manage_note")
        hits = []
        if global_limit:
            hits = self.bot.memory.find_global_notes(query.strip(), before=before)
        if shared_limit:
            hits.extend(self.bot.memory.find_shared_notes(query.strip(), _note_scope(message, admin), before=before))
            hits.sort(key=note_order)
        lessons = tool_authorized(self.bot, message, "save_lesson") and not lesson_disabled_reason(self.bot)
        return self._page(hits, offset, global_limit, shared_limit, admin, lessons)

    def _page(
        self, hits: list[dict], offset: int, global_limit: int, shared_limit: int, admin: bool, lessons: bool,
    ) -> str:
        """Keep both stores in one date order and label their scopes without exposing raw source IDs."""
        cap = min(limit for limit in (DEFAULT_PASSIVE_FACTS, global_limit, shared_limit) if limit)
        shared_count = sum("scope" in hit for hit in hits)
        collections = f"Visible notes ({len(hits) - shared_count} global, {shared_count} shared)"
        if not shared_limit:
            collections = "Global summaries (shared notes off)"
        if not global_limit:
            collections = "Visible shared notes (global summaries off)"
        matches = "match" if len(hits) == 1 else "matches"
        lines = [
            f"{collections}. {len(hits)} literal {matches}. Source dates refer to posts. "
            "Save dates can be later. A miss does not rule out an event."
        ]
        editable = admin and "manage_note" not in (self.bot._control.get("disabled_tools") or ())
        for hit in hits[offset : offset + cap]:
            text = note_line(hit, self.bot.memory._summary_self_id)
            if "scope" in hit:
                scope = SHARED_SCOPE_LABELS[hit["scope"].partition(":")[0]]
                text = f"[shared, {scope}] {text}"
            else:
                text = "[global] " + text
            if hit["downvotes"]:
                text = "[downvoted] " + text
            text = token_prefix(text, NOTE_PREVIEW_TOKENS, " [shortened]")
            label = f"note_id={hit['id']} " if editable else ""
            if lessons and hit.get("source") == "tool_lesson" and "scope" not in hit:
                label = f"lesson_id={hit['id']} "
            lines.append("- " + label + text)
        if offset + cap < len(hits):
            lines.append(f"More matches with the same query and offset={offset + cap}.")
        return "\n".join(lines)
