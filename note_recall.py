"""Find earlier global notes by evidence from the current wording."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from context_budget import COMMON_TERMS, MIN_AUTHOR_CHARS, named_speakers
from context_tokens import token_count, token_prefix, token_suffix

MAX_SUBJECT_NOTES = 2
MIN_LESSON_TERMS = 2
MIN_TOPIC_CHARS = 3
# These common words make poor evidence for a one-word topic. They only affect retrieval ranking.
SPEAKER_STOP_WORDS = COMMON_TERMS | frozenset(
    "the and for but from you your they was has she her him his our with did does can could "
    "how why who are had any then please tell said say says ask asked some would".split()
)


SHARED_SCOPE_LABELS = {
    "user": "current speaker", "dm": "this DM", "channel": "this channel",
    "guild": "this server", "global": "general",
}


@dataclass(frozen=True, slots=True)
class SharedScope:
    """Use the same conversation and permission actor for chat, lookup and corrections."""

    user: str
    guild: str
    channel: str
    is_dm: bool
    is_admin: bool

    def keys(self) -> tuple[str, ...]:
        """Do not derive the conversation or its speaker from model arguments."""
        scopes = ["global"]
        if self.guild:
            scopes.append(f"guild:{self.guild}")
        if self.channel:
            scopes.append(f"channel:{self.channel}")
        if self.user:
            scopes.append(f"user:{self.user}")
            if self.is_dm:
                scopes.append(f"dm:{self.user}")
        return tuple(scopes)


@dataclass(frozen=True, slots=True)
class NoteQuery:
    """Keep live references separate from the previous exchange used for embeddings."""

    text: str
    mentions: set[str]
    excluded: set[str]
    room: str = ""

    def aliases(self, people: list[dict]) -> dict[str, set[str]]:
        """A bare display name can stand for one account only. Prefer explicit IDs."""
        speakers = self.mentions | named_speakers(
            people, self.text, self.excluded | self.mentions
        )
        if not speakers:
            return {}
        names: dict[str, set[str]] = defaultdict(set)
        for person in people:
            name = " ".join(note_words(person["author"] or ""))
            if len(name) >= MIN_AUTHOR_CHARS:
                names[name].add(person["author_id"])
        aliases = {uid: {uid} for uid in speakers - self.excluded}
        for name, ids in names.items():
            if len(ids) == 1 and (uid := next(iter(ids))) in aliases:
                aliases[uid].add(name)
        return aliases

    def subjects(self, aliases: dict[str, set[str]], terms: set[str]) -> set[str]:
        """Distinguish a named account from a short common word inside a sentence."""
        wording = "".join(c if c.isalnum() else " " for c in self.text).split()
        proper_names = {word.casefold() for word in wording[1:] if word[0].isupper()}
        return {
            uid
            for uid, group in aliases.items()
            if uid in self.mentions or uid in terms
            or any(
                name != uid and (len(name) >= 5 or name in proper_names or terms == {name})
                for name in group
            )
        }


def note_words(text: str) -> list[str]:
    """Use the same boundaries as transcript names, including Unicode names with decorations."""
    return "".join(c if c.isalnum() else " " for c in text.casefold()).split()


def note_time(value: str) -> datetime:
    """Old storage recorded UTC without an offset. Compare dates in the process time zone."""
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone()


def rank_subject_notes(
    rows: list[sqlite3.Row],
    people: list[dict],
    query: NoteQuery,
    guild: str,
    report_error: Callable[[str], None],
) -> list[str]:
    """Rank named global notes independently of the semantic cutoff and its earlier query."""
    aliases = query.aliases(people)
    if not aliases:
        return []
    terms = set(note_words(query.text))
    subjects = query.subjects(aliases, terms)
    topics = {word for word in terms if len(word) >= 4} - COMMON_TERMS
    anchors = {name.split()[0] for group in aliases.values() for name in group}
    topics.difference_update(
        word for group in aliases.values() for name in group for word in name.split()
    )
    matches = []
    frequency: Counter[str] = Counter()
    for row in rows:
        if (
            row["scope"] != "global"
            or row["guild_id"]
            or row["channel_id"]
            or row["downvotes"]
        ):
            continue
        content = row["content"].casefold()
        if not any(anchor in content for anchor in anchors):
            continue
        words = note_words(content)
        text = " " + " ".join(words) + " "
        found = {
            uid
            for uid, group in aliases.items()
            if any(f" {name} " in text for name in group)
        }
        if not found:
            continue
        try:
            meta = json.loads(row["metadata"] or "{}")
            if not isinstance(meta, dict):
                raise ValueError("the metadata must be an object")
            if meta.get("source") == "tool_lesson":
                continue
            cited = meta.get("source_guild_id") == guild and bool(
                found.intersection(meta.get("source_author_ids", ()))
            )
            value = meta.get("source_timestamp") or row["timestamp"]
            local = note_time(value).date() if value else None
        except (ValueError, TypeError, OverflowError) as exc:
            report_error(
                f"Cannot rank saved note {row['id']} ({type(exc).__name__}: {exc})"
            )
            continue
        explicit = bool(found.intersection(words))
        first = any(
            text.startswith(f" {name} ") for uid in found for name in aliases[uid]
        )
        overlap = topics.intersection(words)
        if not (cited or explicit or overlap or found & query.mentions or first):
            continue
        day = ""
        date_hits = 0
        if local:
            day = local.isoformat()
            date_hits = len(
                terms.intersection(local.strftime("%Y %b %B").casefold().split())
            )
        if not (found & subjects or overlap or date_hits):
            continue
        frequency.update(overlap)
        matches.append(
            (row["id"], day, date_hits, explicit, cited, first, len(words), overlap)
        )

    ranked = []
    for mid, day, date_hits, explicit, cited, first, length, overlap in matches:
        relevance = sum(
            1.0 + math.log((len(matches) + 1) / (frequency[word] + 1))
            for word in sorted(overlap)
        )
        score = relevance / math.sqrt(length) + 0.4 * (cited + first) + 0.5 * explicit
        ranked.append((score + 0.8 * date_hits, date_hits, day, mid))
    ranked.sort(reverse=True)
    # A busy day can produce many near-duplicates. Keep a second date when available.
    if len(ranked) > 1:
        other = next(
            (
                i
                for i, item in enumerate(ranked)
                if item[1] == ranked[1][1] and item[2] != ranked[0][2]
            ),
            1,
        )
        ranked.insert(1, ranked.pop(other))
    return [mid for _, _, _, mid in ranked]


def note_order(note: dict) -> tuple[int, float]:
    """Sort both collections by evidence date. A retry can save an older fact later."""
    stamp = note.get("source_timestamp") or note["timestamp"]
    return (
        note["downvotes"],
        -note_time(stamp).timestamp() if stamp else float("inf"),
    )


def note_line(note: dict, self_id: str = "") -> str:
    """Show when the evidence was written. Older records often have only the save time."""
    source = note.get("source_timestamp")
    value = source or note.get("timestamp")
    text = str(note["content"]).strip()
    if self_id and set(note.get("source_author_ids") or ()) == {self_id}:
        text = f"[your earlier reply only, unconfirmed] {text}"
    elif note.get("source") == "manage_note":
        text = f"[admin note] {text}"
    elif note.get("source") == "tool_lesson":
        text = f"[your lesson] {text}"
    if not value:
        return text
    date = note_time(value).date().isoformat()
    label = "source" if source else "saved"
    return f"[{label} {date}] {text}"


def matching_lesson(results: list[dict], query: NoteQuery) -> dict | None:
    """Find one relevant method before a crowded semantic ranking cuts it off."""
    terms = {word for word in note_words(query.text) if len(word) >= MIN_TOPIC_CHARS} - SPEAKER_STOP_WORDS
    if len(terms) < MIN_LESSON_TERMS:
        return None
    for row in results:
        if row["source"] != "tool_lesson" or row["downvotes"]:
            continue
        if row["scope"] != "global" or row["channel_id"] or row["guild_id"]:
            continue
        if len(terms.intersection(note_words(row["content"]))) >= MIN_LESSON_TERMS:
            return row
    return None


def rank_room_posts(
    rows: list[sqlite3.Row],
    channel: str,
    excluded: set[str],
    query: NoteQuery,
    people: list[dict],
    allowed: Callable[[str, str, str, str], bool] | None,
) -> dict[str, str]:
    """Prefer a speaker's own post about a topic over later messages repeating it."""
    words = set(note_words(query.text))
    aliases = query.aliases(people)
    speakers = query.subjects(aliases, words)
    room = query.room if query.room and speakers else channel
    words.discard(query.room)
    if speakers:
        words.difference_update(
            word for group in aliases.values() for name in group for word in name.split()
        )
    topics = {word for word in words if len(word) >= 4} - COMMON_TERMS
    named_topics = {word for word in words if len(word) >= MIN_TOPIC_CHARS} - SPEAKER_STOP_WORDS if speakers else set()
    terms = topics | named_topics
    if not named_topics and len(topics) < 2:
        return {}
    frequency: Counter[str] = Counter()
    attributed: Counter[str] = Counter()
    candidates = []
    total = 0
    for row in rows:
        if row["channel_id"] != room or row["id"] in excluded or row["downvotes"]:
            continue
        total += 1
        content = row["content"].casefold()
        if not any(term in content for term in terms):
            continue
        hits = terms.intersection(note_words(content))
        frequency.update(hits)
        speaker = row["author_id"] in speakers
        hits.intersection_update(named_topics if speaker else topics)
        if not hits or not (speaker or (room == channel and len(hits) >= 2)):
            continue
        if speaker and allowed and not allowed(row["guild_id"], room, row["author_id"], row["id"]):
            continue
        if speaker:
            attributed.update(hits)
        candidates.append((row["id"], row["timestamp"], hits, speaker))
    ranked = []
    for mid, when, hits, speaker in candidates:
        # Other speakers can repeat one original in a quiet room.
        distinct = sorted(
            (frequency[word], word)
            for word in hits
            if (attributed if speaker else frequency)[word] <= max(1, total // 4)
        )
        if len(distinct) >= (1 if speaker else 2):
            score = sum(math.log((total + 1) / count) for count, _ in distinct)
            ranked.append((speaker, score, when, mid, distinct[0][1]))
    ranked.sort(reverse=True)
    return {mid: anchor for _, _, _, mid, anchor in ranked}


def topic_excerpt(text: str, anchor: str, limit: int) -> str:
    """Center a bounded preview on the rare term that brought this post back."""
    if token_count(text) <= limit:
        return text
    marker = "[...]"
    folded = text.casefold()
    anchor = anchor.casefold()
    offset = folded.find(anchor)
    if not anchor or offset < 0:
        return token_prefix(text, limit, marker)
    match_end = offset + len(anchor)
    if len(folded) != len(text):
        used = 0
        for index, character in enumerate(text):
            next_used = used + len(character.casefold())
            if used <= offset < next_used:
                offset = index
            if next_used >= match_end:
                match_end = index + 1
                break
            used = next_used
    # The match may span several lines. Find the first newline after its last character.
    start = text.rfind("\n", 0, offset) + 1
    end = text.find("\n", match_end)
    if end < 0:
        end = len(text)
    if token_count(text[start:end]) + 2 * token_count(marker) > limit:
        start = offset
        end = match_end
    left, right = text[:start], text[start:]
    room = limit
    while room > 0:
        padding = max(0, room - token_count(text[start:end])) // 2
        width = max(padding, room - token_count(right), min(room, token_count(marker)))
        prefix = token_suffix(left, width, marker)
        result = prefix + token_prefix(right, room - token_count(prefix), marker)
        excess = token_count(result) - limit
        if excess <= 0:
            return result
        room -= excess
    return ""
