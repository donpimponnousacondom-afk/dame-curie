"""Local DeepSeek text accounting. The provider reports the final cost including framing and media."""

import gzip
import hashlib
import json
from collections import OrderedDict
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from threading import Lock

from tokenizers import CompiledTokenizer, Tokenizer

from control_defaults import DEFAULT_CONTROL

TOKENIZER_NAME = "DeepSeek V4.1 Flash 1214"
_TOKENIZER_SHA256 = "c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b"
_COUNT_CACHE_LIMIT = 8192


@dataclass(slots=True)
class _TextSize:
    """Keep the count and at most one checked middle cut per digest."""

    tokens: int
    cut: tuple[int, int, int] | None = None


_counts: OrderedDict[bytes, _TextSize] = OrderedDict()
_count_lock = Lock()
_TRIM = "\n\n[... prompt budget trimmed ...]\n\n"


@cache
def context_tokenizer() -> CompiledTokenizer:
    """Verify the offline vocabulary before the first turn. Never fetch one at runtime."""
    path = Path(__file__).parent / "assets/tokenizers/deepseek-v4.1-1214.json.gz"
    raw = gzip.decompress(path.read_bytes())
    if hashlib.sha256(raw).hexdigest() != _TOKENIZER_SHA256:
        raise ValueError(f"{TOKENIZER_NAME} tokenizer hash mismatch")
    return Tokenizer.from_str(raw.decode("utf-8")).compile()


def _measure(text: str, limit: int | None = None) -> tuple[_TextSize, list[int] | None]:
    """Return fresh IDs for a pending cut. Cache only the size and checked slice lengths."""
    key = hashlib.sha256(text.encode("utf-8")).digest()
    with _count_lock:
        if key in _counts:
            _counts.move_to_end(key)
            return _counts[key], None
    encoded = context_tokenizer().encode(text, add_special_tokens=False)
    size = _TextSize(len(encoded))
    with _count_lock:
        _counts[key] = size
        if len(_counts) > _COUNT_CACHE_LIMIT:
            _counts.popitem(last=False)
    return size, encoded.ids if limit is not None and size.tokens > limit else None


def token_count(text: str) -> int:
    """Count text tokens without adding message delimiters."""
    return _measure(text)[0].tokens if text else 0


def _edge(text: str, ids: list[int], limit: int, *, tail: bool) -> str:
    """Back up over a split UTF-8 sequence. Always return an exact slice of the input."""
    tokenizer = context_tokenizer()
    while limit > 0:
        tokens = ids[-limit:] if tail else ids[:limit]
        part = tokenizer.decode(tokens, skip_special_tokens=False)
        matches = text.endswith(part) if tail else text.startswith(part)
        if matches:
            return part
        limit -= 1
    return ""


def _fit_edge(text: str, limit: int, marker: str, *, tail: bool) -> str:
    """Charge the marker and recheck the join because token boundaries can change there."""
    if limit <= 0 or not text:
        return ""
    measure, ids = _measure(text, limit)
    if measure.tokens <= limit:
        return text
    room = limit - token_count(marker)
    if room <= 0:
        return marker if room == 0 else ""
    if ids is None:
        ids = context_tokenizer().encode(text, add_special_tokens=False).ids
    while room > 0:
        part = _edge(text, ids, room, tail=tail)
        result = marker + part if tail else part + marker
        excess = token_count(result) - limit
        if excess <= 0:
            return result
        room -= excess
    return marker


def token_prefix(text: str, limit: int, marker: str = "") -> str:
    """Keep the start of the text and include the end marker only when shortened."""
    return _fit_edge(text, limit, marker, tail=False)


def token_suffix(text: str, limit: int, marker: str = "") -> str:
    """Keep the end of the text and include the start marker only when shortened."""
    return _fit_edge(text, limit, marker, tail=True)


def trim_middle(text: str, limit: int) -> str:
    """Preserve both ends of a long preview and count the omission notice."""
    if limit <= 0 or not text:
        return ""
    measure, ids = _measure(text, limit)
    if measure.tokens <= limit:
        return text
    cut = measure.cut
    if cut is not None and cut[0] == limit:
        return text[: cut[1]] + _TRIM + text[len(text) - cut[2] :]
    room = limit - token_count(_TRIM)
    if room < 2:
        return token_prefix(text, limit, "…")
    if ids is None:
        ids = context_tokenizer().encode(text, add_special_tokens=False).ids
    while room >= 2:
        left = _edge(text, ids, room // 2, tail=False)
        right = _edge(text, ids, room - room // 2, tail=True)
        result = left + _TRIM + right
        excess = token_count(result) - limit
        if excess <= 0:
            measure.cut = (limit, len(left), len(right))
            return result
        room -= excess
    return _TRIM


def schema_tokens(tools: list[dict] | None) -> int:
    """Measure the compact schema payload in both initial and expanded catalogs."""
    if not tools:
        return 0
    return token_count(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))


def memory_tokens(control: dict) -> int:
    """Bound the transcript separately from the whole request."""
    limit = control.get(
        "memory_context_tokens", DEFAULT_CONTROL["memory_context_tokens"]
    )
    if type(limit) is not int or limit <= 0:
        raise ValueError("bot_control memory_context_tokens must be a positive integer")
    return limit


def prompt_tokens(control: dict) -> int:
    """The base budget excludes the independent tool allowance and output headroom."""
    limit = control.get(
        "prompt_context_tokens", DEFAULT_CONTROL["prompt_context_tokens"]
    )
    if type(limit) is not int or limit <= 0:
        raise ValueError("bot_control prompt_context_tokens must be a positive integer")
    return limit


def migrate_context_limits(loaded: dict) -> None:
    """Translate legacy controls once at load. Explicit token limits always take precedence."""
    for old, new in (
        ("memory_context_budget", "memory_context_tokens"),
        ("prompt_context_budget", "prompt_context_tokens"),
        ("short_turn_max_chars", "short_turn_max_tokens"),
    ):
        if old not in loaded:
            continue
        value = loaded.pop(old)
        if new in loaded:
            continue
        # Legacy prompt and transcript controls accepted integers written as strings.
        if (
            old != "short_turn_max_chars"
            and isinstance(value, str)
            and value.strip().isdecimal()
        ):
            value = int(value)
        if type(value) is not int or value <= 0:
            loaded[new] = value
            continue
        if old == "prompt_context_budget":
            raw = max(10_000, min(value, 2_000_000))
            value = max(10_000, raw - max(16_000, raw // 4))
        elif old == "memory_context_budget":
            value = max(1000, min(value, 96_000))
        loaded[new] = (value + 3) // 4
