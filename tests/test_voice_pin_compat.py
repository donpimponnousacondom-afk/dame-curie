import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.gateway import DiscordVoiceWebSocket
from discord.voice_media import VoiceStream

import bot as bot_module
from bot import DameCurieBot


def _voice_bot(voice_clients):
    bot = SimpleNamespace(
        voice_clients=voice_clients,
        _vc_sinks={},
        _vc_text_channels={},
        _vc_voice_channels={},
    )
    bot._disconnect_all_voice = lambda: DameCurieBot._disconnect_all_voice(bot)
    return bot


def _channel_that_refuses_a_second_connection(bot, connected):
    async def connect(**kwargs):
        if bot.voice_clients:
            raise discord.ClientException("Already connected to a voice channel")
        return connected

    return SimpleNamespace(id=22, connect=connect)


def test_joining_another_server_leaves_the_old_voice_connection_first(monkeypatch):
    monkeypatch.setattr(
        bot_module, "voice_recv", SimpleNamespace(VoiceRecvClient=object)
    )
    voice_clients = []
    old = SimpleNamespace(
        channel=SimpleNamespace(id=11),
        stop_listening=Mock(),
        disconnect=AsyncMock(side_effect=lambda force: voice_clients.remove(old)),
    )
    voice_clients.append(old)
    bot = _voice_bot(voice_clients)
    connected = object()
    channel = _channel_that_refuses_a_second_connection(bot, connected)

    result = asyncio.run(DameCurieBot._vc_connect_channel(bot, channel))

    assert result is connected
    old.stop_listening.assert_called_once_with()
    old.disconnect.assert_awaited_once_with(force=True)
    assert voice_clients == []


def test_first_voice_connection_disconnects_nothing(monkeypatch):
    monkeypatch.setattr(
        bot_module, "voice_recv", SimpleNamespace(VoiceRecvClient=object)
    )
    bot = _voice_bot([])
    bot._disconnect_all_voice = AsyncMock()
    connected = object()
    channel = _channel_that_refuses_a_second_connection(bot, connected)

    result = asyncio.run(DameCurieBot._vc_connect_channel(bot, channel))

    assert result is connected
    bot._disconnect_all_voice.assert_not_awaited()


def test_video_event_with_stream_objects_reaches_the_listener():
    # Import after bot: bot applies the voice_recv shim before this import.
    from discord.ext.voice_recv import gateway as voice_recv_gateway

    stream_payload = {
        "type": "video",
        "rid": "100",
        "quality": 100,
        "active": True,
        "max_bitrate": 2500000,
        "max_framerate": 30,
        "max_resolution": {"type": "fixed", "width": 1280, "height": 720},
        "ssrc": 41,
        "rtx_ssrc": 42,
    }
    member = SimpleNamespace(id=5)
    guild = SimpleNamespace(get_member=lambda uid: member if uid == 5 else None)
    vc = SimpleNamespace(
        guild=guild,
        channel=SimpleNamespace(guild=guild),
        _add_ssrc=Mock(),
        dispatch=Mock(),
    )
    ws = SimpleNamespace(
        READY=DiscordVoiceWebSocket.READY,
        SESSION_DESCRIPTION=DiscordVoiceWebSocket.SESSION_DESCRIPTION,
        SPEAKING=DiscordVoiceWebSocket.SPEAKING,
        _connection=SimpleNamespace(voice_client=vc),
    )
    message = {
        "op": voice_recv_gateway.VIDEO,
        "d": {
            "user_id": "5",
            "audio_ssrc": 40,
            "video_ssrc": 41,
            "streams": [VoiceStream.from_dict(dict(stream_payload))],
        },
    }

    asyncio.run(voice_recv_gateway.hook(ws, message))

    vc._add_ssrc.assert_called_once_with(5, 40)
    event, who, streams = vc.dispatch.call_args.args
    assert (event, who) == ("voice_member_video", member)
    assert [(s.rid, s.ssrc, s.rtx_ssrc, s.max_framerate) for s in streams.streams] == [
        ("100", 41, 42, 30)
    ]


def test_a_failed_disconnect_stops_the_join_with_its_cause(monkeypatch):
    monkeypatch.setattr(
        bot_module, "voice_recv", SimpleNamespace(VoiceRecvClient=object)
    )
    old = SimpleNamespace(
        channel=SimpleNamespace(id=11),
        stop_listening=Mock(),
        disconnect=AsyncMock(side_effect=RuntimeError("voice server gone")),
    )
    bot = _voice_bot([old])
    channel = SimpleNamespace(id=22, connect=AsyncMock())

    with pytest.raises(RuntimeError, match="voice server gone"):
        asyncio.run(DameCurieBot._vc_connect_channel(bot, channel))

    channel.connect.assert_not_awaited()


def test_a_cancel_during_the_disconnect_wait_stops_the_join(monkeypatch):
    monkeypatch.setattr(
        bot_module, "voice_recv", SimpleNamespace(VoiceRecvClient=object)
    )
    voice_clients = []
    waiting = asyncio.Event()

    async def disconnect_that_swallows_a_cancel(force):
        # Like discord.py-self VoiceConnectionState.disconnect(wait=True).
        waiting.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            pass
        voice_clients.remove(old)

    old = SimpleNamespace(
        channel=SimpleNamespace(id=11),
        stop_listening=Mock(),
        disconnect=disconnect_that_swallows_a_cancel,
    )
    voice_clients.append(old)
    bot = _voice_bot(voice_clients)
    channel = SimpleNamespace(id=22, connect=AsyncMock())

    async def run():
        join = asyncio.create_task(DameCurieBot._vc_connect_channel(bot, channel))
        await waiting.wait()
        join.cancel()
        with pytest.raises(asyncio.CancelledError):
            await join

    asyncio.run(run())

    channel.connect.assert_not_awaited()
