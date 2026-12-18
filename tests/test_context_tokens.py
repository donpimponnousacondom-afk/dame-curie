"""Verify the bundled DeepSeek tokenizer, stable estimates and Unicode-safe clipping."""

import gzip
from pathlib import Path

import pytest

from context_tokens import (
    context_tokenizer,
    memory_tokens,
    migrate_context_limits,
    prompt_tokens,
    token_count,
    token_prefix,
    token_suffix,
    trim_middle,
)


def test_published_vocabulary_and_number_splits() -> None:
    """These IDs come from the pinned 1214 vocabulary and its three-digit splitter."""
    text = "Hello world!1234567890"
    assert context_tokenizer().encode(text, add_special_tokens=False).ids == [
        19923,
        2058,
        3,
        6895,
        18009,
        25744,
        18,
    ]
    assert token_count(text) == 7
    assert token_count("🪿" * 24) > token_count("x" * 24)


def test_mismatched_asset_stops_loading(monkeypatch: pytest.MonkeyPatch) -> None:
    """A changed local vocabulary must fail before it can affect the prompt."""
    monkeypatch.setattr(Path, "read_bytes", lambda self: gzip.compress(b"{}"))
    with pytest.raises(ValueError, match="tokenizer hash mismatch"):
        context_tokenizer.__wrapped__()


@pytest.mark.parametrize(
    "part",
    [
        "🦆🫠🪿🔥",
        "中文、かな",
        "a\u0301 é\t12\r\n",
        "[]=>test()!",
        "<｜begin▁of▁sentence｜>",
    ],
)
def test_cut_keeps_original_unicode_and_counts_its_notice(part: str) -> None:
    """A token can contain only part of a character. A join can cost another token."""
    text = part * 28
    assert token_prefix(text, token_count(text), "...") == text
    assert token_suffix(text, token_count(text), "...") == text
    assert trim_middle(text, token_count(text)) == text
    for limit in (0, 1, 2, 5, 9, 15, 20, 23):
        start, end = token_prefix(text, limit), token_suffix(text, limit)
        assert text.startswith(start) and text.endswith(end)
        for actual in (
            start,
            end,
            trim_middle(text, limit),
            token_prefix(text, limit, "[cut]"),
            token_suffix(text, limit, "[cut]"),
        ):
            assert "\ufffd" not in actual
            assert token_count(actual) <= limit


def test_context_controls_have_explicit_units() -> None:
    """Legacy values keep their prior reserve once. Token overrides survive reload."""
    old = {
        "memory_context_budget": 96_000,
        "prompt_context_budget": 240_000,
        "short_turn_max_chars": 80,
    }
    migrate_context_limits(old)
    assert old == {
        "memory_context_tokens": 24_000,
        "prompt_context_tokens": 45_000,
        "short_turn_max_tokens": 20,
    }
    old.update(prompt_context_budget=96_000, prompt_context_tokens=98_304)
    migrate_context_limits(old)
    assert "prompt_context_budget" not in old
    assert prompt_tokens(old) == prompt_tokens({}) == 98_304
    assert memory_tokens({}) == 49_152
    with pytest.raises(ValueError, match="memory_context_tokens"):
        memory_tokens({"memory_context_tokens": -2})
    with pytest.raises(ValueError, match="prompt_context_tokens"):
        prompt_tokens({"prompt_context_tokens": False})
