"""Typing shows for the whole pinged turn, then again around the send."""

import asyncio
from types import SimpleNamespace

from bot import DameCurieBot


class FakeTyping:
    def __init__(self, log):
        self.log = log

    async def __aenter__(self):
        self.log.append("enter")
        return self

    async def __aexit__(self, *args):
        self.log.append("exit")
        return False


class FakeChannel:
    def __init__(self):
        self.log = []
        self.sent = []

    def typing(self):
        return FakeTyping(self.log)

    async def send(self, text):
        self.sent.append(text)


def _bot(*, typing=True):
    bot = SimpleNamespace(
        _control={"typing_indicator": typing},
        user=SimpleNamespace(id=1382894657624866889),
    )
    bot._directly_addressed = DameCurieBot._directly_addressed.__get__(bot)
    bot._should_show_live_typing = DameCurieBot._should_show_live_typing.__get__(bot)
    bot._enter_live_typing = DameCurieBot._enter_live_typing.__get__(bot)
    bot._exit_live_typing = DameCurieBot._exit_live_typing.__get__(bot)
    bot._reply_typing = DameCurieBot._reply_typing.__get__(bot)
    return bot


def test_ping_shows_live_typing_for_the_whole_turn():
    bot = _bot(typing=True)
    channel = FakeChannel()
    bot.user = SimpleNamespace(id=1)
    msg = SimpleNamespace(
        channel=channel,
        mentions=[bot.user],
        suppress_typing=False,
        guild=None,
        reference=None,
    )

    async def run():
        assert DameCurieBot._should_show_live_typing(bot, msg) is True
        cm = await DameCurieBot._enter_live_typing(bot, msg)
        assert channel.log == ["enter"]
        await DameCurieBot._exit_live_typing(bot, cm)
        assert channel.log == ["enter", "exit"]

    asyncio.run(run())


def test_unpinged_or_suppressed_turn_does_not_start_live_typing():
    bot = _bot(typing=True)
    channel = FakeChannel()
    quiet = SimpleNamespace(
        channel=channel,
        mentions=[],
        suppress_typing=False,
        guild=None,
        reference=None,
    )
    suppressed = SimpleNamespace(
        channel=channel,
        mentions=[bot.user],
        suppress_typing=True,
        guild=None,
        reference=None,
    )

    async def run():
        assert DameCurieBot._should_show_live_typing(bot, quiet) is False
        assert await DameCurieBot._enter_live_typing(bot, quiet) is None
        assert channel.log == []
        assert DameCurieBot._should_show_live_typing(bot, suppressed) is False
        assert await DameCurieBot._enter_live_typing(bot, suppressed) is None
        assert channel.log == []

    asyncio.run(run())


def test_no_typing_while_thinking_helper_is_send_gated():
    bot = _bot(typing=True)
    channel = FakeChannel()

    async def run():
        async with bot._reply_typing(channel):
            assert channel.log == ["enter"]
        assert channel.log == ["enter", "exit"]

        quiet = _bot(typing=False)
        silent = FakeChannel()
        async with quiet._reply_typing(silent):
            pass
        assert silent.log == []

    asyncio.run(run())
