"""Root, 13 December 2026: deleted reply parents, voice memory writes and one reply fetch."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import DameCurieBot
from error_reporting import TURN_FAILURE_HEADER, FailureNotices
from providers import ProviderResult
from test_bot_mentions import app_message, mention_bot  # noqa: F401 - pytest fixtures, used by name
from test_foreground_observability import Message, foreground_bot, measured_call  # noqa: F401 - pytest fixtures, used by name


def _deleted(message_id):
    return discord.DeletedReferencedMessage(
        discord.MessageReference(message_id=message_id, channel_id=1)
    )


def _chain_bot(**extra):
    bot = SimpleNamespace(user=SimpleNamespace(id=42), _message_snapshots={}, **extra)
    for name in (
        "_reply_parent",
        "_iter_resolved_reply_chain",
        "_author_is_self",
        "_replying_to_own_message",
    ):
        setattr(bot, name, getattr(DameCurieBot, name).__get__(bot))
    return bot


def test_a_deleted_reply_parent_is_named():
    bot = _chain_bot(_directly_addressed=lambda message: True)
    message = SimpleNamespace(
        author=SimpleNamespace(id=7),
        reference=SimpleNamespace(message_id=5, resolved=_deleted(5)),
        flags=None,
    )
    assert DameCurieBot._reply_parent_context_lines(bot, message) == [
        "This is a reply to message 5, which was deleted. Its text and attachments are not available."
    ]


def test_a_deleted_reply_ancestor_is_named():
    bot = _chain_bot(
        _directly_addressed=lambda message: True,
        _render_reply_parent=lambda message, parent: "earlier words",
    )
    parent = SimpleNamespace(
        id=6,
        author=SimpleNamespace(id=8, display_name="alice"),
        reference=SimpleNamespace(message_id=5, resolved=_deleted(5)),
        flags=None,
    )
    message = SimpleNamespace(
        author=SimpleNamespace(id=7),
        reference=SimpleNamespace(message_id=6, resolved=parent),
        flags=None,
    )
    lines = DameCurieBot._reply_parent_context_lines(bot, message)
    assert lines[0] == "This is a reply to alice(8), who said:\nearlier words"
    assert lines[-1] == "alice was replying to message 5, which was deleted."


def test_intake_fetches_a_missing_parent_once(mention_bot, app_message, caplog):
    fetched = []

    async def refuse(message_id):
        fetched.append(message_id)
        raise discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
        )

    app_message.reference = SimpleNamespace(message_id=5, resolved=None)
    app_message.channel.fetch_message = refuse
    app_message.flags = None
    mention_bot._message_snapshots = {}
    for name in ("_reply_parent", "_ensure_reply_chain_resolved", "_author_is_self"):
        setattr(mention_bot, name, getattr(DameCurieBot, name).__get__(mention_bot))
    with caplog.at_level(logging.WARNING):
        asyncio.run(DameCurieBot._on_message_impl(mention_bot, app_message))
    assert fetched == [5]
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert warnings == [
        "The harness could not fetch reply parent 5 (NotFound: 404 Not Found (error code: 0): "
        "Unknown Message). Its text and attachments could not be checked."
    ]
    mention_bot._dispatch_reply.assert_called_once()


def test_intake_logs_a_failed_reply_chain(mention_bot, app_message, caplog):
    mention_bot._ensure_reply_chain_resolved = AsyncMock(
        side_effect=RuntimeError("chain broke")
    )
    with caplog.at_level(logging.WARNING):
        asyncio.run(DameCurieBot._on_message_impl(mention_bot, app_message))
    assert (
        "The harness could not resolve the reply chain of message 100000000000000004 (RuntimeError: chain broke)."
    ) in [record.getMessage() for record in caplog.records]
    mention_bot._dispatch_reply.assert_called_once()


def test_her_request_names_a_failed_reply_chain(foreground_bot, measured_call):
    bot, message = foreground_bot, Message()
    bot._ensure_reply_chain_resolved = AsyncMock(
        side_effect=RuntimeError("chain broke")
    )
    bot._generate_response = AsyncMock(
        return_value=ProviderResult("ok", metrics=measured_call)
    )
    asyncio.run(DameCurieBot._handle_message(bot, message))
    line = (
        "The harness could not resolve the reply chain of message 7 (RuntimeError: chain broke). "
        "Its reply parents could not be checked."
    )
    assert {"role": "system", "content": f"{TURN_FAILURE_HEADER}\n- {line}"} in (
        bot._generate_response.await_args.args[0]
    )


@pytest.mark.parametrize("failing", [0, 1])
def test_a_failed_voice_memory_write_reaches_her_next_prompt(failing):
    calls = []

    async def write(channel_id, item):
        calls.append(item["content"])
        if len(calls) - 1 == failing:
            raise RuntimeError("disk full")

    bot = SimpleNamespace(
        _control={"store_memory": True},
        memory=SimpleNamespace(add_to_channel_memory=write),
        user=SimpleNamespace(id=42, display_name="Curie"),
        bot_name="Curie",
        _failure_notices=FailureNotices(),
    )
    user = SimpleNamespace(id=9, display_name="root", bot=False)
    asyncio.run(
        DameCurieBot._vc_record_memory(bot, None, "300", user, "hello", "hi back")
    )
    assert calls == ["[voice] hello", "hi back"]
    expected = (
        "The harness could not save the voice transcript of root(9) to channel memory "
        "(RuntimeError: disk full). Channel history does not show it."
        if failing == 0
        else "The harness could not save your voice reply to root(9) to channel memory "
        "(RuntimeError: disk full). Channel history does not show it."
    )
    notices = bot._failure_notices.pending("300")[1]
    assert f"\n- {expected}" in notices
    assert notices.count("disk full") == 1
