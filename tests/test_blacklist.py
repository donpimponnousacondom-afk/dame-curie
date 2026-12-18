"""A blacklisted place does not exist for her (root, 11 December 2026).

The tests feed gateway payloads to the real Discord library, so they also
prove that the library delivers its events through `DameCurieBot.dispatch`.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands

from bot import DameCurieBot
from operator_commands import PRIVATE_ERROR_REPORT_MARKER
from response_observability import HARNESS_OPEN

SERVER, OTHER_SERVER = 100, 200
CATEGORY, RSS, CHAT, THREAD, OTHER_CHAT = 110, 111, 112, 113, 211
DM = 300
HANDLERS = ("on_message", "on_raw_message_edit", "on_typing", "on_guild_channel_create")


def _channel(channel_id, name, parent=None):
    return {
        "id": str(channel_id),
        "type": 0,
        "name": name,
        "position": 0,
        "permission_overwrites": [],
        "parent_id": parent and str(parent),
    }


def _guild(state, guild_id, channels):
    data = {
        "id": str(guild_id),
        "name": f"server {guild_id}",
        "roles": [
            {
                "id": str(guild_id),
                "name": "@everyone",
                "permissions": "0",
                "position": 0,
            }
        ],
        "channels": channels,
        "members": [],
        "emojis": [],
        "stickers": [],
    }
    guild = discord.Guild(data=data, state=state)
    state._add_guild(guild)
    return guild


def _user(user_id, *, bot=False):
    return {
        "id": str(user_id),
        "username": f"user{user_id}",
        "discriminator": "0",
        "avatar": None,
        "bot": bot,
    }


@pytest.fixture
def discord_bot():
    """Build her client on the real library, without a login or her constructor."""

    def build(*blacklist):
        bot = object.__new__(DameCurieBot)
        commands.Bot.__init__(bot, command_prefix="!", self_bot=True, help_command=None)
        bot.loop = asyncio.get_running_loop()
        bot._blacklist = {str(entry) for entry in blacklist}
        bot.http.request = AsyncMock(return_value={"delivered": True})
        bot.delivered = bot.http.request
        bot._close_blacklisted_routes()
        bot.seen = []

        for name in HANDLERS:

            async def handler(*args, _name=name):
                bot.seen.append(_name)

            handler.__name__ = name
            setattr(bot, name, handler)
        state = bot._connection
        state.user = SimpleNamespace(id=1, mentioned_in=lambda _message: False)
        guild = _guild(
            state,
            SERVER,
            [
                {**_channel(CATEGORY, "feeds"), "type": 4},
                _channel(RSS, "rss-channel", CATEGORY),
                _channel(CHAT, "chaos"),
            ],
        )
        thread = discord.Thread(
            guild=guild,
            state=state,
            data={
                "id": str(THREAD),
                "parent_id": str(RSS),
                "owner_id": "7",
                "name": "feed thread",
                "type": 11,
                "message_count": 1,
                "member_count": 1,
                "rate_limit_per_user": 0,
                "thread_metadata": {
                    "archived": False,
                    "auto_archive_duration": 60,
                    "archive_timestamp": "2026-12-11T00:00:00+00:00",
                },
            },
        )
        guild._add_thread(thread)
        _guild(state, OTHER_SERVER, [_channel(OTHER_CHAT, "general")])
        state._add_private_channel(
            discord.DMChannel(
                me=state.user,
                state=state,
                data={
                    "id": str(DM),
                    "type": 1,
                    "recipients": [_user(9)],
                    "last_message_id": None,
                },
            )
        )
        return bot

    return build


def _message(channel_id, guild_id, *, author=None, message_id=900):
    data = {
        "id": str(message_id),
        "channel_id": str(channel_id),
        "author": author or _user(7),
        "content": "breaking news",
        "timestamp": "2026-12-11T00:00:00+00:00",
        "edited_timestamp": None,
        "tts": False,
        "mention_everyone": False,
        "mentions": [],
        "mention_roles": [],
        "attachments": [],
        "embeds": [],
        "pinned": False,
        "type": 0,
    }
    if guild_id:
        data["guild_id"] = str(guild_id)
    return data


async def _receive(bot, event, data):
    """Hand one gateway event to the library, as the websocket does."""
    bot.seen.clear()
    bot._connection.parsers[event](data)
    await asyncio.sleep(0)
    return list(bot.seen)


@pytest.mark.parametrize(
    ("entry", "channel", "guild"),
    [
        pytest.param(RSS, RSS, SERVER, id="channel"),
        pytest.param(SERVER, RSS, SERVER, id="server"),
        pytest.param(CATEGORY, RSS, SERVER, id="category"),
        pytest.param(THREAD, THREAD, SERVER, id="thread"),
        pytest.param(RSS, THREAD, SERVER, id="thread of a channel"),
        pytest.param(CATEGORY, THREAD, SERVER, id="thread of a category"),
        pytest.param(DM, DM, None, id="dm"),
    ],
)
@pytest.mark.parametrize(
    "author",
    [
        pytest.param(_user(7), id="human"),
        pytest.param(_user(8, bot=True), id="bot"),
        pytest.param(_user(1), id="herself"),
    ],
)
def test_a_message_of_a_blacklisted_place_reaches_no_handler(
    discord_bot, entry, channel, guild, author
):
    async def run():
        data = _message(channel, guild, author=author)
        assert await _receive(discord_bot(), "MESSAGE_CREATE", data) == ["on_message"]
        assert await _receive(discord_bot(entry), "MESSAGE_CREATE", data) == []

    asyncio.run(run())


def test_the_other_places_stay_open(discord_bot):
    async def run():
        bot = discord_bot(RSS, OTHER_SERVER)
        for channel, guild in ((CHAT, SERVER), (DM, None)):
            assert await _receive(bot, "MESSAGE_CREATE", _message(channel, guild)) == [
                "on_message"
            ]
        assert (
            await _receive(bot, "MESSAGE_CREATE", _message(OTHER_CHAT, OTHER_SERVER))
            == []
        )

    asyncio.run(run())


def test_edits_typing_and_new_channels_of_a_blacklisted_server_are_dropped(discord_bot):
    edit = {**_message(RSS, SERVER), "embeds": [{"title": "late preview"}]}
    typing = {"channel_id": str(DM), "user_id": "9", "timestamp": 1_800_000_000}
    created = {**_channel(199, "ticket"), "guild_id": str(SERVER)}
    events = (
        ("MESSAGE_UPDATE", edit, "on_raw_message_edit"),
        ("TYPING_START", typing, "on_typing"),
        ("CHANNEL_CREATE", created, "on_guild_channel_create"),
    )

    async def run():
        for event, data, handler in events:
            assert handler in await _receive(discord_bot(), event, data), event
            assert await _receive(discord_bot(SERVER, DM), event, data) == [], event

    asyncio.run(run())


def test_she_cannot_read_or_post_in_a_blacklisted_place(discord_bot):
    """History, search, gap recovery and posts all go through one request call."""

    async def run():
        bot = discord_bot(RSS)
        for channel_id in (RSS, THREAD):
            channel = bot.get_channel(channel_id)
            with pytest.raises(discord.NotFound, match="Unknown Channel"):
                [message async for message in channel.history(limit=5)]
            with pytest.raises(discord.NotFound):
                await channel.fetch_message(900)
            with pytest.raises(discord.NotFound):
                await bot.http.delete_message(channel_id, 900)
        bot.delivered.assert_not_awaited()
        await bot.http.delete_message(CHAT, 900)
        bot.delivered.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("entry", [RSS, CATEGORY, SERVER])
def test_an_archived_thread_of_a_blacklisted_place_is_unknown(discord_bot, entry):
    """The library forgets an archived thread, so only Discord's answer names its parent."""
    archived = 998
    answer = {
        "id": str(archived),
        "type": 11,
        "parent_id": str(RSS),
        "guild_id": str(SERVER),
    }

    async def run():
        bot = discord_bot(entry)
        bot.delivered.return_value = answer
        with pytest.raises(discord.NotFound, match="Unknown Channel"):
            await bot.fetch_channel(archived)
        bot.delivered.assert_awaited_once()

        bot = discord_bot(RSS)
        bot.delivered.return_value = {**answer, "parent_id": str(CHAT)}
        assert await bot.http.get_channel(archived) == bot.delivered.return_value

    asyncio.run(run())


class _CommandBot(SimpleNamespace):
    command_prefix = "!"
    _handle = DameCurieBot._handle_blacklist_command
    _blacklist_label = DameCurieBot._blacklist_label
    _load_blacklist = DameCurieBot._load_blacklist
    _save_blacklist = DameCurieBot._save_blacklist
    _save_str_set = DameCurieBot._save_str_set

    def _in_blacklisted_place(self, message):
        return str(message.channel.id) in self._blacklist

    def get_guild(self, entry):
        return "Red Room" if entry == 10**17 else None

    def get_channel(self, entry):
        return "rss-channel" if entry == 10**17 + 1 else None

    async def _user_label(self, entry, *, guild=None):
        return f"user {entry}"


def _run_command(tmp_path, *commands_, channel_id=1):
    bot = _CommandBot(_blacklist=set(), _json_path=lambda name: tmp_path / name)
    sent = AsyncMock()
    message = SimpleNamespace(
        channel=SimpleNamespace(id=channel_id, send=sent), guild=None
    )

    async def run():
        for cmd, args in commands_:
            await bot._handle(message, cmd, args)

    asyncio.run(run())
    return bot, [call.args[0] for call in sent.await_args_list]


def test_the_command_takes_servers_channels_and_users(tmp_path):
    server, channel, user = str(10**17), str(10**17 + 1), str(10**17 + 2)
    bot, answers = _run_command(
        tmp_path,
        ("blacklist", server),
        ("blacklist", f"<#{channel}>"),
        ("blacklist", f"<@{user}>"),
        ("blacklist", None),
        ("unblacklist", f"<#{channel}>"),
    )
    labels = [f"Red Room ({server})", f"rss-channel ({channel})", f"user {user}"]
    assert bot._blacklist == {server, user}
    assert set(json.loads((tmp_path / "blacklist.json").read_text())) == {server, user}
    tail = "\n```\n" + PRIVATE_ERROR_REPORT_MARKER
    assert all(answer.startswith(HARNESS_OPEN) and answer.endswith(tail) for answer in answers)
    assert [answer.removeprefix(HARNESS_OPEN).removesuffix(tail) for answer in answers] == [
        *(f"Blacklisted {label}" for label in labels),
        "Blacklisted: " + ", ".join(labels),
        f"Unblacklisted {labels[1]}",
    ]


def test_the_answers_of_the_command_stay_out_of_her_memory(tmp_path):
    from operator_commands import is_private_error_report

    _bot, answers = _run_command(
        tmp_path,
        ("blacklist", str(10**17 + 1)),
        ("blacklist", None),
        ("unblacklist", str(10**17 + 1)),
        ("blacklist", "rss"),
        ("blacklist", "clear"),
    )
    assert len(answers) == 5
    for content in answers:
        hers = SimpleNamespace(author=SimpleNamespace(id=1), content=content)
        assert is_private_error_report(hers, 1), content


def test_each_chunk_of_a_long_answer_stays_out_of_her_memory(tmp_path):
    from operator_commands import is_private_error_report

    entries = [str(10**17 + index) for index in range(100)]
    _bot, answers = _run_command(
        tmp_path, *(("blacklist", f"<@{entry}>") for entry in entries), ("blacklist", None)
    )
    listing = answers[len(entries):]
    assert len(listing) > 1
    for content in listing:
        assert len(content) <= 2000
        hers = SimpleNamespace(author=SimpleNamespace(id=1), content=content)
        assert is_private_error_report(hers, 1), content


@pytest.mark.parametrize("args", ["rss-channel", "123", "", "<#12>"])
def test_the_command_refuses_a_value_that_is_not_an_id(tmp_path, args):
    bot, answers = _run_command(tmp_path, ("blacklist", args))
    assert bot._blacklist == set()
    assert answers[0].startswith(HARNESS_OPEN + "usage: `!blacklist")


def test_a_command_is_saved_before_its_answer(tmp_path):
    """An answer that Discord refuses must not lose the entry."""
    entry = str(10**17)
    bot = _CommandBot(_blacklist=set(), _json_path=lambda name: tmp_path / name)
    refused = AsyncMock(side_effect=RuntimeError("missing permissions"))
    message = SimpleNamespace(channel=SimpleNamespace(id=1, send=refused), guild=None)
    for cmd, expected in (("blacklist", [entry]), ("unblacklist", [])):
        with pytest.raises(RuntimeError, match="missing permissions"):
            asyncio.run(bot._handle(message, cmd, entry))
        assert json.loads((tmp_path / "blacklist.json").read_text()) == expected


def test_a_channel_that_closes_itself_gets_no_answer(tmp_path):
    channel = 10**17 + 1
    bot, answers = _run_command(
        tmp_path, ("blacklist", str(channel)), channel_id=channel
    )
    assert bot._blacklist == {str(channel)}
    assert answers == []


@pytest.mark.parametrize(
    "content", ["{broken", "{}", "null", '"111"', '["rss-channel"]']
)
def test_a_bad_list_never_opens_a_closed_place(tmp_path, content):
    (tmp_path / "blacklist.json").write_text(content)
    bot = _CommandBot(_blacklist={"111"}, _json_path=lambda name: tmp_path / name)
    with pytest.raises(RuntimeError, match=r"blacklist\.json is not usable"):
        bot._load_blacklist(quiet=True)
    assert bot._blacklist == {"111"}


def test_a_start_without_a_list_is_open(tmp_path):
    bot = _CommandBot(_blacklist=set(), _json_path=lambda name: tmp_path / name)
    bot._load_blacklist()
    assert bot._blacklist == set()
