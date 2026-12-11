"""Repetition in what the bot says.

Inside a single reply, repetition reaches Discord as the model wrote it.
Root, 1 November 2026: the scrubbers that collapsed laugh runs, doubled
words and echo loops are removed; a loop in Discord is a signal to fix the
cause. Across replies, the same phrase opening six messages running is a
pattern no single message is wrong for, so the model is told about it.
"""

from types import SimpleNamespace


from bot import DameCurieBot


# ─── within one reply ────────────────────────────────────────────────────


# ─── across replies ──────────────────────────────────────────────────────


def _bot(control=None, self_id=1):
    return SimpleNamespace(
        _control=control if control is not None else {},
        user=SimpleNamespace(id=self_id),
    )


def _mine(*contents):
    return [{"author_is_bot": True, "content": c} for c in contents]


def test_varied_openers_say_nothing():
    note = DameCurieBot._self_repetition_note(
        _bot(), _mine("hi", "there you go", "what is up", "ok then")
    )
    assert note == ""
    # The stored time prefix is not an opening word.
    stamped = [
        f"[2026-11-01 02:3{i}:00 CET] {text}"
        for i, text in enumerate(("hi", "there you go", "what is up", "ok then"))
    ]
    assert DameCurieBot._self_repetition_note(_bot(), _mine(*stamped)) == ""


def test_tool_rows_are_not_speech():
    rows = [
        {"author_is_bot": True, "is_tool": True, "content": "Called x with {}"}
        for _ in range(6)
    ]
    assert DameCurieBot._self_repetition_note(_bot(), rows) == ""


def test_an_empty_or_short_history_says_nothing():
    assert DameCurieBot._self_repetition_note(_bot(), []) == ""
    assert DameCurieBot._self_repetition_note(_bot(), None) == ""
    assert DameCurieBot._self_repetition_note(_bot(), _mine("jaja a", "jaja b")) == ""


def test_the_nudge_can_be_switched_off():
    note = DameCurieBot._self_repetition_note(
        _bot({"self_repetition_note_enabled": False}),
        _mine("jaja a", "jaja b", "jaja c"),
    )
    assert note == ""


def test_messages_attributed_by_id_count_too():
    # Not every stored row carries author_is_bot; some only have the id.
    rows = [
        {"author_id": "1", "content": c} for c in ("jaja a", "jaja b", "jaja c")
    ]
    assert DameCurieBot._self_repetition_note(_bot(self_id=1), rows)
