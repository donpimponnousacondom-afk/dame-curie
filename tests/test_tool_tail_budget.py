"""Include dropped tool rounds in the replay budget."""

import copy

import pytest

from tool_schemas import (
    TOOL_TAIL_MAX_CHARS,
    message_chars,
    tool_tail_groups,
    trim_tool_tail,
)

HEADER = "=== TOOL RESULTS ===\n"


def _round(index: int, native: bool, result: str) -> list[dict]:
    """Provide equivalent call and result pairs for both replay formats."""
    call_id = f"call_{index}"
    if native:
        call = {"id": call_id, "function": {"name": "shell", "arguments": "{}"}}
        return [
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call_id, "content": result},
        ]
    return [
        {"role": "assistant", "content": call_id},
        {"role": "user", "content": HEADER + result},
    ]


@pytest.mark.parametrize("native", [False, True])
def test_full_tail_keeps_the_notice_across_repeated_fits(native: bool) -> None:
    """Leave room for the notice so a later prompt fit cannot evict its carrier."""
    tail = []
    for index in range(11):
        tail.extend(_round(index, native, f"paso {index} " + "ñ" * 32_000))
    for dropped in (1, 2):
        fitted = trim_tool_tail(tail)
        assert sum(map(message_chars, fitted)) == TOOL_TAIL_MAX_CHARS
        assert len(tool_tail_groups(fitted)) == 10
        prefix = "" if native else HEADER
        assert fitted[1]["content"].startswith(
            f"{prefix}[Earlier in this turn {dropped} tool round(s) were dropped"
        )
        assert f"paso {dropped} " in fitted[1]["content"]
        assert fitted[-1]["content"].startswith(f"{prefix}paso {9 + dropped} ")
        assert trim_tool_tail(copy.deepcopy(fitted)) == fitted
        tail = fitted + _round(11, native, "paso 11 " + "ñ" * 32_000)


@pytest.mark.parametrize("native", [False, True])
def test_only_newest_group_shares_space_with_the_notice(native: bool) -> None:
    """A message count eviction can leave a single result that fills the limit."""
    tail = _round(0, native, "old") + _round(1, native, "fresh " + "x" * 900)
    fitted = trim_tool_tail(tail, max_messages=2, max_chars=256)
    assert sum(map(message_chars, fitted)) == 256
    assert len(tool_tail_groups(fitted)) == 1
    assert "1 tool round(s) were dropped" in fitted[1]["content"]
    assert "visible.]\nfresh " in fitted[1]["content"]
    assert "chars truncated" in fitted[1]["content"]
    assert trim_tool_tail(copy.deepcopy(fitted), max_chars=256) == fitted


@pytest.mark.parametrize("native", [False, True])
def test_fixed_fields_and_notice_must_fit_together(native: bool) -> None:
    """An empty result models the immutable overhead check before dispatch."""
    pair = _round(1, native, "")
    exact = sum(map(message_chars, pair))
    assert trim_tool_tail(copy.deepcopy(pair), max_chars=exact) == pair
    with pytest.raises(ValueError, match="history budget"):
        trim_tool_tail(_round(0, native, "") + pair, max_messages=2, max_chars=exact)


def test_text_result_header_is_immutable() -> None:
    """A tiny character limit must never split the text call from its result."""
    with pytest.raises(ValueError, match="result headers"):
        trim_tool_tail(_round(0, False, "latest"), max_chars=len(HEADER) - 1)
