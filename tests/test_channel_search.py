"""Exercise the Discord history tool with distinct rooms and bounded live reads."""

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from bot_tools import SearchMessagesTool
from test_footer_context import make_bot, message


def room(number: int, *posts: SimpleNamespace) -> SimpleNamespace:
    """Prohibit silent fallback to the wrong room and preserve Discord's newest-first order."""

    async def history(
        *, limit: int, before: object = None
    ) -> AsyncIterator[SimpleNamespace]:
        """Only offer the page the model selected."""
        page = [p for p in posts if before is None or p.id < before.id]
        for post in page[:limit]:
            yield post

    return SimpleNamespace(
        id=number,
        name=f"room-{number}",
        history=Mock(side_effect=history),
        permissions_for=lambda _: SimpleNamespace(
            read_messages=True, read_message_history=True
        ),
    )


def setup(*others: SimpleNamespace) -> tuple[SearchMessagesTool, SimpleNamespace]:
    """Make an active room with local matches and a separate, named destination."""
    bot = make_bot()
    current = message("what's happening there?")
    current.channel = room(123, current, message("the wrong room", message_id=730))
    rooms = [current.channel, *others]
    current.guild = SimpleNamespace(
        id=50,
        me=bot.user,
        text_channels=rooms,
        fetch_channel=AsyncMock(
            side_effect=discord.InvalidData("Channel in another server")
        ),
        get_channel_or_thread=lambda n: next((c for c in rooms if c.id == n), None),
    )
    return SearchMessagesTool(bot), current


@pytest.mark.parametrize("filters", [
    {"query": "missing"},
    {"channel_id": "48", "query": "missing"},
    {"channel_id": "48", "author_id": "332"},
    {"channel_id": "48", "before_id": "100"},
])
def test_filtered_miss_points_to_retained_posts_only_when_available(filters: dict[str, str]) -> None:
    """An empty live page should not encourage repeated paging past an older exchange."""
    other = room(48, *(message("rain", message_id=i, author_id=9) for i in range(260, 100, -1)))
    tool, request = setup(other)
    tool.bot.tools = {"search_messages": tool, "search_transcript": Mock()}
    for controls in ({}, {"disabled_tools": ["search_transcript"]}, {"memory_history_messages": 0}):
        tool.bot._control.update(memory_history_messages=40, disabled_tools=[])
        tool.bot._control.update(controls)
        result = asyncio.run(tool.execute(request, **filters))
        assert "No matches" in result
        assert ("search_transcript" in result) is (not controls)
        if "channel_id" in filters and "before_id" not in filters:
            assert "before_id=161" in result
    del tool.bot.tools["search_transcript"]
    tool.bot._control["memory_history_messages"] = 40
    assert "search_transcript" not in asyncio.run(tool.execute(request, **filters))


def test_latest_posts_do_not_prompt_an_archive_search() -> None:
    """An empty room and a successful lookup both finish without suggesting more work."""
    tool, request = setup(room(48), room(49, message("rain", message_id=100)))
    tool.bot.tools = {"search_messages": tool, "search_transcript": Mock()}
    for filters in ({"channel_id": "48"}, {"channel_id": "49"}, {"query": "rain"}):
        result = asyncio.run(tool.execute(request, **filters))
        assert "search_transcript" not in result and not result.startswith("Error")


def test_unknown_live_filter_cannot_silently_change_the_search() -> None:
    """The wrong author parameter must not turn a single-speaker check into a room scan."""
    other = room(48, message("rain", message_id=100))
    tool, request = setup(other)
    result = asyncio.run(tool.execute(request, query="rain", author="Ash"))
    assert result.startswith("Error") and "author" in result and "author_id" in result
    request.channel.history.assert_not_called()
    other.history.assert_not_called()


def test_open_a_room_without_guessing_a_word() -> None:
    """An explicit channel reads just that room, even without a query."""
    posts = [message(f"from the dock {n}", message_id=n) for n in range(722, 711, -1)]
    other = room(48, *posts)
    tool, request = setup(other)
    answer = asyncio.run(tool.execute(request, channel_id="48", limit=2))
    assert "#room-48" in answer and "from the dock 722" in answer
    assert "from the dock 721" in answer and "from the dock 720" not in answer
    assert "before_id=721" in answer
    request.channel.history.assert_not_called()
    page = asyncio.run(tool.execute(request, channel_id="48", before_id="721", limit=3))
    assert "from the dock 720" in page and "from the dock 721" not in page
    assert other.history.call_args.kwargs["before"].id == 721


def test_live_rooms_label_self_and_other_bots_by_id() -> None:
    """Names alone cannot distinguish a speaker from a bot repeating the line."""
    own = message("a green mug", message_id=100, author_id=1)
    original = message("the green mug", message_id=99, author_id=332)
    own.author.display_name = original.author.display_name = "Lily"
    own.author.bot = original.author.bot = True
    tool, request = setup(room(48, own, original))
    for filters in ({"channel_id": "48"}, {"query": "mug"}):
        page = asyncio.run(tool.execute(request, **filters))
        assert "you/Lily (1): a green mug" in page
        assert "Lily (332) [bot]: the green mug" in page


def test_filter_another_room_by_speaker_and_phrase() -> None:
    """A query in one room never widens even when another room contains a matching word."""
    old = message("x" * 540 + " the ferry is late", message_id=101, author_id=321)
    other = room(48, message("the other ship", message_id=102, author_id=2), old)
    tool, request = setup(other)
    result = asyncio.run(
        tool.execute(
            request, channel_id="48", query="THE", author_id="321", before_id="103"
        )
    )
    assert "the ferry is late" in result and "other ship" not in result
    assert "#room-48" in result
    result = asyncio.run(tool.execute(request, channel_id="48", query="missing"))
    assert "No matches" in result and "#room-48" in result
    request.channel.history.assert_not_called()


@pytest.mark.parametrize(
    ("reason", "cause"),
    [
        ("invalid", "positive Discord ID"),
        ("other-guild", "another server"),
        ("blocked", "Unknown Channel"),
        ("permission", "Read Message History"),
        ("hidden", "View Channel"),
        ("category", "does not support message history"),
        ("dm", "no server"),
    ],
)
def test_failed_target_never_substitutes_local_history(reason: str, cause: str) -> None:
    """Reject an invalid or unavailable room before reading any messages."""
    other = room(48, message("secret"))
    tool, request = setup(other)
    history = other.history
    target = "48"
    if reason == "blocked":
        tool.bot._in_blacklisted_place = lambda c: c.id == 48
    elif reason == "permission":
        other.permissions_for = lambda _: SimpleNamespace(
            read_messages=True, read_message_history=False
        )
    elif reason == "hidden":
        other.permissions_for = lambda _: SimpleNamespace(
            read_messages=False, read_message_history=False
        )
    elif reason == "category":
        del other.history
    elif reason == "dm":
        request.guild = None
    elif reason == "other-guild":
        target = "640"
    else:
        target = "no"
    result = asyncio.run(tool.execute(request, channel_id=target))
    assert result.startswith("Error") and "channel" in result.lower()
    assert cause in result
    history.assert_not_called()
    request.channel.history.assert_not_called()


def test_server_search_finds_a_newer_result_past_eight_channels_even_with_local_hits() -> (
    None
):
    """The result limit must not decide which rooms are searchable."""
    rooms = [room(i, message("old", message_id=220 + i)) for i in range(1, 13)]
    rooms[-1] = room(12, message("the lighthouse", message_id=950))
    tool, request = setup(*rooms)
    result = asyncio.run(tool.execute(request, query="the", limit=1))
    assert (
        "#room-12" in result
        and "the lighthouse" in result
        and "wrong room" not in result
    )
    assert "12 other" in result and "2 matches" in result and "elsewhere" not in result
    for other in rooms:
        other.history.assert_called_once()
    local = asyncio.run(tool.execute(request, channel_id="123", query="the"))
    assert "wrong room" in local and "lighthouse" not in local
    assert all(c.history.call_count == 1 for c in rooms)


def test_failed_room_names_the_cause_and_stops_before_more_work() -> None:
    """A network failure is distinct from an empty search."""
    rooms = [room(i) for i in range(1, 19)]
    rooms[0].history = Mock(side_effect=OSError("test outage"))
    tool, request = setup(*rooms)
    result = asyncio.run(tool.execute(request, query="lighthouse"))
    assert (
        result.startswith("Error") and "#room-1" in result and "test outage" in result
    )
    rooms[-1].history.assert_not_called()


def test_channel_discovery_lists_only_readable_rooms_and_active_threads() -> None:
    """Resolve plain names without filling the conversation with unrelated rooms."""
    from discord_history import ListChannelsTool

    a, b, hidden, limited, thread = (room(i) for i in range(10, 15))
    tool, request = setup(a, b, hidden, limited)
    request.channel.permissions_for = a.permissions_for
    thread.last_message_id = 9999
    request.guild.threads = [thread]
    tool.bot._in_blacklisted_place = lambda channel: channel.id == hidden.id
    limited.permissions_for = lambda _: SimpleNamespace(
        read_messages=True, read_message_history=False
    )
    directory = ListChannelsTool(tool.bot)
    assert "query" in asyncio.run(directory.execute(request, query=None))
    result = asyncio.run(directory.execute(request))
    assert "room-10 (10)" in result and "room-11 (11)" in result
    assert "#room-12 (12)" not in result and "#room-13 (13)" not in result
    assert result.index("room-14 (14)") < result.index("room-10 (10)")
    assert "thread" in result
    filtered = asyncio.run(directory.execute(request, query="ROOM-11"))
    assert "room-10" not in filtered and "room-11 (11)" in filtered
    for channel in (a, b, hidden, limited, thread):
        channel.history.assert_not_called()
    request.guild = None
    assert "server" in asyncio.run(directory.execute(request)).lower()


def test_server_search_does_not_start_all_history_requests_at_once() -> None:
    """Bound pressure on Discord even when the last room has the only match."""
    rooms = [room(i) for i in range(1, 21)]
    tool, request = setup(*rooms)
    running = peak = 0

    async def read(*, limit: int) -> AsyncIterator[SimpleNamespace]:
        """Keep each page open for one event loop cycle to measure concurrency."""
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        yield message("ordinary", message_id=401)

    for ch in rooms:
        ch.history = read
    result = asyncio.run(tool.execute(request, query="absent"))
    assert 1 < peak <= 3 and not running
    assert "20 other" in result and "No matches" in result


def test_short_page_has_no_false_cursor() -> None:
    """A full result list can still fit in a single short history response."""
    other = room(3, message("only line", message_id=512))
    tool, request = setup(other)
    result = asyncio.run(tool.execute(request, channel_id="3", limit=1))
    assert "before_id" not in result
    assert "only line" in result


def test_background_request_without_an_input_id_can_still_read() -> None:
    """Autonomy messages have no matching Discord snowflake to exclude."""
    tool, request = setup(room(4, message("from the bay", message_id=300)))
    request.id = None
    result = asyncio.run(tool.execute(request, channel_id="4"))
    assert "from the bay" in result and "wrong room" not in result


def test_archived_thread_lookup_uses_the_selected_guild() -> None:
    """A thread can fall out of the cache while Discord still permits a read."""
    tool, request = setup()
    thread = room(52, message("archived reply", message_id=480))
    request.guild.fetch_channel = AsyncMock(return_value=thread)
    result = asyncio.run(tool.execute(request, channel_id="52"))
    request.guild.fetch_channel.assert_awaited_once_with(52)
    assert "archived reply" in result and "wrong room" not in result
    tool.bot._in_blacklisted_place = lambda channel: channel.id == 52
    assert asyncio.run(tool.execute(request, channel_id="52")).startswith("Error")
    thread.history.assert_called_once()
    request.channel.history.assert_not_called()


def test_directory_order_survives_new_activity_between_pages() -> None:
    """A new post in the last room must not remove it from the next page."""
    from discord_history import ListChannelsTool

    rooms = [room(i) for i in range(1, 51)]
    tool, request = setup(*rooms)
    request.guild.threads = []
    directory = ListChannelsTool(tool.bot)
    result = asyncio.run(directory.execute(request))
    assert "offset=50" in result and "#room-1 (1)" not in result
    rooms[0].last_message_id = 10000
    page = asyncio.run(directory.execute(request, offset=50))
    assert "#room-1 (1)" in page and "offset=" not in page


def test_latest_posts_explain_the_pagination_read() -> None:
    """A request for three posts can read a fourth to detect an older page."""
    other = room(48, *(message("ferry", message_id=i) for i in range(600, 596, -1)))
    tool, request = setup(other)
    result = asyncio.run(tool.execute(request, channel_id="48", limit=3))
    assert "Read 4 in #room-48" in result and "1 extra for paging" in result
    assert "before_id=598" in result and " - 597]" not in result
