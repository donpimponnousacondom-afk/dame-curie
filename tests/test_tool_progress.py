"""Tests for tool_progress.ToolProgress.

Covers the four behaviors the user actually cares about:
  1. First post is the generic "working on it…" (no tool name yet)
  2. update() replaces the previous sentence in place (one line, not a log)
  3. Rate limit coalesces rapid updates - the channel doesn't see every tick
  4. notify_streaming() + stop() cleanly deletes the message so the
     channel is left with only the tool's own streamed output
  5. stop() is idempotent and safe from finally blocks

We test against a fake Message/Channel so we don't need Discord.
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

# Make sure the repo root is on the path so the test can import
# `tool_progress` without an installed package.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tool_progress  # noqa: E402
from response_observability import harness_block  # noqa: E402


@pytest.fixture(autouse=True)
def _post_at_once(monkeypatch):
    """Skip the real wait before the first post."""
    monkeypatch.setattr(tool_progress, "_DEFERRED_POST_WINDOW", 0.01)
    monkeypatch.setattr(tool_progress, "_GRACE_BEFORE_FIRST_POST", 0.01)


class FakeChannel:
    def __init__(self):
        self.sent = []  # list of (content,) or (file=,) tuples
        self.edited = []  # list of Message objects we edited (and their last content)
        self.deleted = []  # list of Message objects we deleted
        self._next_id = 1

    async def send(self, content=None, file=None, **kwargs):
        msg = SimpleNamespace(
            id=self._next_id,
            content=content,
            channel=self,
            _deleted=False,
            _edit_count=0,
        )
        self._next_id += 1
        self.sent.append(msg)

        # Mirror discord.Message.edit/delete
        async def edit(content=None, **kw):
            msg.content = content
            msg._edit_count += 1
            self.edited.append(msg)

        async def delete():
            msg._deleted = True
            self.deleted.append(msg)

        msg.edit = edit
        msg.delete = delete
        return msg


class FakeMessage:
    def __init__(self, platform="discord"):
        self.channel = FakeChannel()
        self.tool_platform = platform
        self.replies = []  # content of every reply() call

    async def reply(self, content=None, **kwargs):
        # Mirror the discord.Message.reply signature: post a new message
        # referencing this one. For test purposes, post via the channel
        # and record that a reply was used.
        self.replies.append(content)
        return await self.channel.send(content, **kwargs)


def test_initial_post_is_generic():
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    asyncio.run(prog.start())
    assert len(msg.channel.sent) == 1
    assert msg.channel.sent[0].content == harness_block("working on it…")
    asyncio.run(prog.stop())


def test_update_replaces_in_place():
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]

    # First update - tool name + reasoning appended to buffer.
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "checking disk usage."))
    assert msg_obj.content == harness_block("thinking: checking disk usage. → shell")
    # New tool - buffer resets to the new reasoning (new tool = new line).
    prog._last_edit = 0
    asyncio.run(prog.update("web_search", "searching the docs."))
    assert msg_obj.content == harness_block("thinking: searching the docs. → web_search")
    asyncio.run(prog.stop())


def test_rate_limit_coalesces_rapid_updates():
    """Two updates within 2s should only post one edit."""
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    # First update - go through (force last_edit to 0 so the rate limit
    # treats the post-start window as already-elapsed).
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "doing thing one."))
    assert msg_obj.content == harness_block("thinking: doing thing one. → shell")
    # Second update immediately - should be cached but NOT edited
    edits_before = len(msg.channel.edited)
    asyncio.run(prog.update("shell", "doing thing two."))
    # No new edit because we're within the rate limit window
    assert len(msg.channel.edited) == edits_before
    # The pending line is still recorded so a future call picks it up
    assert "doing thing two." in prog._reasoning_buffer
    asyncio.run(prog.stop())


def test_notify_streaming_marks_for_deletion():
    """notify_streaming() makes the next stop() actually delete."""
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    asyncio.run(prog.start())
    posted_msg = msg.channel.sent[0]
    # Simulate tool's first chunk going out
    prog.notify_streaming()
    # The next update() should be a no-op (streaming has started)
    edits_before = len(msg.channel.edited)
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "now streaming"))
    assert len(msg.channel.edited) == edits_before
    asyncio.run(prog.stop())
    assert posted_msg in msg.channel.deleted


def test_start_is_idempotent():
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    asyncio.run(prog.start())
    asyncio.run(prog.start())
    # Only one post despite two starts
    assert len(msg.channel.sent) == 1
    asyncio.run(prog.stop())


def test_tool_base_helper_signals_progress():
    """The base Tool._signal_streaming() helper routes through
    bot._current_progress_by_channel. Under load many channels can
    have tool batches in flight, and the per-channel dict makes
    sure tool B in channel Y doesn't accidentally notify channel X's
    progress."""
    import tools

    # Subclass Tool with a no-op execute/get_description to test _signal_streaming
    class _Stub(tools.Tool):
        def get_description(self):
            return ""

        async def execute(self, message, **kwargs):
            return ""

    # Build a fake "bot" with a per-channel progress dict
    fake_progress = SimpleNamespace()
    signaled = []
    fake_progress.notify_streaming = lambda: signaled.append(True)
    fake_message = SimpleNamespace(channel=SimpleNamespace(id=42))
    fake_bot = SimpleNamespace(_current_progress_by_channel={"42": fake_progress})

    inst = _Stub(fake_bot)
    inst._signal_streaming(fake_message)
    assert signaled == [True]

    # No bot attached: no-op
    inst2 = _Stub(None)
    inst2._signal_streaming()  # should be a silent no-op, not raise

    # No _current_progress_by_channel on the bot: no-op
    inst3 = _Stub(SimpleNamespace())
    inst3._signal_streaming(fake_message)  # also a no-op

    # The per-channel bug under load: when a tool batches across
    # many channels and the helper doesn't have the message in scope,
    # the OLD code (single ``bot._current_progress``) would signal
    # whatever channel's progress was last written - almost always
    # the WRONG one. The NEW code without ``message`` only acts when
    # the dict has exactly one entry (the single-channel bot case),
    # so a multi-channel bot never accidentally signals the wrong
    # progress just because the helper couldn't resolve the channel.
    wrong_chan = SimpleNamespace(channel=SimpleNamespace(id=99))
    multi_bot = SimpleNamespace(
        _current_progress_by_channel={
            "42": fake_progress,
            "99": SimpleNamespace(notify_streaming=lambda: signaled.append("WRONG")),
        }
    )
    inst_multi = _Stub(multi_bot)
    signaled.clear()
    inst_multi._signal_streaming()  # no message passed, multi-channel bot
    # Both progresses are still alive; the helper didn't pick a random
    # one. The user gets the wrong-channel-delete bug NOT triggered.
    assert signaled == []
    # When the helper DOES have the message, the per-channel lookup
    # works as expected.
    signaled.clear()
    inst_multi._signal_streaming(fake_message)  # id=42
    assert signaled == [True]
    signaled.clear()
    inst_multi._signal_streaming(wrong_chan)  # id=99
    assert signaled == ["WRONG"]  # the right channel's progress WAS signaled


def test_progress_not_posted_when_start_skipped():
    """If the bot didn't create a progress (flag off, no batch), start() is
    a no-op and update() does nothing - exactly the disabled-by-default case."""
    msg = FakeMessage()
    # The control flag check happens in bot.py, not in ToolProgress itself.
    # But we can verify the *tool* handles the case where start was never
    # called gracefully.
    prog = tool_progress.ToolProgress(msg)
    # Never call start
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "should be ignored"))
    # No post, no edit
    assert msg.channel.sent == []
    assert msg.channel.edited == []


# ---- per-token tick() (live streaming progress) ----


def test_tick_tool_name_only_shows_using_when_no_reasoning():
    """The 'using <tool>…' state fires when the tool is announced
    but no reasoning has arrived yet. Once reasoning arrives, the
    line transitions to 'using <tool>: <tail>'."""
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    # Tool announced first, no reasoning yet.
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="", tool_name="lookup_user"))
    assert msg_obj.content == harness_block("using lookup_user…")
    # Reasoning arrives, transitions to '<reasoning> → <tool>'.
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="looking that up."))
    assert msg_obj.content == harness_block("thinking: looking that up. → lookup_user")
    asyncio.run(prog.stop())


def test_tick_rate_limits_to_avoid_429():
    """Rapid ticks within _TOKEN_TICK_INTERVAL coalesce. 2026-07-21:
    with the per-sentence design, the visible line only changes when
    a NEW sentence terminator arrives - same sentence, no edit."""
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    # First tick - first complete sentence, goes through.
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="First reasoning fragment."))
    edits_after_first = len(msg.channel.edited)
    # Two rapid ticks inside the window - same sentence, no new
    # terminator, so the rendered line is unchanged → no edit.
    asyncio.run(prog.tick(reasoning_delta=" More after."))
    asyncio.run(prog.tick(reasoning_delta=" And more."))
    assert len(msg.channel.edited) == edits_after_first
    # A new tick that lands a NEW terminator - the latest complete
    # sentence advances, so a new edit fires.
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta=" Brand new sentence here."))
    assert len(msg.channel.edited) > edits_after_first
    assert "Brand new" in msg_obj.content
    asyncio.run(prog.stop())


def test_tick_is_noop_after_stop():
    """Ticks fired after stop() must be silently dropped, not raise."""
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    asyncio.run(prog.start())
    asyncio.run(prog.stop())
    # Stopped - tick should not raise, not edit.
    edits_before = len(msg.channel.edited)
    asyncio.run(prog.tick(reasoning_delta="after stop"))
    assert len(msg.channel.edited) == edits_before


# 2026-07-21: sentence-extraction (last full sentence, terminator regex,
# _format_thinking) is GONE. The progress UI now just shows the last
# _VISIBLE_BUDGET chars of the streaming buffer with the tool name
# prefix. No more "is this a complete sentence?" heuristic, no more
# glued-delta bug, no more "user can't read a half-sentence" debate.
# The user watches the words scroll by in real time.


# ---- fast-tool fix: deferred post + transition_to_final ----


def test_transition_to_final_edits_in_place():
    """The fast-tool happy path: the bot has a reply, transitions
    the progress message to BECOME the reply. No delete, no
    second post, no flicker."""
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    asyncio.run(prog.start())  # posts
    assert len(msg.channel.sent) == 1
    # Simulate a tick that put real content
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="I will check the disk. Looking now."))
    posted = msg.channel.sent[0]
    # transition_to_final: edit in place
    ok = asyncio.run(prog.transition_to_final("Disk has 50GB free."))
    assert ok is True
    # The message was EDITED, not deleted, not re-posted
    assert posted.content == "Disk has 50GB free."
    assert posted not in msg.channel.deleted
    # And it's still the same message (only one in .sent)
    assert len(msg.channel.sent) == 1


def test_transition_to_final_no_post_returns_false():
    """If the progress never posted (deferred window won the race),
    transition_to_final must return False so the caller falls
    through to the normal message.reply() path. Returning True
    would skip the reply and the user would see nothing."""
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    # Fire-and-forget the deferred post; stop() cancels it
    asyncio.run(prog.start_defer())
    asyncio.run(prog.stop())
    # No message was ever posted.
    assert len(msg.channel.sent) == 0
    # transition_to_final returns False; caller must post reply itself.
    ok = asyncio.run(prog.transition_to_final("Hello."))
    assert ok is False


def test_concurrent_progresses_isolated_per_channel():
    """The cross-channel bug under load: two channels each have
    their own progress. The bot has both in its per-channel dict.
    A tool batch in channel A finishing must NOT touch channel B's
    progress. Old single-attribute design had them stepping on each
    other."""
    import tools

    fake_progress_a = SimpleNamespace()
    fake_progress_b = SimpleNamespace()
    sig_a, sig_b = [], []
    fake_progress_a.notify_streaming = lambda: sig_a.append(True)
    fake_progress_b.notify_streaming = lambda: sig_b.append(True)
    bot = SimpleNamespace(
        _current_progress_by_channel={
            "100": fake_progress_a,
            "200": fake_progress_b,
        }
    )

    class _Stub(tools.Tool):
        def get_description(self):
            return ""

        async def execute(self, message, **kwargs):
            return ""

    inst = _Stub(bot)
    msg_a = SimpleNamespace(channel=SimpleNamespace(id=100))
    msg_b = SimpleNamespace(channel=SimpleNamespace(id=200))
    # Tool runs in channel A - should signal ONLY A's progress.
    inst._signal_streaming(msg_a)
    assert sig_a == [True]
    assert sig_b == []
    # Tool runs in channel B - should signal ONLY B's progress.
    sig_a.clear()
    inst._signal_streaming(msg_b)
    assert sig_a == []
    assert sig_b == [True]


def test_streaming_tick_inserts_space_between_glued_deltas():
    """Synthetic SSE chunks exercise the real parser and progress callback."""
    import json
    from providers import _read_sse_response

    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    deltas = ["Hello world", "The cats purr."]
    frames = [
        ("data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": delta}}]}) + "\n\n").encode()
        for delta in deltas
    ]
    frames.extend(
        [
            b'data: {"choices":[{"index":0,"finish_reason":"stop"}]}\n\n',
            b"data: [DONE]\n\n",
        ]
    )

    chunks = AsyncMock()
    chunks.__aiter__.return_value = [part for frame in frames for part in (frame[:len(frame) // 2], frame[len(frame) // 2:])]

    async def drive():
        await prog.start()
        pending = []

        def on_token(token):
            pending.append(
                asyncio.create_task(prog.tick(reasoning_delta=token["content"]))
            )

        response = SimpleNamespace(content=SimpleNamespace(iter_any=Mock(return_value=chunks)))
        result = await _read_sse_response(response, on_token=on_token)
        await asyncio.gather(*pending)
        assert result["choices"][0]["message"]["content"] == "Hello worldThe cats purr."
        assert prog._reasoning_buffer == "Hello world The cats purr."
        assert msg.channel.edited
        assert "Hello world" in msg.channel.edited[0].content
        await prog.stop()

    asyncio.run(drive())


def test_transition_to_final_falls_back_to_a_fresh_post_when_the_edit_fails():
    """A failed in-place edit must not eat the reply.

    The caller skips its first chunk only after the failed edit's fallback
    send has settled inside transition_to_final.
    """

    async def run():
        msg = FakeMessage()
        prog = tool_progress.ToolProgress(msg)
        await prog.start()
        posted = msg.channel.sent[0]

        async def boom(content=None, **kwargs):
            raise RuntimeError("message was deleted")

        posted.edit = boom

        ok = await prog.transition_to_final("Disk has 50GB free.")
        assert ok is True
        assert [m.content for m in msg.channel.sent[1:]] == ["Disk has 50GB free."]

        failed = FakeMessage()
        failed_prog = tool_progress.ToolProgress(failed)
        await failed_prog.start()
        failed.channel.sent[0].edit = boom

        failed.channel.send = AsyncMock(side_effect=RuntimeError("channel send failed"))
        delivered = []
        assert await failed_prog.transition_to_final(
            "Not sent.", on_delivered=delivered.append
        ) is False
        await asyncio.sleep(0)
        assert delivered == []
        assert failed.channel.sent[0] in failed.channel.deleted

    asyncio.run(run())


@pytest.mark.parametrize("blocked_step", ["edit", "fallback"])
def test_cancelled_final_delivery_cleans_progress_without_sending(blocked_step: str) -> None:
    async def run() -> None:
        msg = FakeMessage()
        prog = tool_progress.ToolProgress(msg)
        posted = await msg.channel.send("working on it…")
        prog._posted = posted
        started = asyncio.Event()
        deleted = asyncio.Event()
        delivered = []
        original_delete = posted.delete

        async def tracked_delete():
            await original_delete()
            deleted.set()

        original_edit = posted.edit

        async def blocked_edit(content=None, **kwargs):
            await original_edit(content=content, **kwargs)
            started.set()
            await asyncio.Event().wait()

        async def failed_edit(content=None, **kwargs):
            raise RuntimeError("progress was deleted")

        async def blocked_send(content=None, **kwargs):
            started.set()
            await asyncio.Event().wait()

        posted.delete = tracked_delete
        posted.edit = blocked_edit if blocked_step == "edit" else failed_edit
        if blocked_step == "fallback":
            msg.channel.send = blocked_send
        transition = asyncio.create_task(
            prog.transition_to_final("Answer.", on_delivered=delivered.append)
        )
        await started.wait()
        assert not transition.done()
        transition.cancel()
        with pytest.raises(asyncio.CancelledError):
            await transition
        if blocked_step == "fallback":
            await asyncio.wait_for(deleted.wait(), timeout=1)
            assert msg.channel.deleted == [posted]
        else:
            assert posted.content == "Answer."
            assert msg.channel.deleted == []
        assert delivered == []
        assert msg.channel.sent == [posted]
        await prog.stop()
        assert msg.channel.deleted == ([posted] if blocked_step == "fallback" else [])

    asyncio.run(run())
