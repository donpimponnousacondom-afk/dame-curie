import asyncio
from types import SimpleNamespace

import pytest

from bot_tools import (
    SendMessageTool,
    resolve_send_reply_target,
    score_reply_candidate,
)


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(text)


class FakeMessage:
    def __init__(self):
        self.channel = FakeChannel()
        self.replies = []

    async def reply(self, text):
        self.replies.append(text)


@pytest.mark.parametrize(
    ("hint", "author", "content", "expected"),
    [
        ("nah", "", "nah", 100),
        ("nah", "", "banana", 0),
        ("alice", "Alice", "", 75),
        ("what?", "", "what?", 100),
        ("nah", "", "[at 2026-10-02 12:34:56 UTC] nah", 100),
        ("nah", "", "[2026-10-02 12:34:56 UTC] nah", 100),
        ("what?", "", "[at 2026-10-02 12:34:56 CEST] what?", 100),
        ("what?", "", "[2026-10-02 12:34:56 CEST] what?", 100),
        ("what?", "", "[at 2026-10-02 12:34:56 +0530] what?", 100),
        ("what?", "", "[2026-10-02 12:34:56 UTC+05:30] what?", 100),
        ("[note] what?", "", "[note] what?", 100),
        ("[at dinner] what?", "", "[at dinner] what?", 100),
        ("[2026-10-02] what?", "", "[2026-10-02] what?", 100),
        (
            "[2026-13-02 12:34:56 UTC] what?",
            "",
            "[2026-13-02 12:34:56 UTC] what?",
            100,
        ),
        (
            "[at 2026-10-02 25:34:56 UTC] what?",
            "",
            "[at 2026-10-02 25:34:56 UTC] what?",
            100,
        ),
        (
            "[2026-10-02 12:34:56 UTC note] what?",
            "",
            "[2026-10-02 12:34:56 UTC note] what?",
            100,
        ),
        ("[note] what?", "", "[2026-10-02 12:34:56 UTC] [note] what?", 100),
    ],
)
def test_score_reply_candidate_uses_quote_or_name(hint, author, content, expected):
    assert score_reply_candidate(hint, author=author, content=content) == expected


class _HistChannel:
    def __init__(self, messages):
        self._messages = messages
        self.sent = []

    async def send(self, text):
        self.sent.append(text)

    async def history(self, limit=40):
        for msg in self._messages[:limit]:
            yield msg


class _HistMessage:
    def __init__(self, mid, content, name, channel=None):
        self.id = mid
        self.content = content
        self.author = SimpleNamespace(display_name=name, name=name, id=mid)
        self.channel = channel
        self.replies = []

    async def reply(self, text, **kwargs):
        self.replies.append(text)


def test_send_message_reply_to_quote_not_id():
    async def run():
        channel = _HistChannel([])
        latest = _HistMessage(3, "what?", "Z3ki", channel)
        nah = _HistMessage(2, "nah", "Alice", channel)
        lol = _HistMessage(1, "lol", "Bob", channel)
        channel._messages = [latest, nah, lol]
        latest.channel = channel
        tool = SendMessageTool(SimpleNamespace())

        await tool.execute(latest, content="same", reply_to="nah")

        assert nah.replies == ["same"]
        assert latest.replies == []

        target = await resolve_send_reply_target(latest, reply_to="alice")
        assert target is nah
        prev = await resolve_send_reply_target(latest, reply_to="previous")
        assert prev is nah

    asyncio.run(run())


@pytest.mark.parametrize(
    "stored_content",
    ["nah", "[at 2026-10-02 12:34:56 UTC] nah", "[2026-10-02 12:34:56 UTC] nah"],
)
def test_send_message_memory_fallback_fetches_once(stored_content):
    class MemChannel:
        def __init__(self):
            self.id = 99
            self.fetched = []
            self.by_id = {}

        async def history(self, limit=40):
            if False:
                yield None

        async def fetch_message(self, mid):
            self.fetched.append(int(mid))
            return self.by_id[int(mid)]

    class Memory:
        async def get_channel_memory(self, _cid):
            rows = [
                {"message_id": str(i), "author": "spam", "content": f"noise {i}"}
                for i in range(200, 400)
            ]
            rows.append({"message_id": "2", "author": "Alice", "content": stored_content})
            return rows

    async def run():
        channel = MemChannel()
        latest = _HistMessage(3, "what?", "Z3ki", channel)
        nah = _HistMessage(2, "nah", "Alice", channel)
        channel.by_id = {2: nah, 3: latest}
        bot = SimpleNamespace(memory=Memory())
        target = await resolve_send_reply_target(
            latest, reply_to="nah", bot=bot
        )
        assert target is nah
        assert channel.fetched == [2]

    asyncio.run(run())


def test_send_message_uses_slowmode_helper_when_present():
    calls = []

    async def fake_send(channel, content=None, reply_to=None, **_kw):
        calls.append((content, reply_to))
        if reply_to is not None:
            await reply_to.reply(content)
        else:
            await channel.send(content)
        return SimpleNamespace(id=1)

    async def run():
        tool = SendMessageTool(SimpleNamespace(_send_with_slowmode=fake_send))
        message = FakeMessage()
        await tool.execute(message, content="hi")
        assert calls == [("hi", message)]
        assert message.replies == ["hi"]

    asyncio.run(run())


def test_send_message_explicit_channel_id():
    class FakeTargetChannel:
        def __init__(self, cid):
            self.id = cid
            self.sent = []

        async def send(self, text):
            self.sent.append(text)

    class FakeBot:
        def __init__(self):
            self.channels = {123456789: FakeTargetChannel(123456789)}

        def get_channel(self, cid):
            return self.channels.get(cid)

        async def fetch_channel(self, cid):
            if cid in self.channels:
                return self.channels[cid]
            raise RuntimeError("Channel not found")

    async def run():
        bot = FakeBot()
        tool = SendMessageTool(bot)
        origin_msg = FakeMessage()

        # Test string channel_id
        res = await tool.execute(origin_msg, content="hello target channel", channel_id="123456789")
        assert "__MESSAGE_SENT__" in res
        assert bot.channels[123456789].sent == ["hello target channel"]
        assert origin_msg.channel.sent == []
        assert origin_msg.replies == []

        # Test int channel_id
        res2 = await tool.execute(origin_msg, content="hello again", channel_id=123456789)
        assert "__MESSAGE_SENT__" in res2
        assert bot.channels[123456789].sent == ["hello target channel", "hello again"]

        # Test invalid channel_id
        res3 = await tool.execute(origin_msg, content="nope", channel_id="invalid_id")
        assert "__MESSAGE_SENT__" in res3
        # When channel not found, fallback sends to origin_msg channel
        assert origin_msg.replies == ["nope"]

        # Test replying when target message is a SimpleNamespace without .reply
        from types import SimpleNamespace
        sn_msg = SimpleNamespace(
            channel=SimpleNamespace(id="chan1", send=origin_msg.channel.send),
            id="msg123",
            content="klipy link https://klipy.co/123",
        )
        res4 = await tool.execute(sn_msg, content="nice link")
        assert "__MESSAGE_SENT__" in res4

    asyncio.run(run())


def test_prepare_tool_params_maps_message_alias_to_content():
    from bot import _prepare_tool_params

    assert _prepare_tool_params("send_message", {"message": "hi"})["content"] == "hi"
    assert "message" not in _prepare_tool_params("send_message", {"message": "hi"})
    kept = _prepare_tool_params("send_message", {"content": "keep", "message": "drop"})
    assert kept["content"] == "keep"
    assert "message" not in kept
    assert _prepare_tool_params("send_message", {"text": "yo"})["content"] == "yo"
    # Other tools: just drop the colliding key, don't rename it.
    shell = _prepare_tool_params("shell", {"command": "ls", "message": "nope"})
    assert shell == {"command": "ls"}
