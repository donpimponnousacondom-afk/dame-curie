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


STALE = SimpleNamespace(
    id=5,
    author=SimpleNamespace(id=8, display_name="alice"),
    content="old words",
    reference=None,
    flags=None,
)
# A snapshot of message 6 after an edit. It does not know that message 5 was deleted.
EDITED_MIDDLE = SimpleNamespace(
    id=6,
    author=SimpleNamespace(id=8, display_name="alice"),
    content="edited words",
    reference=SimpleNamespace(message_id=5, resolved=STALE),
    flags=None,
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


@pytest.mark.parametrize(
    "snapshots", [{}, {"5": STALE}], ids=["no-snapshot", "stale-snapshot"]
)
def test_a_deleted_reply_parent_is_named(snapshots):
    bot = _chain_bot(_directly_addressed=lambda message: True)
    # Discord's deletion marker wins over a snapshot of the message before it was deleted.
    bot._message_snapshots = snapshots
    message = SimpleNamespace(
        author=SimpleNamespace(id=7),
        reference=SimpleNamespace(message_id=5, resolved=_deleted(5)),
        flags=None,
    )
    assert DameCurieBot._reply_parent_context_lines(bot, message) == [
        "This is a reply to message 5, which was deleted. Its text and attachments are not available."
    ]


@pytest.mark.parametrize(
    "snapshots",
    [{}, {"5": STALE}, {"6": EDITED_MIDDLE}, {"5": STALE, "6": EDITED_MIDDLE}],
    ids=[
        "no-snapshot",
        "stale-snapshot",
        "edited-middle",
        "edited-middle-stale-parent",
    ],
)
def test_a_deleted_reply_ancestor_is_named(snapshots):
    bot = _chain_bot(
        _directly_addressed=lambda message: True,
        _render_reply_parent=lambda message, parent: parent.content,
    )
    bot._message_snapshots = snapshots
    parent = SimpleNamespace(
        id=6,
        author=SimpleNamespace(id=8, display_name="alice"),
        content="earlier words",
        reference=SimpleNamespace(message_id=5, resolved=_deleted(5)),
        flags=None,
    )
    message = SimpleNamespace(
        author=SimpleNamespace(id=7),
        reference=SimpleNamespace(message_id=6, resolved=parent),
        flags=None,
    )
    lines = DameCurieBot._reply_parent_context_lines(bot, message)
    # The newest edit of message 6 and the deletion of message 5 both reach her.
    words = "edited words" if "6" in snapshots else "earlier words"
    assert lines[0] == f"This is a reply to alice(8), who said:\n{words}"
    assert lines[-1] == "alice was replying to message 5, which was deleted."


def test_a_deleted_ancestor_on_a_cached_copy_is_named():
    """Chain 8, 7, 6, 5: only the cached copy of 7 knows that 5 was deleted."""
    bot = _chain_bot(
        _directly_addressed=lambda message: True,
        _render_reply_parent=lambda message, parent: parent.content,
    )
    fetched_six = SimpleNamespace(
        id=6,
        author=SimpleNamespace(id=9, display_name="bob"),
        content="fetched words",
        reference=SimpleNamespace(message_id=5, resolved=_deleted(5)),
        flags=None,
    )
    cached_seven = SimpleNamespace(
        id=7,
        author=SimpleNamespace(id=8, display_name="alice"),
        content="seven",
        reference=SimpleNamespace(message_id=6, resolved=fetched_six),
        flags=None,
    )
    seven = SimpleNamespace(
        id=7,
        author=SimpleNamespace(id=8, display_name="alice"),
        content="seven",
        reference=SimpleNamespace(message_id=6, resolved=None),
        flags=None,
    )
    edited_six = SimpleNamespace(
        id=6,
        author=SimpleNamespace(id=9, display_name="bob"),
        content="edited words",
        reference=SimpleNamespace(message_id=5, resolved=STALE),
        flags=None,
    )
    bot._message_snapshots = {"5": STALE, "6": edited_six, "7": cached_seven}
    message = SimpleNamespace(
        author=SimpleNamespace(id=7),
        reference=SimpleNamespace(message_id=7, resolved=seven),
        flags=None,
    )
    lines = DameCurieBot._reply_parent_context_lines(bot, message)
    assert "alice was replying to bob(9), who said:\nedited words" in lines
    assert lines[-1] == "bob was replying to message 5, which was deleted."
    assert not any("old words" in line for line in lines)


def test_an_edit_snapshot_without_a_reference_keeps_the_chain():
    """Chain 8, 7, 6, 5: the edit snapshot of 7 lost its reference to 6."""
    bot = _chain_bot(
        _directly_addressed=lambda message: True,
        _render_reply_parent=lambda message, parent: parent.content,
    )
    six = SimpleNamespace(
        id=6,
        author=SimpleNamespace(id=9, display_name="bob"),
        content="six words",
        reference=SimpleNamespace(message_id=5, resolved=_deleted(5)),
        flags=None,
    )
    seven = SimpleNamespace(
        id=7,
        author=SimpleNamespace(id=8, display_name="alice"),
        content="seven",
        reference=SimpleNamespace(message_id=6, resolved=six),
        flags=None,
    )
    edited_seven = SimpleNamespace(
        id=7,
        author=SimpleNamespace(id=8, display_name="alice"),
        content="edited seven",
        reference=None,
        flags=None,
    )
    bot._message_snapshots = {"7": edited_seven}
    message = SimpleNamespace(
        author=SimpleNamespace(id=7),
        reference=SimpleNamespace(message_id=7, resolved=seven),
        flags=None,
    )
    assert DameCurieBot._reply_parent_context_lines(bot, message)[-3:] == [
        "They are answering alice, not you, unless they also mentioned you.",
        "alice was replying to bob(9), who said:\nsix words",
        "bob was replying to message 5, which was deleted.",
    ]
    assert DameCurieBot._reply_parent_context_lines(bot, message)[0] == (
        "This is a reply to alice(8), who said:\nedited seven"
    )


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


def test_intake_resolves_a_reply_to_her_snapshot_message(mention_bot, app_message):
    """A snapshot does not stop the fetch: _directly_addressed reads reference.resolved."""
    hers = SimpleNamespace(
        id=5, author=SimpleNamespace(id=mention_bot.user.id), content="her words"
    )
    fetched = []

    async def fetch(message_id):
        fetched.append(message_id)
        return hers

    app_message.author = SimpleNamespace(id=100000000000000002, bot=False)
    app_message.content = "what did you mean"
    app_message.reference = SimpleNamespace(message_id=5, resolved=None)
    app_message.channel.fetch_message = fetch
    app_message.flags = None
    mention_bot._message_snapshots = {"5": hers}
    for name in ("_reply_parent", "_ensure_reply_chain_resolved", "_author_is_self"):
        setattr(mention_bot, name, getattr(DameCurieBot, name).__get__(mention_bot))
    asyncio.run(DameCurieBot._ensure_reply_chain_resolved(mention_bot, app_message))
    assert fetched == [5]
    assert app_message.reference.resolved is hers
    assert DameCurieBot._directly_addressed(mention_bot, app_message)


def test_a_failed_fetch_with_a_snapshot_only_logs(caplog):
    async def refuse(message_id):
        raise discord.HTTPException(
            SimpleNamespace(status=503, reason="Unavailable"), "busy"
        )

    bot = _chain_bot(_directly_addressed=lambda message: False)
    bot._message_snapshots = {"5": STALE}
    message = SimpleNamespace(
        author=SimpleNamespace(id=7),
        reference=SimpleNamespace(message_id=5, resolved=None),
        channel=SimpleNamespace(fetch_message=refuse),
        flags=None,
    )
    with caplog.at_level(logging.WARNING):
        line = asyncio.run(DameCurieBot._ensure_reply_chain_resolved(bot, message))
    # The snapshot still gives her the parent text, so her request gets no failure line.
    assert line == ""
    assert [record.getMessage() for record in caplog.records] == [
        "The harness could not fetch reply parent 5 (HTTPException: 503 Unavailable (error code: 0): busy). "
        "Its text and attachments could not be checked."
    ]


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
    user = SimpleNamespace(id=9, display_name="root api_key=sk-live-123", bot=False)
    asyncio.run(
        DameCurieBot._vc_record_memory(bot, None, "300", user, "hello", "hi back")
    )
    assert calls == ["[voice] hello", "hi back"]
    expected = (
        "The harness could not save the voice transcript of root api_key=[REDACTED](9) to channel memory "
        "(RuntimeError: disk full). Channel history does not show it."
        if failing == 0
        else "The harness could not save your voice reply to root api_key=[REDACTED](9) to channel memory "
        "(RuntimeError: disk full). Channel history does not show it."
    )
    notices = bot._failure_notices.pending("300")[1]
    assert f"\n- {expected}" in notices
    assert notices.count("disk full") == 1
    assert "sk-live-123" not in notices
