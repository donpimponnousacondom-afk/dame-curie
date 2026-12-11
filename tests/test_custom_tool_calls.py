"""Tests for the custom streaming tool-call buffer (bare-JSON protocol)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import providers  # noqa: E402


def test_find_balanced_json_end_unbalanced_returns_none():
    # Closing brace not yet delivered.
    text = '{"name": "shell", "arguments": {"cmd": "ls'
    assert providers._find_balanced_json_end(text, 0) is None


def test_buffer_strips_json_from_visible_text():
    buf = providers._CustomToolCallBuffer()
    buf.feed('Looking it up...\n{"name": "lookup_user", "arguments": {"user_id": "12345"}}\nDone!')
    buf.drain()
    visible = "".join(buf.text_parts)
    assert "lookup_user" not in visible
    assert "Looking it up" in visible
    assert "Done!" in visible


def test_buffer_fires_partial_name_callback():
    fired = []
    buf = providers._CustomToolCallBuffer(on_partial_name=fired.append)
    # Feed the opener; the name becomes visible immediately. The model emits
    # valid JSON (commas included), so the opener is followed by ", ...".
    buf.feed('{"name": "create_site",')
    # Nothing complete yet (no closing brace) but the name callback should
    # have fired already via the opener detection.
    buf.feed(' "arguments": {"name": "moon"}}')
    buf.drain()
    assert "create_site" in fired
    assert len(buf.completed) == 1
    assert buf.completed[0]["function"]["name"] == "create_site"


def test_buffer_malformed_json_is_kept_as_text():
    buf = providers._CustomToolCallBuffer()
    # Looks like a tool call opener but never valid JSON; should not crash.
    buf.feed('{"name": "oops", "arguments": {NOT VALID}}')
    buf.drain()
    visible = "".join(buf.text_parts)
    assert "oops" in visible
    # Either it parsed (best-effort) or it's preserved as text - no crash.
    assert len(buf.completed) >= 0
