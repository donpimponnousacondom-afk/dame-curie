"""Verify the bundled DeepSeek tokenizer, stable estimates and Unicode-safe clipping."""

import gzip
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

import context_tokens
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


def test_unchanged_preview_reuses_only_verified_positions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An edit or a different allowance needs a fresh cut. A repeat can reuse the same offsets."""
    text = "Private opening 🪿" + "新しい文章と numbers 1234 " * 120 + "Private ending"
    edge = Mock(wraps=context_tokens._edge)
    monkeypatch.setattr(context_tokens, "_edge", edge)
    preview = trim_middle(text, 80)
    calls = edge.call_count
    assert calls >= 2 and token_count(preview) <= 80
    assert preview.startswith("Private opening") and preview.endswith("Private ending")
    assert trim_middle(text, 80) == preview
    assert edge.call_count == calls
    assert token_count(trim_middle(text, 36)) <= 36
    assert edge.call_count > calls
    assert trim_middle(text + " edited", 36).endswith(" edited")
    assert "Private opening" not in repr(context_tokens._counts)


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


@pytest.mark.parametrize("clip", [token_prefix, trim_middle])
def test_first_cut_encodes_the_source_only_once(
    clip: Callable[[str, int], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reuse the initial encoding while cutting. Do not retain source text or IDs in the count cache."""
    original = context_tokenizer()
    observed = Mock(wraps=original)
    monkeypatch.setattr(context_tokens, "context_tokenizer", lambda: observed)
    text = ("prefix " if clip is token_prefix else "middle ") + "多言語🎺☃" * 1000
    assert token_count(clip(text, 128)) <= 128
    assert sum(call.args[0] == text for call in observed.encode.call_args_list) == 1
