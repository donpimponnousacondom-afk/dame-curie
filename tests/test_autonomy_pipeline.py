"""The four-stage tick: observe -> plan -> policy gate -> execute.

The stages always existed; only two of them had names. The gate was a block
of `continue` statements in the middle of `execute`, which meant a denied
action and a failed action produced the same shape of result and nothing
could report "the plan was fine, policy stopped it". These tests pin the gate
as its own stage - decisions without side effects, denials that carry a
reason - and pin that pulling it out did not change what actually runs.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from autonomy import AutonomyEngine, Observation
from context_tokens import token_count


class _Channel:
    guild = SimpleNamespace(id=9)

    def __init__(self, cid=100, history=()):
        self.id = cid
        self.sent = []
        self._history = list(history)

    async def send(self, content, **kwargs):
        self.sent.append(content)
        return SimpleNamespace(id=777, created_at=datetime.now(timezone.utc))

    def history(self, limit=10):
        items = self._history[:limit]

        async def _gen():
            for item in items:
                yield item

        return _gen()


def _hist(seconds_ago, *, author_id, bot=False, mentions=()):
    return SimpleNamespace(
        id=1000 + int(seconds_ago),
        author=SimpleNamespace(id=author_id, bot=bot),
        mentions=[SimpleNamespace(id=m) for m in mentions],
        created_at=datetime.now(timezone.utc) - timedelta(seconds=seconds_ago),
    )


def _engine(tmp_path, channel, control=None, tools=None):
    bot = SimpleNamespace(
        config=SimpleNamespace(DATA_DIR=str(tmp_path)),
        _auto_channels={"100"},
        _control=control if control is not None else {},
        tools=tools or {},
        user=SimpleNamespace(id=42, display_name="Curie", name="Curie"),
        get_channel=lambda cid: channel if cid == 100 else None,
        fetch_channel=None,
        is_closed=lambda: False,
        _replying_channels=set(),
        _last_bot_reply={},
        rem_log=None,
        memory=None,
    )
    return AutonomyEngine(bot)


def _open_room():
    """A room where it is genuinely his turn."""
    return _Channel(history=[_hist(20, author_id=7, mentions=[42]), _hist(600, author_id=7)])


# ─── the gate decides without doing ──────────────────────────────────────


def test_the_gate_denies_the_second_post_to_one_room(tmp_path):
    engine = _engine(tmp_path, _open_room())
    verdicts = asyncio.run(
        engine.policy_gate(
            [
                {"kind": "post_channel", "target_channel_id": "100", "content": "one"},
                {"kind": "post_channel", "target_channel_id": "100", "content": "two"},
            ]
        )
    )
    assert [v.code for v in verdicts] == ["ok", "duplicate_post"]


def test_the_gate_denies_a_tool_autonomy_is_not_allowed(tmp_path):
    engine = _engine(tmp_path, _open_room(), control={"disabled_tools": ["shell"]})
    verdicts = asyncio.run(
        engine.policy_gate([{"kind": "run_tool", "tool_name": "shell", "tool_args": {}}])
    )
    assert verdicts[0].allowed is False
    assert verdicts[0].code == "tool_blocked"
    assert "shell" in verdicts[0].reason


# ─── execute honours the gate ────────────────────────────────────────────


def test_execute_still_gates_for_every_caller_that_wants_one_call(tmp_path):
    channel = _Channel(history=[_hist(60, author_id=42, bot=True)])
    engine = _engine(tmp_path, channel)
    results = asyncio.run(
        engine.execute(
            [{"kind": "post_channel", "target_channel_id": "100", "content": "hi"}]
        )
    )
    assert results[0]["result"] == "skipped"
    assert channel.sent == []


# ─── observation ─────────────────────────────────────────────────────────


def test_observe_reports_what_it_read(tmp_path):
    engine = _engine(tmp_path, _open_room())

    async def _fake_gather():
        return "the world, as it is"

    engine.gather_context = _fake_gather
    observation = asyncio.run(engine.observe())
    assert isinstance(observation, Observation)
    assert observation.context == "the world, as it is"
    assert observation.tokens == token_count("the world, as it is")
    assert observation.duration >= 0


# ─── sleep ───────────────────────────────────────────────────────────────


def test_a_sleeping_bot_does_not_post_unprompted(tmp_path):
    """He tells people he is asleep, then posts anyway - he did, until now.

    The live reply path refuses to answer while a sleep window is open and
    says "the dame is sleeping, back in Xm". Nothing checked that here, so the tick
    would post into a channel or DM someone while that notice was still
    standing.
    """
    channel = _open_room()
    engine = _engine(tmp_path, channel)
    engine.bot._is_sleeping = lambda: (True, 600)

    verdicts = asyncio.run(
        engine.policy_gate(
            [{"kind": "post_channel", "target_channel_id": "100", "content": "hi"}]
        )
    )

    assert verdicts[0].allowed is False
    assert verdicts[0].code == "asleep"
    assert channel.sent == []


def test_sleep_disabled_means_no_autonomy_pause(tmp_path):
    # An operator who turned the feature off should not get a silent pause
    # from a stale window.
    engine = _engine(tmp_path, _open_room(), control={"enable_sleep": False})
    engine.bot._is_sleeping = lambda: (True, 600)
    verdicts = asyncio.run(
        engine.policy_gate(
            [{"kind": "post_channel", "target_channel_id": "100", "content": "hi"}]
        )
    )
    assert verdicts[0].allowed is True


def test_a_bot_that_cannot_report_sleep_is_treated_as_awake(tmp_path):
    engine = _engine(tmp_path, _open_room())

    def _boom():
        raise RuntimeError("no loop")

    engine.bot._is_sleeping = _boom
    verdicts = asyncio.run(
        engine.policy_gate(
            [{"kind": "post_channel", "target_channel_id": "100", "content": "hi"}]
        )
    )
    assert verdicts[0].allowed is True
