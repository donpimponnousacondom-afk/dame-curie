import io
import json
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from scripts.log_console import events
from scripts.log_console.events import EventParser
from scripts.log_console.jsonl import write_jsonl


OBSERVED = datetime(2026, 9, 12, 12, 30, 45, tzinfo=UTC)
PROMPT = '夜空の竜 🐉 "glass" \\ moon\n' * 100 + "EXACT PROMPT TAIL"


def image_line(payload):
    return "bot-1 | 2026-09-12 10:22:49,123 - bot_tools - INFO - Image request start " + payload + "\n"


@pytest.mark.parametrize("key", [r"\u0061pi_key", r"\u0045nv", r"\u0041uthorization"])
def test_deep_fallback_does_not_leak_json_escaped_auth_or_config_keys(key):
    payload = '{"' + key + '": ["synthetic-secret-not-for-console"], "nested":' + '[' * 5000 + '0' + ']' * 5000 + '}'
    output = io.StringIO()
    write_jsonl([image_line(payload), "bot-1 | next event\n"], output, clock=lambda: OBSERVED)
    encoded = output.getvalue()
    assert "synthetic-secret-not-for-console" not in encoded
    records = [json.loads(line) for line in encoded.splitlines()]
    assert records[0]["parse_error"] == "RecursionError"
    assert "[REDACTED]" in records[0]["source_line"]
    assert records[1]["message"] == "next event"


def test_recursive_redaction_failure_is_visible_without_clipping_source(monkeypatch):
    monkeypatch.setattr(events, "safe_fields", Mock(side_effect=RecursionError("synthetic recursion failure")))
    line = image_line(json.dumps({"prompt": PROMPT, "request_id": "synthetic-id"}))
    event = EventParser().parse(line, observed_at=OBSERVED)
    assert event.parse_error == "RecursionError" and event.details == {}
    assert event.kind == "unparsed" and event.scope == "tool"
    assert event.source_line == line.rstrip("\n")
    assert "synthetic recursion failure" not in event.json_line()


@pytest.mark.parametrize("failure", [RecursionError, ValueError])
def test_final_serialization_failure_does_not_stop_jsonl(monkeypatch, failure):
    original = json.dumps

    def fail_final_fields(value, **kwargs):
        if isinstance(value, dict) and "schema_version" in value and value.get("details"):
            raise failure("synthetic encoding failure")
        return original(value, **kwargs)

    line = image_line(json.dumps({"prompt": PROMPT}))
    monkeypatch.setattr(events.json, "dumps", fail_final_fields)
    output = io.StringIO()
    write_jsonl([line, "bot-1 | next event\n"], output, clock=lambda: OBSERVED)
    first, second = [json.loads(line) for line in output.getvalue().splitlines()]
    assert first["parse_error"] == failure.__name__ and first["kind"] == "unparsed"
    assert first["details"] == {}
    assert json.loads(first["message"].removeprefix("Image request start "))["prompt"] == PROMPT
    assert second["message"] == "next event" and second["parse_error"] is None
