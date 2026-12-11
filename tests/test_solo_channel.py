"""`,solo` - lock one server to one channel.

The promise is narrow and absolute: in a soloed server Curie answers in the
chosen channel and nowhere else, and he does not start anything on his own
there. Other servers must be untouched - which is the whole reason this is a
per-guild map instead of the global allowed_channels list.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from autonomy import AutonomyEngine
from bot import DameCurieBot
from control_defaults import DEFAULT_CONTROL


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def bot(tmp_path):
    control = {
        "guild_solo_channel": {},
        "autonomy_blocked_servers": [],
        "guild_solo_autonomy_added": [],
    }
    b = SimpleNamespace(
        _control=control,
        config=SimpleNamespace(DATA_DIR=str(tmp_path)),
        _is_admin=lambda _uid: True,
        command_prefix="!",
    )
    b._solo_channel_for = DameCurieBot._solo_channel_for.__get__(b)
    b._solo_blocks = DameCurieBot._solo_blocks.__get__(b)
    b._save_solo = DameCurieBot._save_solo.__get__(b)
    b._handle_solo_command = DameCurieBot._handle_solo_command.__get__(b)
    return b


def _msg(channel_id="100", guild_id="1", guild_name="Test", content=""):
    sent = []
    guild = (
        SimpleNamespace(id=guild_id, name=guild_name, get_channel=lambda cid: object())
        if guild_id
        else None
    )
    return SimpleNamespace(
        content=content,
        guild=guild,
        channel=SimpleNamespace(id=channel_id, send=AsyncMock(side_effect=lambda t: sent.append(t))),
        author=SimpleNamespace(id=7, display_name="admin"),
        _sent=sent,
    )


def _last(message):
    return message.channel.send.await_args[0][0]


def test_a_corrupt_map_does_not_block_anything(bot):
    for junk in ("nonsense", [], None, 5):
        bot._control["guild_solo_channel"] = junk
        assert bot._solo_blocks(_msg(channel_id="101")) is False


def test_solo_refuses_a_channel_from_another_server(bot):
    m = _msg(channel_id="100")
    m.guild.get_channel = lambda cid: None
    run(bot._handle_solo_command(m, "<#999888777666>"))
    assert bot._control["guild_solo_channel"] == {}
    assert "isn't in this server" in _last(m)


def test_solo_rejects_nonsense_with_usage(bot):
    m = _msg()
    run(bot._handle_solo_command(m, "the general one"))
    assert bot._control["guild_solo_channel"] == {}
    assert "Usage:" in _last(m)


def test_solo_off_when_not_locked_says_so(bot):
    m = _msg()
    run(bot._handle_solo_command(m, "off"))
    assert "Wasn't locked" in _last(m)


def test_status_reports_both_states(bot):
    m = _msg(channel_id="100")
    run(bot._handle_solo_command(m, "status"))
    assert "Not locked" in _last(m)
    run(bot._handle_solo_command(m, None))
    run(bot._handle_solo_command(m, "status"))
    assert "<#100>" in _last(m)


def test_solo_outside_a_server_is_refused(bot):
    m = _msg(guild_id=None)
    run(bot._handle_solo_command(m, None))
    assert "only makes sense in a server" in _last(m)


# ── autonomy ──────────────────────────────────────────────────────────────
def test_locking_a_server_stops_autonomy_there(bot):
    run(bot._handle_solo_command(_msg(channel_id="100"), None))
    assert bot._control["autonomy_blocked_servers"] == ["1"]


def test_unlocking_gives_autonomy_back(bot):
    m = _msg(channel_id="100")
    run(bot._handle_solo_command(m, None))
    run(bot._handle_solo_command(m, "off"))
    assert bot._control["autonomy_blocked_servers"] == []


def _engine(control, channel_guild_id="1"):
    engine = object.__new__(AutonomyEngine)
    engine.bot = SimpleNamespace(
        _control=control,
        get_channel=lambda cid: SimpleNamespace(
            guild=SimpleNamespace(id=channel_guild_id)
        ),
    )
    return engine


def test_autonomy_obeys_the_lock_even_without_the_blacklist(bot):
    """Belt and braces: the lock holds if the two settings drift apart."""
    control = dict(DEFAULT_CONTROL)
    control["guild_solo_channel"] = {"1": "100"}
    control["autonomy_blocked_servers"] = []  # someone cleared it by hand
    engine = _engine(control)
    assert engine._channel_allowed("101") is False
    assert engine._channel_allowed("100") is True
