"""Find earlier global notes by evidence from the current wording."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime

from context_budget import COMMON_TERMS, MIN_AUTHOR_CHARS, named_speakers

MAX_SUBJECT_NOTES = 2


@dataclass(frozen=True, slots=True)
class NoteQuery:
    """Keep live references separate from the previous exchange used for embeddings."""

    text: str
    mentions: set[str]
    excluded: set[str]

    def aliases(self, people: list[dict]) -> dict[str, set[str]]:
        """A bare display name can stand for one account only. Prefer explicit IDs."""
        speakers = self.mentions or named_speakers(people, self.text, self.excluded)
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


def note_words(text: str) -> list[str]:
    """Use the same boundaries as transcript names, including Unicode names with decorations."""
    return "".join(c if c.isalnum() else " " for c in text.casefold()).split()


def rank_subject_notes(
    rows: list[sqlite3.Row], people: list[dict], query: NoteQuery, guild: str
) -> list[str]:
    """Rank named global notes independently of the semantic cutoff and its earlier query."""
    aliases = query.aliases(people)
    if not aliases:
        return []
    terms = set(note_words(query.text))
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
        meta = json.loads(row["metadata"] or "{}")
        cited = meta.get("source_guild_id") == guild and bool(
            found.intersection(meta.get("source_author_ids", ()))
        )
        explicit = bool(found.intersection(words))
        first = any(
            text.startswith(f" {name} ") for uid in found for name in aliases[uid]
        )
        overlap = topics.intersection(words)
        # A short name in ordinary prose such as Sky has little evidence on its own.
        if not (cited or explicit or overlap or query.mentions or first):
            continue
        frequency.update(overlap)
        value = meta.get("source_timestamp") or row["timestamp"]
        day = ""
        date_hits = 0
        if value:
            local = datetime.fromisoformat(value).astimezone().date()
            day = local.isoformat()
            date_hits = len(
                terms.intersection(local.strftime("%Y %b %B").casefold().split())
            )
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
        ranked.append((date_hits, score, day, mid))
    ranked.sort(reverse=True)
    # A busy day can produce many near-duplicates. Keep a second date when available.
    if len(ranked) > 1:
        other = next(
            (
                i
                for i, item in enumerate(ranked)
                if item[0] == ranked[1][0] and item[2] != ranked[0][2]
            ),
            1,
        )
        ranked.insert(1, ranked.pop(other))
    return [mid for _, _, _, mid in ranked]


def note_line(note: dict) -> str:
    """Show when the evidence was written. Older records often have only the save time."""
    source = note.get("source_timestamp")
    value = source or note.get("timestamp")
    text = str(note["content"]).strip()
    if not value:
        return text
    date = datetime.fromisoformat(value).astimezone().date().isoformat()
    label = "source" if source else "saved"
    return f"[{label} {date}] {text}"


def rank_room_posts(
    rows: list[sqlite3.Row],
    channel: str,
    excluded: set[str],
    live: str,
) -> dict[str, str]:
    """Find older posts in this room by distinctive words in the current question."""
    terms = {word for word in note_words(live) if len(word) >= 4} - COMMON_TERMS
    if len(terms) < 2:
        return {}
    frequency: Counter[str] = Counter()
    candidates = []
    total = 0
    for row in rows:
        if row["channel_id"] != channel or row["id"] in excluded or row["downvotes"]:
            continue
        total += 1
        content = row["content"].casefold()
        if not any(term in content for term in terms):
            continue
        hits = terms.intersection(note_words(content))
        frequency.update(hits)
        if len(hits) >= 2:
            candidates.append((row["id"], row["timestamp"], hits))
    ranked = []
    for mid, when, hits in candidates:
        # Repeated labels and boilerplate provide little evidence of the topic.
        distinct = sorted(
            (frequency[word], word)
            for word in hits
            if frequency[word] <= max(1, total // 4)
        )
        if len(distinct) >= 2:
            score = sum(math.log((total + 1) / count) for count, _ in distinct)
            ranked.append((score, when, mid, distinct[0][1]))
    ranked.sort(reverse=True)
    return {mid: anchor for _, _, mid, anchor in ranked}


def topic_excerpt(text: str, anchor: str, limit: int) -> str:
    """Center a bounded preview on the rare term that brought this post back."""
    if len(text) <= limit:
        return text
    folded = text.casefold()
    offset = folded.find(anchor)
    if offset > 0 and len(folded) != len(text):
        used = 0
        for index, character in enumerate(text):
            used += len(character.casefold())
            if used > offset:
                offset = index
                break
    width = limit - 2 * len("[...]")
    start = max(0, min(len(text) - width, offset - (width - len(anchor)) // 2))
    stop = start + width
    return (
        ("[...]" if start else "")
        + text[start:stop]
        + ("[...]" if stop < len(text) else "")
    )
