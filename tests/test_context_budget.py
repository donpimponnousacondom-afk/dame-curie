"""Per-tier context budget allocation.

The one invariant that matters: an allocation never hands out more than it
was given. Everything above it in bot.py trusts that, because the transcript
is sized from what is left over.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from context_budget import (  # noqa: E402
    DEFAULT_MINIMUMS,
    TIER_ORDER,
    allocate,
    fit_lines,
    weights_from_control,
)


def test_weak_word_overlap_cannot_replace_a_stronger_memory() -> None:
    """A few shared words can resolve a close match without overruling a clear lead."""
    from context_budget import rank_warm_matches

    close = {"similarity": 0.9, "content": "Alice picked Friday."}
    weak = {"similarity": 0.73, "content": "what about her old plan from the meeting before the last one"}
    assert rank_warm_matches([weak, close], "what about her?") == [close, weak]


def _total(plan):
    return sum(t.budget for t in plan.tiers.values())


def test_every_tier_capped_spends_only_what_is_wanted():
    caps = {"recent": 5000, "recap": 900, "ltm": 1000, "entity": 500, "facts": 500, "web": 100}
    plan = allocate(100_000, caps=caps)
    assert {n: plan.budget_for(n) for n in TIER_ORDER} == caps


def test_weights_come_from_the_control_set():
    control = {f"context_tier_{n}_weight": 20 for n in TIER_ORDER}
    assert weights_from_control(control) == dict.fromkeys(TIER_ORDER, 20)
    # Out-of-range values are clamped rather than trusted.
    assert weights_from_control({"context_tier_ltm_weight": -5})["ltm"] == 0
    assert weights_from_control({"context_tier_ltm_weight": 9999})["ltm"] == 100
    # Keys nobody set are simply absent, so allocate() uses its defaults.
    assert weights_from_control({}) == {}


def test_zero_budget_yields_every_tier_at_zero():
    plan = allocate(0)
    assert set(plan.tiers) == set(TIER_ORDER)
    assert _total(plan) == 0


def test_fit_lines_keeps_nothing_rather_than_half_a_line():
    # A truncated first fact reads to the model as the complete fact.
    assert fit_lines(["a long fact"], 2) == ([], 1)
    assert fit_lines(["anything"], 0) == ([], 1)


def test_fit_lines_skips_a_large_fact_without_starving_shorter_evidence() -> None:
    """One oversized result must not remove smaller complete facts."""
    assert fit_lines(["a very long fact", "red", "too long", "tan"], 3) == (["red", "tan"], 2)


def test_usage_reporting_and_remaining():
    plan = allocate(100_000)
    plan.note_usage("ltm", 3000, items=4, dropped=2)
    assert plan.tiers["ltm"].used == 3000
    assert plan.tiers["ltm"].remaining == plan.budget_for("ltm") - 3000
    assert plan.used == 3000
    summary = plan.summary()
    assert "ltm=3000/10909(-2)" in summary
    assert plan.as_dict()["tiers"]["ltm"]["items"] == 4


def test_spare_tokens_respect_explicit_limits_and_disabled_tiers() -> None:
    """A quiet recap can extend a lookup only within the configured maximum."""
    plan = allocate(3000, disabled={"web", "entity", "facts"}, caps={"ltm": 96})
    plan.note_usage("ltm", 12)
    spare = plan.spare_after("recap")
    assert spare > 96
    assert plan.tiers["ltm"].available(spare) == 84
    assert plan.tiers["web"].available(spare) == 0
    assert plan.tiers["recent"].available(spare) == plan.budget_for("recent") + spare


def test_minimums_are_honored_when_affordable():
    plan = allocate(10_000, weights={"recent": 99, "ltm": 1})
    # One percent of 10k cannot reach the 128-token minimum.
    assert plan.budget_for("ltm") == DEFAULT_MINIMUMS["ltm"]
    assert _total(plan) <= 20_000


def test_lookup_counts_the_join_with_the_last_word() -> None:
    """DeepSeek combines some punctuation with the newline after a fact."""
    from context_tokens import token_count

    rows = ["Ada chose the ferry.", "Ben agreed."]
    cost = token_count("\n".join(rows))
    assert fit_lines(rows, cost) == (rows, 0)
    assert fit_lines(["large " * 200, *rows], cost) == (rows, 1)
    assert fit_lines(rows, cost - 1) == (rows[:1], 1)


def test_rounding_respects_every_tier_ceiling() -> None:
    """Rounding must not spend a spare token on a full transcript or recap."""
    for total in range(17_400, 17_420):
        caps = {"recent": 1024, "recap": 4096}
        plan = allocate(total, caps=caps)
        assert _total(plan) == total
        for name, ceiling in caps.items():
            assert plan.budget_for(name) <= ceiling
    caps = dict.fromkeys(TIER_ORDER, 1000)
    assert _total(allocate(6001, caps=caps, weights=dict.fromkeys(TIER_ORDER, 1))) == 6000
