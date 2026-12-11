"""Regression tests for send_message vs leftover plaintext.

2026-08-02: a "checking…" placeholder via send_message dropped the later
follow-up answer. 2026-08-14: leftover assistant content on the SAME
generation as send_message posted a second Discord reply ping.
"""

import json

import pytest

from bot import (
    _beside_text_is_early_update,
    _should_skip_plaintext_after_send,
)


def _native_call(name, args, call_id="call_1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def test_message_sent_followup_with_empty_response_still_returns_early():
    last = []
    all_results = ["Tool send_message: __MESSAGE_SENT__\ndone"]
    assert (
        _should_skip_plaintext_after_send(
            last, all_results, followup_turn_ran=True, response=""
        )
        is True
    )


# ---------------------------------------------------------------------------
# Root, 1 November 2026: the bot reads no intent from the words of a reply.
# A word regex once took "a man checking whether..." in a finished reply for
# an "on it" promise, called the model again and posted the reply twice.
# send_message ends the turn. A progress update is text beside tool calls.
# ---------------------------------------------------------------------------


KNOWN_TOOLS = {
    "web_search", "shell", "fetch_url", "react", "send_message", "no_response",
    "wait", "sleep", "image_generator", "send_file", "send_media",
}


@pytest.mark.parametrize(
    ("calls", "text", "is_update"),
    [
        ([_native_call("web_search", {})], "Looking it up.", True),
        ([_native_call("shell", {}), _native_call("fetch_url", {}, "c2")], "Pulling the logs.", True),
        # Validated names: the tool_ prefix and the flat form are the same tool.
        ([_native_call("tool_web_search", {})], "Looking it up.", True),
        ([{"id": "c1", "name": "web_search", "arguments": "{}"}], "Looking it up.", True),
        # shell with files= delivers those files: no early update.
        ([_native_call("shell", {"command": "ls", "files": "out.zip"})], "Here is the archive.", False),
        ([_native_call("shell", {"command": "ls", "files": ""})], "Listing it.", True),
        # Only silent tools: the model is not called again, so the text is the
        # reply and goes through the normal reply path.
        ([_native_call("react", {})], "nice", False),
        # A final or pausing call in the response: the text is no update.
        ([_native_call("web_search", {}), _native_call("send_message", {}, "c2")], "Looking it up.", False),
        ([_native_call("web_search", {}), _native_call("tool_send_message", {}, "c2")], "Looking it up.", False),
        ([_native_call("web_search", {}), {"id": "c2", "name": "send_message", "arguments": "{}"}], "Looking it up.", False),
        ([_native_call("send_message", {})], "Here you go.", False),
        ([_native_call("no_response", {})], "I will stay quiet.", False),
        ([_native_call("web_search", {}), _native_call("wait", {}, "c2")], "brb", False),
        ([_native_call("web_search", {}), _native_call("sleep", {}, "c2")], "night", False),
        # An alias, a plugin or an unknown name keeps the after-call rule.
        ([_native_call("web_search", {}), _native_call("message", {}, "c2")], "Looking it up.", False),
        # A media delivery is the reply; its text keeps the after-call rule.
        ([_native_call("image_generator", {})], "Here is your image.", False),
        ([_native_call("web_search", {}), _native_call("send_media", {}, "c2")], "Here it is.", False),
        # A batch over the call limit posts nothing; dispatch refuses it.
        ([_native_call("web_search", {}, f"c{index}") for index in range(11)], "Looking it up.", False),
        # A malformed batch posts nothing; dispatch then reports its failure.
        (["not a call"], "Looking it up.", False),
        ([{"id": "c1", "function": "web_search"}], "Looking it up.", False),
        # No text, or no tool calls: nothing to post as an update.
        ([_native_call("web_search", {})], "  ", False),
        ([], "plain answer", False),
    ],
)
def test_beside_text_posts_early_only_next_to_working_calls(calls, text, is_update):
    assert _beside_text_is_early_update(calls, text, KNOWN_TOOLS) is is_update
