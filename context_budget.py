"""Allocate local text tokens across memory tiers and keep whole evidence together."""

from __future__ import annotations

import math
import string
from collections import Counter, OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Self

from context_tokens import TOKENIZER_NAME, token_count, token_prefix

# Rank a larger pool when the live embedding is still in flight.
WARM_CANDIDATES = 24
WARM_OVERLAP_WEIGHT = 0.25
DEFAULT_PASSIVE_FACTS = 5
SHARED_NOTE_CACHE_ROWS = 8192
SHARED_NOTE_CACHE_CHARS = 1024
QUERY_MAX_CONTEXT = 128
QUERY_LIVE_CUTOFF = 96
WORD_BREAKS = str.maketrans(dict.fromkeys(string.punctuation + "“”‘’…¿¡", " "))
# Keep the existing retrieval stop words that meet the four-character minimum.
COMMON_TERMS = frozenset({
    "that", "this", "with", "what", "when", "where", "were", "from",
    "have", "just", "like", "about",
})
MENTION_POSTS = 2
RECALLED_POSTS = 10
MIN_AUTHOR_CHARS = 3
RECALLED_TOKENS = 128
_TRANSCRIPT_END = "\n</previous_conversation>"

# Tier order is the order they are filled and, on a tie, the order in which
# leftover tokens are offered. Transcript first: losing the running
# conversation is the most visible failure, so it gets first refusal on
# slack. `web` is last because a stale cached page is the most disposable
# thing in the prompt.
TIER_ORDER = ("recent", "recap", "ltm", "entity", "facts", "web")

# Default share of the memory budget per tier, as weights (not percentages -
# they are normalized, so they do not have to sum to anything in particular).
# The transcript dominates deliberately: it is the only tier that carries
# conversational state, and the others are lookups that stay useful when
# thin.
DEFAULT_WEIGHTS: dict[str, int] = {
    "recent": 70,
    "recap": 10,
    "ltm": 12,
    "entity": 8,
    "facts": 7,
    "web": 3,
}

# Floor per tier, in tokens. A tier that gets less than this is better off
# with nothing - half a fact is noise, and a two-line transcript is worse
# than no transcript because it reads as if that is all that was said.
# Floors are only honored while the total budget can pay for them; see
# `allocate`.
DEFAULT_MINIMUMS: dict[str, int] = {
    "recent": 512,
    "recap": 256,
    "ltm": 128,
    "entity": 96,
    "facts": 96,
    "web": 0,
}


def recall_query(
    live: str, parent: str, chat: list[tuple[str, str]], author_id: str, bot_id: str,
) -> str:
    """Give brief follow-ups a topic from the reply or the most recent exchange."""
    room = min(QUERY_MAX_CONTEXT, 2 * (QUERY_LIVE_CUTOFF - token_count(live)))
    if room <= 0 or not live.strip():
        return live
    if parent:
        return live + "\n" + token_prefix(parent, room)
    # Do not borrow the topic of an unrelated speaker in a busy channel.
    reply = ""
    for speaker, text in reversed(chat):
        if not speaker:
            break
        if speaker == author_id:
            previous = token_prefix(text, room) if not reply else token_prefix(text, room // 2) + "\n" + token_prefix(reply, room // 2)
            return live + "\n" + previous
        if speaker != bot_id:
            break
        if not reply:
            reply = text
    return live


def rank_warm_matches(matches: list[dict], live: str) -> list[dict]:
    """Blend current text similarity with the earlier vector's score without waiting for a refresh."""
    terms = {word.strip(string.punctuation) for word in live.casefold().split()} - {""}

    def score(row: dict) -> float:
        """Use cosine similarity of word sets so a long message gets no length bonus."""
        words = {word.strip(string.punctuation) for word in row["content"].casefold().split()} - {""}
        overlap = len(terms & words) / math.sqrt(max(1, len(terms) * len(words)))
        return row.get("score", row["similarity"]) + WARM_OVERLAP_WEIGHT * overlap

    return sorted(matches, key=score, reverse=True)


@lru_cache(maxsize=SHARED_NOTE_CACHE_ROWS)
def _shared_terms(
    content: str, tags: tuple[str, ...],
) -> tuple[frozenset[str], frozenset[str], str]:
    """Reuse a note's words across questions. The exact text and tags form the key."""
    topics = " ".join(tags).casefold().translate(WORD_BREAKS).split()
    document = content.casefold().translate(WORD_BREAKS).split() + topics
    return frozenset(document), frozenset(topics), " " + " ".join(document) + " "


def rank_shared_facts(facts: list[dict], query: str, references: set[str]) -> list[dict]:
    """Rank eligible notes by Discord references and distinctive words before taking the item limit."""
    terms = {word for word in query.casefold().translate(WORD_BREAKS).split() if len(word) >= 4} - COMMON_TERMS
    aliases = {" ".join(name.translate(WORD_BREAKS).split()) for name in references}
    phrases = {f" {name} " for name in aliases if " " in name}
    frequencies: Counter[str] = Counter()
    candidates = []
    background = []
    seen = set()
    for fact in facts:
        content = str(fact["content"]).strip()
        if not content or content in seen:
            continue
        seen.add(content)
        labels = tuple(fact.get("tags") or ())
        size = len(content) + len(labels) + sum(map(len, labels))
        terms_for_note = _shared_terms if size <= SHARED_NOTE_CACHE_CHARS else _shared_terms.__wrapped__
        words, tags, text = terms_for_note(content, labels)
        matches = terms & words
        direct = len(aliases & words)
        if phrases:
            direct += sum(phrase in text for phrase in phrases)
        if direct or matches:
            frequencies.update(matches)
            candidates.append((fact, direct, len(matches.intersection(tags)), matches, len(words)))
        elif fact["scope"].startswith(("user:", "dm:", "channel:")):
            background.append(fact)

    # A rare name carries more evidence than a word in many notes.
    # Normalize for length so a long note has no advantage for incidental matches.
    # The input order resolves ties by importance and then by date.
    ranked = []
    for fact, direct, topics, matches, length in candidates:
        score = sum(math.log((len(seen) + 1) / (frequencies[word] + 1)) for word in sorted(matches))
        ranked.append(((direct, topics, score / math.sqrt(length)), fact))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [fact for _, fact in ranked] + background


def named_speakers(memory: list[dict], query: str, excluded: set[str]) -> set[str]:
    """Match complete names in this channel, preferring Discord IDs and longer names."""
    terms = tuple("".join(c if c.isalnum() else " " for c in query.casefold()).split())
    people = {
        (str(row["author_id"]), str(row.get("author") or ""))
        for row in memory if row.get("author_id") and not row.get("is_tool")
    }
    ids = {uid for uid, _ in people if uid not in excluded and uid.isdecimal() and uid in terms}
    if ids:
        return ids
    names: dict[tuple[str, ...], set[str]] = {}
    for uid, author in people:
        name = tuple("".join(c if c.isalnum() else " " for c in author.casefold()).split())
        if len(" ".join(name)) >= MIN_AUTHOR_CHARS and name[0] in terms:
            names.setdefault(name, set()).add(uid)
    # A shorter nickname inside a longer name does not identify a second speaker.
    covered = set()
    for name in sorted(names, key=len, reverse=True):
        for i, term in enumerate(terms):
            if term != name[0] or terms[i:i + len(name)] != name:
                continue
            span = range(i, i + len(name))
            if covered.isdisjoint(span):
                covered.update(span)
                if len(names[name]) == 1:
                    ids.update(names[name])
    return ids - excluded


def mentioned_posts(
    memory: list[dict], visible: set[str], mentioned_ids: set[str], live_id: str,
    *, load: Callable[[list[dict]], None] | None = None,
) -> list[dict]:
    """Find a speaker's latest Discord post and its reply chain in the current room."""
    if not mentioned_ids:
        return []
    # Discord IDs contain the creation time. An edit can reach storage out of order.
    by_id = {}
    latest: dict[str, int] = {}
    for row in memory:
        mid = str(row.get("message_id") or "")
        if row.get("is_tool") or mid == live_id or not mid.isdecimal():
            continue
        by_id[mid] = row
        uid = str(row.get("author_id") or "")
        if uid in mentioned_ids:
            latest[uid] = max(int(mid), latest.get(uid, 0))

    # Visit one level at a time so both speakers have room. Use the actual
    # parent rows, since the text quoted at reply time can predate an edit.
    pending = deque(sorted(latest.values(), reverse=True)[:MENTION_POSTS])
    selected = {}
    visited = set()
    while pending:
        mid = pending.popleft()
        if mid in visited:
            continue
        visited.add(mid)
        row = by_id[str(mid)]
        if load and "content" not in row:
            load([row])
        parent = str(row.get("reply_to_message_id") or "")
        if parent in by_id and int(parent) < mid:
            expected = str(row.get("reply_to_author_id") or "")
            if not expected or expected == str(by_id[parent].get("author_id")):
                pending.append(int(parent))
                row = {**row, "linked_parent": parent}
        if str(mid) not in visible:
            selected[mid] = row
            if len(selected) == RECALLED_POSTS:
                break
    return [selected[key] for key in sorted(selected, reverse=True)]


def fit_exchange(lines: list[tuple[str, str]], budget: int, slots: int) -> list[str]:
    """Keep the latest contiguous replies. Short posts can share the space of a single preview."""
    room = slots * RECALLED_TOKENS
    kept = []
    for prefix, body in lines:
        available = min(room, budget - token_count(prefix))
        size = token_count(body)
        if available < size:
            if not kept and available > token_count("..."):
                line = prefix + token_prefix(body, available, "...")
                if token_count(line) <= budget:
                    kept.append(line)
            break
        line = prefix + body
        if token_count(line) > budget:
            break
        kept.append(line)
        room -= size
        budget -= token_count(line + "\n")
    return kept


class ChatWindow:
    """Keep the first chat ID stable while the channel discards older messages."""

    MAX_CHANNELS = 512

    def __init__(self) -> None:
        """Store only the most recent channel and message IDs for this bot."""
        self._anchors: OrderedDict[tuple[str, int, int], str] = OrderedDict()

    def select(
        self, channel_id: str, memory: list[dict], indices: list[int], count: int, block: int,
    ) -> list[int]:
        """Select a suffix after the caller excludes live input, quoted posts and tools."""
        key = (channel_id, count, block)
        anchor = self._anchors.pop(key, None)
        if not count or not indices:
            return []
        start = max(0, len(indices) - count)
        if anchor is None:
            # Keep the original block alignment on the first turn and for rows without IDs.
            start -= start % block
        else:
            # Only these starts keep between count and count + block - 1 posts.
            # If the anchor left this range, start a new block with the latest count posts.
            for offset in range(min(start + 1, block)):
                if str(memory[indices[start - offset]].get("message_id") or "") == anchor:
                    start -= offset
                    break
        first = memory[indices[start]].get("message_id")
        if first:
            self._anchors[key] = str(first)
            if len(self._anchors) > self.MAX_CHANNELS:
                self._anchors.popitem(last=False)
        return indices[start:]


@dataclass(frozen=True, slots=True)
class RecapLine:
    """Depth counts back from the newest post. Missing or shortened sources always need the recap."""

    text: str
    line: str
    depth: int
    open: bool = False


@dataclass(frozen=True, slots=True)
class RecapPlan:
    """Recheck source coverage when a larger tool catalog changes the transcript."""

    newest_first: tuple[RecapLine, ...]
    limit: int
    original_posts: int
    spent_block: bool = False

    def _select(self, chat: int, room: int) -> list[RecapLine]:
        """Keep unresolved work first. Leave a quarter for the newest updates when both fit."""
        candidates = []
        seen = set()
        for point in self.newest_first:
            if point.text not in seen and point.depth > chat:
                candidates.append(point)
            seen.add(point.text)
        chosen = []
        # The last pass returns unused space to either kind of point.
        for priority, reserve in ((True, room // 4), (False, 0), (None, 0)):
            for point in candidates:
                if priority is not None and point.open != priority or point in chosen:
                    continue
                cost = token_count(point.line + "\n")
                if cost <= room - (reserve if chosen else 0):
                    chosen.append(point)
                    room -= cost
        return chosen

    def apply(self, history: Transcript, budget: int) -> Transcript:
        """Protect fresh chat. Spend one additional older block only if chat already overflowed."""
        heading = "\n<channel_recap>\nEarlier in this channel (partial recap, oldest first). Newer posts take priority.\n"
        footer = "\n</channel_recap>"
        chat = sum(not tool for tool, _ in history.rows)
        base = history
        protected = chat - history.block if chat - history.block >= Transcript.FRESH_MESSAGES else chat
        if not self.spent_block and chat < self.original_posts and budget - token_count(history) < self.limit:
            base = history.fit(budget - self.limit, min_chat=protected)
        # The newline next to the closing tag can share a token with it.
        wrapper = heading + footer
        joined = token_count(_TRANSCRIPT_END + wrapper) - token_count(_TRANSCRIPT_END)
        space = min(self.limit - token_count(wrapper), budget - token_count(base) - joined)
        entries = self._select(chat, space) if space > 0 else []
        while entries:
            # Show selected lines chronologically. Recount the actual joins, including the transcript wrapper.
            section = heading + "\n".join(
                point.line for point in sorted(entries, key=self.newest_first.index, reverse=True)
            )
            section += footer
            if token_count(section) <= self.limit:
                result = Transcript.render(list(history.rows), history.block, section)
                if token_count(result) <= budget:
                    result.included = tuple(point.text for point in entries)
                    history = result
                    break
                if base.rows != history.rows:
                    # Remove only what the selected points need, starting with tool rows.
                    target = max(token_count(base), budget - token_count(section))
                    shorter = history.fit(target, min_chat=protected)
                    spent = RecapPlan(self.newest_first, self.limit, self.original_posts, spent_block=True)
                    fitted = spent.apply(shorter, budget)
                    if fitted.included:
                        return fitted
                    # A different set of eligible sources can change the fit. Never pay for an empty recap.
                    base = history
            entries.pop()
        history.plan = self
        return history


class Transcript(str):
    """Keep row boundaries for later tool calls. The provider receives one string."""

    FRESH_MESSAGES = 10
    FRESH_TOKENS = 1024
    OLDER_TOKENS = 256
    TOOL_NOTE_TOKENS = 128

    rows: tuple[tuple[bool, str], ...]
    block: int
    recap: str
    plan: RecapPlan | None
    included: tuple[str, ...]

    @staticmethod
    def tool_note(row: dict, replies: set[str]) -> str | None:
        """Keep the outcome of a finished call. Omit only a confirmed local echo."""
        name = row.get("tool_name")
        outcome = row.get("tool_result")
        if name in {"search_notes", "search_messages", "search_transcript", "manage_note", "save_lesson", "list_channels", "context_status"}:
            # A stored lookup can outlive a correction or a change to the source room's permissions.
            # Keep protocol errors visible. The current turn still receives the complete tool result.
            result = str(outcome or "").removeprefix(f"Tool {name}: ")
            if not result.startswith("Error"):
                return f"{name} (past call). Check again for current results."
        if not name or outcome is None:
            # Chess records and older calls have only a text field.
            return str(row.get("content") or "")
        result = str(outcome).removeprefix(f"Tool {name}: ")
        if name == "post_update" and result.startswith("Posted to this chat."):
            ids = row.get("tool_message_ids")
            if ids and replies.issuperset(ids):
                return None
        if name == "send_message" and result.startswith("__MESSAGE_SENT__\n"):
            # The acknowledgement can also cover a partial send.
            result = result.removeprefix("__MESSAGE_SENT__\n")
            ids = row.get("tool_message_ids")
            if ids and replies.issuperset(ids):
                return None
        if name == "send_message":
            params = row.get("tool_params") or {}
            for key in ("channel_id", "user_id", "recipient_id"):
                if params.get(key):
                    name = f"{name} ({key}={params[key]})"
                    break
        return f"{name}: {result}"

    @classmethod
    def render(cls, rows: list[tuple[bool, str]], block: int, recap: str = "") -> Transcript:
        """Each row contains its tool flag and its complete labelled text."""
        body = "\n".join(text for _, text in rows)
        history = cls(f"<previous_conversation>\n{body}{_TRANSCRIPT_END}{recap}")
        history.rows = tuple(rows)
        history.block = block
        history.recap = recap
        history.plan = None
        history.included = ()
        return history

    def fit(self, budget: int, *, min_chat: int = 1) -> Transcript:
        """Evict old tool records first. Keep protected chat until other memory can shrink."""
        used = token_count(self)
        if used <= budget:
            return self
        if self.plan:
            base = Transcript.render(list(self.rows), self.block).fit(budget)
            return self.plan.apply(base, budget)
        if self.recap:
            return Transcript.render(list(self.rows), self.block).fit(budget)
        kept = list(self.rows)
        # Reuse counts for complete rows. Only the final candidate needs a full recount.
        while kept and used > budget:
            before = len(kept)
            rows = []
            for is_tool, text in kept:
                if is_tool and used > budget:
                    used -= token_count(text + "\n")
                else:
                    rows.append((is_tool, text))
            start = 0
            while used > budget and start + min_chat < len(rows):
                end = min(start + self.block, len(rows) - min_chat)
                used -= sum(token_count(text + "\n") for _, text in rows[start:end])
                start = end
            kept = rows[start:]
            if len(kept) == before:
                break
            used = token_count(Transcript.render(kept, self.block))
        return Transcript.render(kept, self.block)


class Lookup(str):
    """Carry one lookup and its exact row count without interpreting text from the model."""

    label: str
    count: int

    @classmethod
    def render(cls, label: str, count: int, text: str) -> Self:
        """Keep the original string in the provider message."""
        section = cls(text)
        section.label = label
        section.count = count
        return section


class TurnDetails(str):
    """Keep the boundaries of independent lookups when the catalog grows."""

    parts: tuple[str, ...]
    costs: tuple[int, int, int, int] | None

    @classmethod
    def render(
        cls, parts: list[str] | tuple[str, ...], costs: tuple[int, int, int, int] | None = None,
    ) -> TurnDetails:
        """Use six digits for each value so the DeepSeek three-digit splits keep the meter cost stable."""
        lines = list(parts)
        if costs is not None:
            total, limit, schemas, round_limit = costs
            lines.insert(1, (
                f"Harness budget in tokens ({TOKENIZER_NAME} text estimate, excluding media): {total:06}/{limit:06} base. "
                f"Includes {schemas:06} for tool schemas. Up to {round_limit:06} extra for tool rounds."
            ))
        text = cls("\n\n".join(lines))
        text.parts = tuple(parts)
        text.costs = costs
        return text

    def fit(self, target: int) -> TurnDetails:
        """Drop complete lookups before shortening ordinary context, so labels stay with their evidence."""
        kept = list(self.parts)
        result = self
        for i in range(len(kept) - 1, -1, -1):
            if token_count(result) <= target:
                break
            if isinstance(kept[i], Lookup):
                kept.pop(i)
                result = TurnDetails.render(kept, self.costs)
        return result


class ContextReport(str):
    """Keep local counts with one system string so schema expansion can update the report."""

    snapshot: ContextSnapshot
    reduced: bool


@dataclass(frozen=True, slots=True)
class ContextSnapshot:
    """Facts about the room at prompt construction. No text from chat enters this report."""

    available: int
    tools: int
    shortened: tuple[bool, ...]
    eligible: int | None
    compaction: str
    transcript_limit: int
    echoes: int = 0

    def report(
        self, history: Transcript | None, details: TurnDetails | None, *, reduced: bool = False,
    ) -> ContextReport:
        """Count only rows and lookups that survived the last fit."""
        rows = history.rows if history else ()
        tools = sum(is_tool for is_tool, _ in rows)
        chat = len(rows) - tools
        previews = sum(self.shortened[-chat:]) if chat else 0
        transcript_tokens = token_count(history.removesuffix(history.recap)) if history and rows else 0
        recap = len(history.included) if history else 0
        recap_info = f"{recap}/{self.eligible} eligible points" if self.eligible is not None else "not loaded"
        lookups = [item for item in details.parts if isinstance(item, Lookup)] if details else []
        counts = ", ".join(f"{item.count} {item.label.removesuffix('s') if item.count == 1 else item.label}" for item in lookups)
        lookup_info = f"{sum(map(token_count, lookups))} tokens ({counts})" if counts else "none"
        fit = "trimmed" if reduced else "selected"
        deliveries = f"Duplicate deliveries omitted: {self.echoes}. " if self.echoes else ""
        report = ContextReport(
            f"Local context. Posts {chat}/{self.available} ({previews} shortened), tool notes {tools}/{self.tools - self.echoes}. "
            f"{deliveries}"
            f"{transcript_tokens}/{self.transcript_limit} transcript tokens. "
            f"Recap {recap_info}, {token_count(history.recap) if history else 0} tokens. "
            f"Lookups {fit}: {lookup_info}. {self.compaction}"
        )
        report.snapshot = self
        report.reduced = reduced
        return report


@dataclass
class TierAllocation:
    """One tier's share of the budget, plus what it actually spent."""

    name: str
    budget: int
    used: int = 0
    items: int = 0
    dropped: int = 0
    cap: int = 0

    @property
    def remaining(self) -> int:
        return self.available(0)

    def available(self, spare: int) -> int:
        """Only active tiers can borrow spare tokens. Explicit limits still apply."""
        if not self.budget:
            return 0
        limit = self.budget + spare
        if self.cap:
            limit = min(limit, self.cap)
        return max(0, limit - self.used)


@dataclass
class BudgetPlan:
    """The result of an allocation: a budget per tier plus bookkeeping."""

    total: int
    tiers: dict[str, TierAllocation] = field(default_factory=dict)

    def budget_for(self, name: str) -> int:
        tier = self.tiers.get(name)
        return tier.budget if tier else 0

    def note_usage(self, name: str, used: int, items: int = 0, dropped: int = 0):
        tier = self.tiers.get(name)
        if tier is None:
            return
        tier.used = max(0, int(used))
        tier.items = max(0, int(items))
        tier.dropped = max(0, int(dropped))

    @property
    def used(self) -> int:
        return sum(t.used for t in self.tiers.values())

    def spare_after(self, *names: str) -> int:
        """Tokens the named tiers were allotted and did not spend.

        Callers hand this to the next tier so a quiet turn's slack is reused
        rather than wasted. It is computed from the tiers processed so far
        rather than accumulated tier by tier, because an accumulator
        double-counts: a tier that overspends its own share by dipping into
        the spare still reports zero shortfall, so the same tokens get
        offered again to the tier after it.
        """
        return max(
            0,
            sum(
                self.budget_for(name) - self.tiers[name].used
                for name in names
                if name in self.tiers
            ),
        )

    def summary(self) -> str:
        """One-line report for logs. Only tiers with a budget appear."""
        parts = [
            f"{name}={tier.used}/{tier.budget}"
            + (f"(-{tier.dropped})" if tier.dropped else "")
            for name, tier in self.tiers.items()
            if tier.budget
        ]
        return f"ctx {self.used}/{self.total} tokens [" + " ".join(parts) + "]"

    def as_dict(self) -> dict:
        return {
            "total": self.total,
            "used": self.used,
            "tiers": {
                name: {
                    "budget": t.budget,
                    "used": t.used,
                    "items": t.items,
                    "dropped": t.dropped,
                }
                for name, t in self.tiers.items()
            },
        }


def _coerce_int(value, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def allocate(
    total: int,
    weights: dict[str, int] | None = None,
    minimums: dict[str, int] | None = None,
    disabled: set[str] | None = None,
    caps: dict[str, int] | None = None,
) -> BudgetPlan:
    """Split ``total`` tokens across the tiers.

    ``weights``   relative share per tier; missing tiers fall back to the
                  defaults, a weight of 0 switches the tier off.
    ``minimums``  floor per tier - a tier below its floor is zeroed and its
                  share redistributed, because a starved tier is worse than
                  an absent one.
    ``disabled``  tiers the caller has turned off (control flags), zeroed
                  before any maths so their share goes to the others.
    ``caps``      per-tier ceiling; a tier never gets more than it can use,
                  and the excess is redistributed.

    Redistribution runs to a fixed point, so a cap freeing tokens can
    lift another tier over its floor in the next pass.
    """
    total = max(0, _coerce_int(total, 0))
    w = dict(DEFAULT_WEIGHTS)
    if weights:
        for key, val in weights.items():
            if key in w:
                w[key] = max(0, _coerce_int(val, w[key]))
    mins = dict(DEFAULT_MINIMUMS)
    if minimums:
        for key, val in minimums.items():
            if key in mins:
                mins[key] = max(0, _coerce_int(val, mins[key]))
    for name in disabled or ():
        w[name] = 0

    plan = BudgetPlan(total=total)
    if total <= 0:
        plan.tiers = {name: TierAllocation(name, 0) for name in TIER_ORDER}
        return plan

    ceilings = {
        name: max(0, _coerce_int((caps or {}).get(name), 0)) for name in TIER_ORDER
    }
    shares: dict[str, int] = dict.fromkeys(TIER_ORDER, 0)
    unsettled = [name for name in TIER_ORDER if w.get(name, 0) > 0]
    pool = total

    # One tier is settled per pass, so this terminates in at most
    # len(TIER_ORDER) passes. Settling in-loop (rather than settling every
    # violator at once) is what keeps the sum honest: each settled tier is
    # deducted from the pool before the next proportional split is computed,
    # so paid floors can never add up to more than the budget.
    while unsettled:
        weight_sum = sum(w[name] for name in unsettled)
        if weight_sum <= 0:
            break
        provisional = {name: pool * w[name] // weight_sum for name in unsettled}

        settled: tuple[str, int] | None = None
        # Caps first: a tier that cannot use its share must hand it back
        # before anyone measures themselves against a floor.
        for name in unsettled:
            cap = ceilings[name]
            if cap and provisional[name] > cap:
                settled = (name, cap)
                break
        if settled is None:
            for name in unsettled:
                floor = mins.get(name, 0)
                if provisional[name] >= floor:
                    continue
                # Pay the floor if the pool can afford it, otherwise drop the
                # tier: a fragment below the floor reads to the model as the
                # whole truth, which is worse than an absent section.
                pay = min(floor, ceilings[name]) if ceilings[name] else floor
                settled = (name, pay if pay <= pool else 0)
                break
        if settled is None:
            # Integer rounding can leave several tokens. Pass them on when a tier is already full.
            remainder = pool - sum(provisional.values())
            for name in unsettled:
                cap = ceilings[name]
                extra = min(remainder, cap - provisional[name]) if cap else remainder
                shares[name] = provisional[name] + extra
                remainder -= extra
            break

        name, amount = settled
        shares[name] = amount
        pool = max(0, pool - amount)
        unsettled.remove(name)

    plan.tiers = {
        name: TierAllocation(name, shares[name], cap=ceilings[name]) for name in TIER_ORDER
    }
    return plan


def weights_from_control(control: dict) -> dict[str, int]:
    """Read per-tier weights out of the bot control dict."""
    out: dict[str, int] = {}
    for name in TIER_ORDER:
        key = f"context_tier_{name}_weight"
        if key in (control or {}):
            out[name] = max(0, min(100, _coerce_int(control.get(key), DEFAULT_WEIGHTS[name])))
    return out


def fit_lines(lines: list[str], budget: int, separator: str = "\n") -> tuple[list[str], int]:
    """Keep complete lines in relevance order. Skip any line too large for the space left."""
    if budget <= 0:
        return [], len(lines)
    if token_count(separator.join(lines)) <= budget:
        return list(lines), 0
    kept: list[str] = []
    for line in lines:
        if token_count(separator.join([*kept, line])) <= budget:
            kept.append(line)
    return kept, len(lines) - len(kept)
