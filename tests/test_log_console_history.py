import json
from datetime import UTC, datetime

import pytest

from scripts.log_console.events import EventParser
from scripts.log_console.history import EventHistory, NOT_RETAINED


OBSERVED = datetime(2026, 9, 12, 12, 30, 45, tzinfo=UTC)
PROMPT = '夜空の竜 🐉 "glass" \\ moon\n' * 100 + "EXACT PROMPT TAIL"


def event(message, *, service="bot-1", level=None):
    prefix = f"2026-09-12 10:22:49,123 - fixture - {level} - " if level else ""
    return EventParser().parse(f"{service} | {prefix}{message}\n", observed_at=OBSERVED)


def assert_bounds(history):
    assert history.event_count == sum(len(entry.records) for entry in history.entries.values())
    assert history.evidence_bytes == sum(entry.evidence_bytes for entry in history.entries.values())
    assert history.event_count <= history.max_events
    assert history.evidence_bytes <= history.max_evidence_bytes
    assert len(history.streams) <= history.max_events


def test_oversized_event_gets_explicit_marker_without_retaining_or_truncating_prompt():
    original = event("Image request start " + json.dumps({"prompt": PROMPT, "request_id": "synthetic-id"}))
    history = EventHistory(max_evidence_bytes=2048)
    marker = history.append(original)
    assert marker.omitted_events == history.omitted_events == 1
    assert marker.first.kind == "history.omitted"
    assert marker.first.message == marker.first.source_line == NOT_RETAINED
    assert "Docker logs" in marker.first.message
    assert marker.first.timestamp == original.timestamp
    assert marker.first.details["request_id"] == "synthetic-id"
    assert "prompt" not in marker.first.details and PROMPT not in "".join(marker.records)
    assert original.details["prompt"] == PROMPT
    assert history.recent() == (marker,)
    assert history.recent(errors_only=True) == (marker,)
    assert_bounds(history)


def test_tiny_positive_budget_keeps_no_oversized_evidence_or_markers():
    history = EventHistory(max_events=1, max_evidence_bytes=1)
    marker = history.append(event(PROMPT))
    assert marker.omitted_events == 1 and NOT_RETAINED == marker.first.message
    assert history.recent() == () and history.event_count == history.evidence_bytes == 0
    assert_bounds(history)


def test_stream_end_does_not_claim_an_open_traceback_is_complete():
    history = EventHistory()
    history.append(event("failed", level="ERROR"))
    history.append(event("Traceback (most recent call last):"))
    history.finish()
    entry = history.recent(errors_only=True)[0]
    assert entry.boundary == "stream-ended"
    assert entry.partial_reason == "stream ended before a following producer record"


@pytest.mark.parametrize("limit", ["count", "bytes"])
def test_over_budget_error_group_becomes_one_marker_not_a_clipped_trace(limit):
    root = event("failed", level="ERROR")
    history = EventHistory(max_events=2 if limit == "count" else 20, max_evidence_bytes=2048)
    original = history.append(root)
    history.append(event("Traceback (most recent call last):"))
    marker = history.append(event("    large frame " + PROMPT if limit == "bytes" else "Exception: final"))
    assert marker.sequence == original.sequence and marker.is_error
    assert marker.omitted_events == 3 and marker.first.kind == "history.omitted"
    assert len(marker.events) == 1 and "whole event/error group" in marker.partial_reason
    tail = history.append(event("second omitted continuation"))
    assert tail.omitted_events == history.omitted_events == 4
    assert len(tail.events) == 1 and "second omitted continuation" not in tail.first.source_line
    history.append(event("recovered", level="INFO"))
    assert history.recent(errors_only=True)[0].boundary == "next-record"
    assert_bounds(history)


def test_stream_context_count_is_bounded_along_with_history():
    history = EventHistory(max_events=3)
    for index in range(20):
        history.append(event("failed", service=f"service-{index}", level="ERROR"))
        assert_bounds(history)
    assert len(history.streams) == len(history.entries) == 3


@pytest.mark.parametrize("settings", [{"max_events": 0}, {"max_evidence_bytes": 0}])
def test_history_rejects_nonpositive_limits(settings):
    with pytest.raises(ValueError, match="positive"):
        EventHistory(**settings)
