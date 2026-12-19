"""`,solo` - lock one server to one channel.

The promise is narrow and absolute: in a soloed server Curie answers in the
chosen channel and nowhere else, and he does not start anything on his own
there. Other servers must be untouched - which is the whole reason this is a
per-guild map instead of the global allowed_channels list.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from autonomy import AutonomyEngine
from bot import DameCurieBot
from control_defaults import DEFAULT_CONTROL
from response_observability import harness_block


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
        config=SimpleNamespace(DATA_DIR=str(tmp_path), DAME_CURIE_PROMPTS_DIR=""),
        _is_admin=lambda _uid: True,
        _ai_concurrency=2,
        _sync_audio_input_flags=Mock(),
        _conversation_watch_enabled=lambda: True,
        command_prefix="!",
    )
    b._solo_channel_for = DameCurieBot._solo_channel_for.__get__(b)
    b._solo_blocks = DameCurieBot._solo_blocks.__get__(b)
    b._load_control = DameCurieBot._load_control.__get__(b)
    b._update_control = DameCurieBot._update_control.__get__(b)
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


def test_unlocking_keeps_a_server_that_an_admin_blocked_by_hand(bot, tmp_path):
    (tmp_path / "bot_control.json").write_text('{"autonomy_blocked_servers": ["1"]}')
    m = _msg(channel_id="100")
    run(bot._handle_solo_command(m, None))
    run(bot._handle_solo_command(m, "off"))
    assert bot._control["autonomy_blocked_servers"] == ["1"]


def test_solo_changes_only_its_own_keys_in_the_file(bot, tmp_path):
    """The file can be newer than the copy in memory, and it holds no defaults."""
    path = tmp_path / "bot_control.json"
    path.write_text('{"footer_format": "from the file", "base_personality": "kept"}')
    bot._control["footer_format"] = "old, from memory"
    run(bot._handle_solo_command(_msg(channel_id="100"), None))
    assert json.loads(path.read_text()) == {
        "footer_format": "from the file",
        "base_personality": "kept",
        "guild_solo_channel": {"1": "100"},
        "autonomy_blocked_servers": ["1"],
        "guild_solo_autonomy_added": ["1"],
    }


def test_solo_does_not_replace_a_corrupt_file(bot, tmp_path):
    path = tmp_path / "bot_control.json"
    path.write_text("{broken")
    message = _msg(channel_id="100")
    with pytest.raises(ValueError):
        run(bot._handle_solo_command(message, None))
    assert path.read_text() == "{broken"
    message.channel.send.assert_not_awaited()


def _autonomy(bot, args):
    message = _msg()
    run(DameCurieBot._handle_autonomy_command(bot, message, args))
    return message


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("on", {"autonomy_enabled": True}),
        ("off", {"autonomy_enabled": False}),
        ("interval 90", {"autonomy_interval_seconds": 90}),
        ("blacklist server 5", {"autonomy_blocked_servers": ["5"]}),
        ("unblacklist channel 9", {"autonomy_blocked_channels": []}),
    ],
)
def test_an_autonomy_command_changes_only_its_own_key_in_the_file(bot, tmp_path, args, expected):
    path = tmp_path / "bot_control.json"
    path.write_text('{"footer_format": "kept"}')
    _autonomy(bot, args)
    assert json.loads(path.read_text()) == {"footer_format": "kept", **expected}


def test_a_bad_autonomy_interval_is_refused(bot, tmp_path):
    message = _autonomy(bot, "interval banana")
    assert _last(message) == harness_block("Invalid number.")
    assert not (tmp_path / "bot_control.json").exists()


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


@pytest.mark.parametrize("command", ["!solo", "!autonomy off", "!footer off"])
def test_invalid_audio_list_cannot_confirm_or_persist_a_control_change(
    bot: SimpleNamespace, tmp_path: Path, command: str,
) -> None:
    """A rejected control command must not take effect later when the list is fixed."""
    bot._handle_autonomy_command = DameCurieBot._handle_autonomy_command.__get__(bot)
    bot._handle_footer_command = DameCurieBot._handle_footer_command.__get__(bot)
    bot._control["autonomy_enabled"] = True
    path = tmp_path / "bot_control.json"
    initial = json.dumps({**bot._control, "audio_input_disabled_models": "vision"})
    path.write_text(initial)
    message = _msg(content=command)
    message.channel.send = AsyncMock()
    run(DameCurieBot._handle_command(bot, message))
    message.channel.send.assert_awaited_once()
    assert _last(message) == harness_block(
        "Control change failed. audio_input_disabled_models must be a list of exact model IDs."
    )
    assert path.read_text() == initial
    assert bot._control["guild_solo_channel"] == {}
    assert bot._control["autonomy_enabled"] is True
