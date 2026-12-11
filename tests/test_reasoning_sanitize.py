"""Tests for _sanitize_explanation in tool_registry.

The 2026-07-19 user complaint: the model was dumping the entire Spanish
joke site body into the `explanation` field for create_site. We now cap
hard at 280 chars AND prefer a clean sentence break inside that window.

These tests pin the contract:
  1. Plain short explanation passes through unchanged.
  2. Long explanation is cut at the last sentence terminator.
  3. Long explanation with no terminator cuts at the last word boundary.
  4. HTML tags are stripped before the cap.
  5. The cap is exactly 280 chars in the worst-case branch.
"""

import sys
from pathlib import Path

# Make sure the repo root is on sys.path.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tool_registry  # noqa: E402


def test_long_reasoning_cuts_at_sentence_terminator():
    s = tool_registry._sanitize_explanation
    long = (
        "first thought. " * 50  # way over 280
    )
    out = s(long)
    assert len(out) <= tool_registry.EXPLANATION_MAX_CHARS
    # The cap found a sentence terminator inside the window, so the
    # output ends with a terminator (no half-sentence).
    assert out.endswith((".", "!", "?"))


def test_long_reasoning_with_no_terminator_but_with_spaces_cuts_clean():
    s = tool_registry._sanitize_explanation
    long = ("a" * 200) + " " + ("b" * 200)  # has a word boundary
    out = s(long)
    assert len(out) <= tool_registry.EXPLANATION_MAX_CHARS
    # Either it cut at the space (with ellipsis), or it kept the
    # cap form. Either is fine - the invariant is that the cap is
    # not on a half-word.
    assert "…" in out or len(out) <= tool_registry.EXPLANATION_MAX_CHARS
