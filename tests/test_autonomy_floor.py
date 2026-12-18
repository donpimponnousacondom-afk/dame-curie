"""Turn-taking rules: does Curie hold the floor in this room right now.

The unit tests below drive `read_floor` directly with synthetic message
windows - no Discord, no bot - because the rules are the part worth pinning
down. The engine tests at the bottom check the other half: that a closed
verdict actually stops a send.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from autonomy import AutonomyEngine
from autonomy_social import (
    FLOOR_ADDRESSED,
    FLOOR_BUSY,
    FLOOR_COOLDOWN,
    FLOOR_HANDLED,
    FLOOR_HOLDING,
    FLOOR_IDLE,
    FLOOR_REPLYING,
    FLOOR_TYPING,
    FloorMessage,
    FloorSettings,
    floor_message_from_discord,
    read_floor,
    summarize_floor,
)

NOW = datetime(2026, 8, 21, 12, 0, 0, tzinfo=timezone.utc)
BOT = SimpleNamespace(id=42)


def _msg(seconds_ago, *, author="user1", is_self=False, addresses=False, is_bot=False):
    return FloorMessage(
        created_at=NOW - timedelta(seconds=seconds_ago),
        is_self=is_self,
        is_bot=is_bot or is_self,
        addresses_self=addresses,
        author_id="42" if is_self else author,
    )


def _read(messages, **kwargs):
    kwargs.setdefault("now", NOW)
    return read_floor("100", messages, **kwargs)


# --- the states -----------------------------------------------------------


def test_replying_beats_everything():
    # Even a room where somebody is plainly waiting stays closed while the
    # main reply path is mid-generation - that reply IS the answer.
    verdict = _read([_msg(5, addresses=True)], is_replying=True)
    assert verdict.state == FLOOR_REPLYING
    assert verdict.may_speak is False


def test_hold_releases_once_the_room_has_moved_on():
    # Spoke into silence an hour ago. Nobody answered, nobody is talking.
    # Starting something fresh is fair at that point.
    verdict = _read([_msg(3700, is_self=True)])
    assert verdict.state == FLOOR_IDLE
    assert verdict.may_speak is True


def test_ping_answered_by_the_live_path_is_handled():
    # Human pinged 60s ago; the normal on_message reply went out 30s ago but
    # hasn't landed in the history window yet. Autonomy must not answer twice.
    ping_ts = (NOW - timedelta(seconds=60)).timestamp()
    reply_ts = (NOW - timedelta(seconds=30)).timestamp()
    verdict = _read(
        [_msg(60, author="user1", addresses=True)],
        last_bot_reply_ts=reply_ts,
    )
    assert verdict.state == FLOOR_HANDLED
    assert verdict.may_speak is False
    assert reply_ts > ping_ts  # sanity on the fixture itself


def test_cooldown_blocks_an_unprompted_restart():
    # Autonomy posted 30s ago; someone else has since said something not
    # aimed at him. The 5-minute autonomy window is still open.
    verdict = _read(
        [_msg(30, is_self=True), _msg(10, author="user1")],
        last_autonomy_ts=(NOW - timedelta(seconds=30)).timestamp(),
    )
    assert verdict.state == FLOOR_COOLDOWN
    assert verdict.may_speak is False


def test_busy_when_two_people_are_mid_exchange():
    verdict = _read(
        [_msg(30, author="a"), _msg(20, author="b"), _msg(5, author="a")]
    )
    assert verdict.state == FLOOR_BUSY
    assert verdict.may_speak is False


# --- settings -------------------------------------------------------------


def test_garbage_control_values_fall_back_to_defaults():
    settings = FloorSettings.from_control({"autonomy_floor_cooldown_seconds": "nope"})
    assert settings.cooldown_seconds == FloorSettings.cooldown_seconds
    assert FloorSettings.from_control(None).idle_after_seconds > 0


# --- discord adapter ------------------------------------------------------


def test_adapter_detects_mention_reply_and_self():
    ts = NOW - timedelta(seconds=5)
    mention = SimpleNamespace(
        author=SimpleNamespace(id=7, bot=False),
        mentions=[SimpleNamespace(id=42)],
        created_at=ts,
    )
    assert floor_message_from_discord(mention, bot_user=BOT).addresses_self is True

    plain = SimpleNamespace(
        author=SimpleNamespace(id=7, bot=False), mentions=[], created_at=ts
    )
    assert floor_message_from_discord(plain, bot_user=BOT).addresses_self is False

    everyone = SimpleNamespace(
        author=SimpleNamespace(id=7, bot=False),
        mentions=[],
        mention_everyone=True,
        role_mentions=["mods"],
        created_at=ts,
    )
    assert floor_message_from_discord(everyone, bot_user=BOT).addresses_self is False

    replied = floor_message_from_discord(
        plain, bot_user=BOT, reply=SimpleNamespace(author=SimpleNamespace(id=42))
    )
    assert replied.addresses_self is True

    own = SimpleNamespace(
        author=SimpleNamespace(id=42, bot=True), mentions=[], created_at=ts
    )
    assert floor_message_from_discord(own, bot_user=BOT).is_self is True


# --- rendering ------------------------------------------------------------


def test_summarize_floor_is_loggable():
    assert "floor:" in summarize_floor([_read([_msg(60, is_self=True)])])
    assert "no rooms read" in summarize_floor([])


# --- engine gate ----------------------------------------------------------


class _Channel:
    """Minimal channel that records sends and serves a history window."""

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


def _gate_bot(tmp_path, channel, *, replying=(), last_reply=None, control=None):
    return SimpleNamespace(
        config=SimpleNamespace(DATA_DIR=str(tmp_path)),
        _auto_channels={"100"},
        _control=control if control is not None else {},
        tools={},
        user=SimpleNamespace(id=42, display_name="Curie", name="Curie"),
        get_channel=lambda cid: channel if cid == 100 else None,
        fetch_channel=None,
        is_closed=lambda: False,
        _replying_channels=set(replying),
        _last_bot_reply=dict(last_reply or {}),
        rem_log=None,
        memory=None,
    )


def test_execute_allows_a_post_when_the_room_is_his(tmp_path):
    channel = _Channel(
        history=[_hist(20, author_id=7, mentions=[42]), _hist(600, author_id=7)]
    )
    engine = AutonomyEngine(_gate_bot(tmp_path, channel))

    results = asyncio.run(
        engine.execute(
            [{"kind": "post_channel", "target_channel_id": "100", "content": "on it"}]
        )
    )

    assert results[0]["result"] == "success"
    assert channel.sent == ["on it"]


def test_non_speaking_actions_are_never_gated(tmp_path):
    """Freedom is the point: only speech is timed, everything else runs."""
    channel = _Channel(history=[_hist(5, author_id=42, bot=True)])
    engine = AutonomyEngine(
        _gate_bot(tmp_path, channel, replying={"100"})
    )

    results = asyncio.run(
        engine.execute([{"kind": "create_goal", "description": "learn webgpu"}])
    )

    assert results[0]["result"] == "success"


def test_send_dm_to_someone_new_is_not_gated(tmp_path):
    # No prior DM channel means no conversation to interrupt.
    channel = _Channel()
    engine = AutonomyEngine(_gate_bot(tmp_path, channel))
    engine._dm_channel_by_user = {}

    results = asyncio.run(
        engine.execute(
            [{"kind": "send_dm", "target_user_id": "7", "content": "hey"}]
        )
    )

    # Fails on user lookup (no get_user on the fake bot), but crucially it was
    # not short-circuited by the floor gate.
    assert "not your turn" not in str(results[0].get("content_summary", ""))


# --- gather_context integration -------------------------------------------


class _CtxStore:
    async def load_goals(self):
        return []

    async def load_state(self):
        return {}

    async def load_log(self):
        return []


class _CtxRemLog:
    async def drain_slice(self, since):
        return []


def _ctx_bot(tmp_path, channel, *, replying=(), private_channels=()):
    bot = SimpleNamespace(
        config=SimpleNamespace(DATA_DIR=str(tmp_path)),
        _auto_channels={str(channel.id)},
        _control={"bot_enabled": True, "autonomy_reflect_enabled": False},
        tools={},
        user=SimpleNamespace(id=42, display_name="Curie", name="Curie"),
        guilds=[SimpleNamespace(id=1, text_channels=[channel], me=SimpleNamespace())],
        private_channels=list(private_channels),
        rem_log=_CtxRemLog(),
        memory=None,
        get_channel=lambda cid: channel if cid == channel.id else None,
        fetch_channel=None,
        _replying_channels=set(replying),
        _last_bot_reply={},
    )
    channel.permissions_for = lambda _me: SimpleNamespace(send_messages=True)
    return bot


class _CtxChannel:
    """A channel whose history() is an async generator, as gather_context expects."""

    name = "general"
    topic = ""

    def __init__(self, cid=100, messages=()):
        self.id = cid
        self._messages = list(messages)

    async def history(self, limit=12):
        for msg in self._messages[:limit]:
            yield msg


def _ctx_msg(mid, seconds_ago, *, author_id, bot=False, mentions=(), content="hi"):
    return SimpleNamespace(
        id=mid,
        content=content,
        created_at=datetime.now(timezone.utc) - timedelta(seconds=seconds_ago),
        author=SimpleNamespace(
            id=author_id, display_name="Alice", name="alice", bot=bot
        ),
        mentions=[SimpleNamespace(id=m, display_name="Curie", name="max") for m in mentions],
        reference=None,
        attachments=[],
        embeds=[],
    )


def test_planner_sees_the_cause_when_shared_notes_cannot_be_loaded(tmp_path: Path) -> None:
    """The planner must know when the absence of shared facts is a read error."""
    bot = _ctx_bot(tmp_path, _CtxChannel())
    bot.memory = SimpleNamespace(
        get_relevant_shared_context=AsyncMock(side_effect=ValueError("shared fact 73 metadata: invalid JSON")),
    )
    engine = AutonomyEngine(bot)
    engine.store = _CtxStore()
    context = asyncio.run(engine.gather_context())
    assert "ValueError: shared fact 73 metadata: invalid JSON" in context


def test_gather_context_renders_the_floor_read(tmp_path):
    channel = _CtxChannel(messages=[_ctx_msg(555, 30, author_id=7, mentions=[42])])
    engine = AutonomyEngine(_ctx_bot(tmp_path, channel))
    engine.store = _CtxStore()

    context = asyncio.run(engine.gather_context())

    assert "=== CONVERSATION FLOOR" in context
    assert "YOUR TURN" in context
    assert FLOOR_ADDRESSED in context
    # The read is cached for the execute-time gate to fall back on.
    assert engine._floor_verdicts["100"].state == FLOOR_ADDRESSED


def test_gather_context_marks_a_room_he_holds_as_closed(tmp_path):
    channel = _CtxChannel(messages=[_ctx_msg(555, 30, author_id=42, bot=True)])
    engine = AutonomyEngine(_ctx_bot(tmp_path, channel))
    engine.store = _CtxStore()

    context = asyncio.run(engine.gather_context())

    assert "NOT YOUR TURN" in context
    assert FLOOR_HOLDING in context
    assert engine._floor_verdicts["100"].may_speak is False


def test_gather_context_maps_dm_recipients_for_the_dm_gate(tmp_path):
    dm = _CtxChannel(cid=500, messages=[_ctx_msg(900, 30, author_id=7)])
    dm.recipient = SimpleNamespace(id=7, display_name="Alice", name="alice", bot=False)
    channel = _CtxChannel(messages=[_ctx_msg(555, 30, author_id=7)])
    engine = AutonomyEngine(_ctx_bot(tmp_path, channel, private_channels=[dm]))
    engine.store = _CtxStore()

    asyncio.run(engine.gather_context())

    assert engine._dm_channel_by_user["7"] == "500"
    # Inbound DMs count as addressed even with no mention in them.
    assert engine._floor_verdicts["500"].state == FLOOR_ADDRESSED


def test_gate_allows_an_unseen_quiet_channel(tmp_path):
    engine = AutonomyEngine(_gate_bot(tmp_path, _Channel(cid=999)))
    assert asyncio.run(engine._floor_gate("999")).may_speak is True


def test_recent_live_reply_blocks_even_with_an_empty_history_window(tmp_path):
    engine = AutonomyEngine(
        _gate_bot(
            tmp_path,
            _Channel(cid=999),
            last_reply={"999": (datetime.now(timezone.utc) - timedelta(seconds=10)).timestamp()},
        )
    )
    verdict = asyncio.run(engine._floor_gate("999"))
    assert verdict.state == FLOOR_COOLDOWN
    assert verdict.may_speak is False


class _CtxDM(discord.DMChannel):
    """A real DMChannel by type - isinstance is what classification keys on -
    with a test-friendly history(). Subclassing (rather than patching the
    label) is the point: it pins the branch production actually takes."""

    def __init__(self, cid, recipient, messages=()):
        self.id = cid
        self.recipient = recipient
        self._messages = list(messages)

    async def history(self, limit=12):
        for msg in self._messages[:limit]:
            yield msg


def test_dm_labels_omit_the_channel_snowflake(tmp_path):
    """send_dm targets a user id - a DM channel id in the prompt is only misusable.

    And a DM must never render as a channel: it gets a D-handle, so no number
    the planner types into target_channel_id can ever land here.
    """
    dm_cid = "1452530107255095459"
    recipient = SimpleNamespace(
        id=1416565530504200254, display_name="Eliel", name="eliel", bot=False
    )
    dm = _CtxDM(int(dm_cid), recipient, [_ctx_msg(900, 30, author_id=7)])
    channel = _CtxChannel(messages=[_ctx_msg(555, 30, author_id=7)])
    engine = AutonomyEngine(_ctx_bot(tmp_path, channel, private_channels=[dm]))
    engine.store = _CtxStore()

    context = asyncio.run(engine.gather_context())
    floor = context.split("=== CONVERSATION FLOOR")[1].split("\n\n=== ")[0]

    # The recipient's user id survives (send_dm needs it); the channel id does not.
    assert "Eliel(1416565530504200254)" in floor
    assert dm_cid not in floor
    # It is named as a DM, with the action that reaches it - never as channel=N.
    assert "dm=D1" in floor
    assert "send_dm target_user_id=1416565530504200254" in floor
    assert "channel=D1" not in floor


def test_execute_drops_a_post_while_someone_is_typing(tmp_path):
    channel = _Channel(history=[_hist(20, author_id=7)])
    bot = _gate_bot(tmp_path, channel)
    bot._typing_in_channel = lambda cid: (
        [{"id": "7", "name": "Alice"}] if str(cid) == "100" else []
    )
    engine = AutonomyEngine(bot)

    results = asyncio.run(
        engine.execute(
            [{"kind": "post_channel", "target_channel_id": "100", "content": "hey"}]
        )
    )

    assert results[0]["result"] == "skipped"
    assert FLOOR_TYPING in results[0]["content_summary"]
    assert channel.sent == []


def test_gather_context_lists_who_is_typing(tmp_path):
    channel = _CtxChannel(messages=[_ctx_msg(555, 30, author_id=7)])
    bot = _ctx_bot(tmp_path, channel)
    bot._typing_in_channel = lambda cid: (
        [{"id": "7", "name": "Alice"}] if str(cid) == "100" else []
    )
    bot._typing_channel_ids = lambda: ["100"]
    engine = AutonomyEngine(bot)
    engine.store = _CtxStore()

    context = asyncio.run(engine.gather_context())

    assert "=== PEOPLE TYPING ===" in context
    assert "Alice(7)" in context
    assert "typing" in context
    assert engine._floor_verdicts["100"].state == FLOOR_TYPING
    assert engine._floor_verdicts["100"].may_speak is False
    assert "NOT YOUR TURN" in context
