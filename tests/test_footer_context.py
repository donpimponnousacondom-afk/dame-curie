import asyncio
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from error_reporting import FailureNotices
from test_prompt_tiers import PromptRows

import pytest

from bot import DameCurieBot, ToolCircuitBreaker
import response_observability as observability


class Memory(PromptRows):
    def __init__(self, rows):
        self.rows = rows

    async def get_channel_memory(self, channel_id):
        return self.rows

    def get_server_prompt(self, server_id):
        return None


def make_bot(rows=None):
    bot = SimpleNamespace(
        _in_blacklisted_place=lambda channel: False,
        _failure_notices=FailureNotices(),
        _tool_breaker=ToolCircuitBreaker(failure_threshold=999, recovery_seconds=0),
        _control={
            "base_personality": "test", "cross_context_enabled": False,
            "emoji_context_enabled": False, "long_term_memory_enabled": False,
            "memory_context_tokens": 30000, "memory_history_messages": 20,
            "music_context_enabled": False, "tools_enabled": False,
            "entity_memory_enabled": False, "footer_enabled": True,
            "footer_format": "CURRENT TEMPLATE MUST NOT BE RECONSTRUCTED",
        },
        _drugged_until={}, ai_provider=SimpleNamespace(model="synthetic-model"), _guild_emojis={}, _recent_users={},
        _conversation_watch={}, _tool_system_prompt=lambda *args, **kwargs: "",
        bot_name="Dame Curie", memory=Memory(rows if rows is not None else []),
        user=SimpleNamespace(display_name="Dame Curie", name="curie", id=1),
        _payload_attr_list=lambda *args: [],
    )
    for name in (
        "_reply_parent", "_replying_to_own_message", "_render_reply_parent",
        "_author_is_self", "_iter_resolved_reply_chain", "_reply_parent_context_lines",
        "_directly_addressed", "_conversation_watch_active", "_is_short_live_turn",
    ):
        setattr(bot, name, getattr(DameCurieBot, name).__get__(bot))
    return bot


def message(content="next question", *, channel_id=123, message_id=789, author_id=456):
    return SimpleNamespace(
        content=content, id=message_id, channel=SimpleNamespace(id=channel_id, name="general"),
        author=SimpleNamespace(id=author_id, display_name="Curie" if author_id == 1 else "root", bot=False),
        guild=None, mentions=[], reference=None, attachments=[], embeds=[], stickers=[],
    )


def delivered(bot, text, *, channel_id=123, message_id=900, fenced=False, replace=False):
    footer = observability.render_footer(text, None, "Dame Curie", code_block=fenced)
    content = f"answer\n{footer}"
    if fenced:
        content = f"```\n{content}\n```"
    sent = message(content, channel_id=channel_id, message_id=message_id, author_id=1)
    observability.record_delivery(bot, sent.channel, sent, None, replace=replace)
    return sent


@pytest.mark.parametrize("fenced", [False, True])
def test_fetched_pre_restart_reply_footer_is_visible_but_storage_quote_stays_clean(fenced):
    bot = make_bot()
    old_footer = "Pre-restart TTFT 711ms | TPS 19.3"
    footer = observability.render_footer(old_footer, None, "Dame Curie", code_block=fenced)
    raw = f"historic answer\n{footer}"
    if fenced:
        raw = f"```\n{raw}\n```"
    parent = message(raw, message_id=777, author_id=1)
    current = message("Explain that footer")
    current.reference = SimpleNamespace(message_id=777, resolved=None)
    current.channel.fetch_message = AsyncMock(return_value=parent)

    async def build():
        await DameCurieBot._ensure_reply_chain_resolved(bot, current)
        return await DameCurieBot._build_messages(bot, current, current.content)

    payload = asyncio.run(build())
    current.channel.fetch_message.assert_awaited_once_with(777)
    assert old_footer in str(payload[-1]["content"])
    assert all(observability.FOOTER_MARKER not in str(item["content"]) for item in payload)
    assert old_footer in DameCurieBot._render_reply_parent(bot, current, parent)
    assert old_footer not in DameCurieBot._message_memory_content(bot, parent)
    stored_quote = DameCurieBot._reply_meta_from_message(bot, current)
    assert "historic answer" in stored_quote["reply_to_content"]
    assert old_footer not in stored_quote["reply_to_content"]
    assert observability.FOOTER_MARKER not in stored_quote["reply_to_content"]
    assert parent.content == raw
    assert current.content == "Explain that footer"
    assert bot.memory.rows == []
    assert not getattr(bot, "_delivered_footers", {})


def test_footer_cache_is_bounded_and_string_keyed():
    bot = make_bot()
    for index in range(1025):
        delivered(bot, f"wire-footer-{index}", message_id=index)
    assert isinstance(bot._delivered_footers, OrderedDict)
    assert len(bot._delivered_footers) == 1024
    assert ("123", "0") not in bot._delivered_footers
    assert ("123", "1024") in bot._delivered_footers
    assert "wire-footer-1024" in observability.latest_delivered_footer(bot, "123")


@pytest.fixture
def call_metrics():
    from provider_telemetry import CallMetrics

    return CallMetrics(
        call_id="footer-context-call", provider="provider.example", endpoint="primary",
        model="wire-model", input_tokens=123, output_tokens=50, reasoning_tokens=10,
        input_source="provider", output_source="provider", elapsed_ms=2000,
        ttft_ms=777, ttft_estimated=False, stream=True, attempt=1, output_bytes=160,
    )


def test_edit_tool_records_returned_sdk_message_not_unchanged_original(call_metrics):
    from bot_tools import EditMessageTool

    bot = make_bot()
    original = delivered(bot, "OLD WIRE FOOTER")
    original_content = original.content
    returned = []

    async def sdk_edit(*, content):
        updated = message(content, message_id=original.id, author_id=1)
        returned.append(updated)
        return updated

    original.edit = AsyncMock(side_effect=sdk_edit)
    current = message("edit the previous answer")
    current.channel.fetch_message = AsyncMock(return_value=original)
    bot._control["footer_format"] = "EDITED {{TTFT}} | {{MODEL}}"
    result = asyncio.run(EditMessageTool(bot).execute(
        current, message_id="900", content="edited body", _response_metrics=call_metrics,
    ))
    assert "edited successfully" in result
    assert original.content == original_content
    assert returned[0] is not original
    actual_footer = observability.footer_text(returned[0].content)
    assert actual_footer == "EDITED 777ms | wire-model"
    annotation = observability.latest_delivered_footer(bot, "123")
    assert actual_footer in annotation
    assert "OLD WIRE FOOTER" not in annotation
    assert bot._delivery_measurements.lookup("123", "900")[1] is call_metrics
    payload = asyncio.run(DameCurieBot._build_messages(bot, current, "What does your footer say now?"))
    assert actual_footer in str(payload[-1]["content"])
    assert "OLD WIRE FOOTER" not in str(payload[-1]["content"])


@pytest.mark.parametrize("other_channel", [False, True])
def test_failed_message_lookup_does_not_claim_there_are_no_matches(other_channel: bool) -> None:
    """A failed source must stop a recall request and name the cause."""
    from bot_tools import SearchMessagesTool

    bot = make_bot()
    current = message("check the ticket")
    failed = Mock(side_effect=OSError("Discord history unavailable"))
    current.channel.history = failed
    if other_channel:
        current.channel.history = Mock(return_value=AsyncMock())
        other = SimpleNamespace(
            id=456, name="other", history=failed,
            permissions_for=lambda user: SimpleNamespace(read_messages=True, read_message_history=True),
        )
        current.guild = SimpleNamespace(text_channels=[other], me=bot.user)
    result = asyncio.run(SearchMessagesTool(bot).execute(current, query="Cobalt"))
    assert result.startswith("Error") and "Discord history unavailable" in result
    assert "No messages found" not in result


@pytest.mark.parametrize("mode", ["query", "recent", "other-channel"])
def test_search_tool_matches_footer_and_returns_it_after_truncated_body(mode):
    from bot_tools import SearchMessagesTool

    bot = make_bot()
    footer_text = "needle in footer | TTFT 7ms | TPS 13.0 | preserved-tail"
    raw = "long body " * 130 + "\n" + observability.render_footer(footer_text, None, "Dame Curie")
    sent = message(raw, message_id=900, author_id=1)
    current = message("search previous messages")

    async def matching_history(*, limit):
        yield sent

    async def empty_history(*, limit):
        for item in ():
            yield item

    current.channel.history = matching_history
    if mode == "other-channel":
        current.channel.history = empty_history
        other = SimpleNamespace(
            id=456, name="other", history=matching_history,
            permissions_for=lambda user: SimpleNamespace(read_messages=True, read_message_history=True),
        )
        current.guild = SimpleNamespace(text_channels=[other], me=bot.user)
    query = "" if mode == "recent" else "NEEDLE IN FOOTER"
    result = asyncio.run(SearchMessagesTool(bot).execute(current, query=query, limit="1"))
    assert "900" in result
    assert footer_text in result
    assert "long body " * 130 not in result
    assert observability.FOOTER_MARKER not in result
    assert sent.content == raw
    assert bot.memory.rows == []


@pytest.mark.parametrize("other_channel", [False, True])
def test_search_can_recover_a_detail_in_the_middle_of_an_old_post(other_channel: bool) -> None:
    """Every result should show the matching passage, including a result from another room."""
    from bot_tools import SearchMessagesTool

    bot = make_bot()
    current = message("Where was Cobalt Quay?")
    current.id = str(current.id)
    old = message("a" * 800 + " Cobalt Quay platform 17 " + "b" * 800, message_id=900)
    if other_channel:
        history = AsyncMock()
        history.__aiter__.return_value = [old]
        other = SimpleNamespace(
            id=456, name="other", history=Mock(return_value=history),
            permissions_for=lambda user: SimpleNamespace(read_messages=True, read_message_history=True),
        )
        current.guild = SimpleNamespace(text_channels=[other], me=bot.user)
    here = AsyncMock()
    question = message(current.content, message_id=int(current.id))
    here.__aiter__.return_value = [question] if other_channel else [question, old]
    current.channel.history = Mock(return_value=here)
    result = asyncio.run(SearchMessagesTool(bot).execute(current, query="COBALT QUAY", limit="1"))
    assert "900" in result
    assert "Cobalt Quay platform 17" in result
    from context_tokens import token_count

    assert "Where was" not in result and token_count(result) < 240


@pytest.mark.parametrize("blocked", [False, True])
def test_search_skips_unavailable_rooms_before_counting_channels(blocked: bool) -> None:
    """Skip rooms without access and keep the local and other readable hits."""
    from bot_tools import SearchMessagesTool

    bot = make_bot()
    current = message()
    here = AsyncMock()
    here.__aiter__.return_value = [message("Cobalt here", message_id=100)]
    current.channel.history = Mock(return_value=here)
    closed = Mock(side_effect=PermissionError("unavailable"))
    rooms = [
        SimpleNamespace(
            id=i, name="closed", history=closed,
            permissions_for=lambda user: SimpleNamespace(read_messages=True, read_message_history=blocked),
        )
        for i in range(8)
    ]
    bot._in_blacklisted_place = lambda channel: blocked and channel.id < 8
    open_history = AsyncMock()
    open_history.__aiter__.return_value = [message("Cobalt there", message_id=101)]
    rooms.append(SimpleNamespace(
        id=456, name="other", history=Mock(return_value=open_history),
        permissions_for=lambda user: SimpleNamespace(read_messages=True, read_message_history=True),
    ))
    current.guild = SimpleNamespace(text_channels=rooms, me=bot.user)
    result = asyncio.run(SearchMessagesTool(bot).execute(current, query="Cobalt"))
    closed.assert_not_called()
    assert "Cobalt here" in result and "Cobalt there" in result


def test_recent_history_skips_the_request_and_refills_the_page() -> None:
    """Asking for one previous message cannot return the request itself."""
    from bot_tools import SearchMessagesTool

    current = message("read the previous line")
    page = AsyncMock()
    page.__aiter__.return_value = [current, message("the earlier line", message_id=738)]
    current.channel.history = Mock(return_value=page)
    result = asyncio.run(SearchMessagesTool(make_bot()).execute(current, limit="1"))
    assert "738" in result and "789" not in result
    assert current.channel.history.call_args.kwargs["limit"] >= 2


def test_search_by_author_finds_words_the_author_did_not_sign() -> None:
    """An author lookup uses the account ID, even when the name is absent from the message."""
    from bot_tools import SearchMessagesTool

    bot = make_bot()
    current = message("Who is Hazel?")
    elsewhere = Mock(side_effect=AssertionError("Author lookups must stay in this room"))
    other = SimpleNamespace(
        id=456, name="other", history=elsewhere,
        permissions_for=lambda user: SimpleNamespace(read_messages=True, read_message_history=True),
    )
    current.guild = SimpleNamespace(text_channels=[other], me=bot.user)
    here = AsyncMock()
    here.__aiter__.return_value = [
        current,
        message("Hazel wrote something about a ferry", message_id=787, author_id=1),
        message("I still have the ferry ticket.", message_id=786, author_id=321),
    ]
    current.channel.history = Mock(return_value=here)
    answer = asyncio.run(SearchMessagesTool(bot).execute(current, author_id="321", limit="3"))
    assert "786" in answer and "ferry ticket" in answer
    assert "787" not in answer and "789" not in answer
    assert "Read 2 here" in answer
    elsewhere.assert_not_called()


def test_literal_search_identifies_the_actual_window_and_can_go_back() -> None:
    """A miss in one page must not look like an exhaustive search of the channel."""
    from bot_tools import SearchMessagesTool

    bot = make_bot()
    current = message("Look up the ferry")
    recent, earlier = AsyncMock(), AsyncMock()
    recent.__aiter__.return_value = [message("other", message_id=i) for i in range(780, 680, -1)]
    earlier.__aiter__.return_value = [
        message("ferry, wrong author", message_id=675, author_id=1),
        message("I kept the ticket", message_id=674, author_id=321),
        message("The last ferry leaves at six.", message_id=673, author_id=321),
    ]
    current.channel.history = Mock(side_effect=[recent, earlier])
    tool = SearchMessagesTool(bot)
    first = asyncio.run(tool.execute(current, query="ferry", author_id="321"))
    assert "100" in first and "before_id=681" in first
    second = asyncio.run(tool.execute(current, query="ferry", author_id="321", before_id="681"))
    assert current.channel.history.call_args.kwargs["before"].id == 681
    assert "673" in second and "at six" in second
    assert "675" not in second and "674" not in second


@pytest.mark.parametrize("param", ["author_id", "before_id"])
def test_invalid_search_scope_does_not_run_an_unfiltered_search(param: str) -> None:
    """An invalid author or cursor must fail visibly before a Discord read."""
    from bot_tools import SearchMessagesTool

    current = message()
    current.channel.history = Mock(return_value=AsyncMock())
    result = asyncio.run(SearchMessagesTool(make_bot()).execute(current, query="oak", **{param: "wrong"}))
    assert result.startswith("Error") and param in result
    current.channel.history.assert_not_called()


def test_search_centres_the_match_after_expanding_lowercase_characters() -> None:
    """Lowercase dotted I occupies two code points in a case-insensitive search."""
    sent = message("İ" * 200 + " Cobalt Quay platform 17 " + "x" * 400)
    excerpt = observability.discord_message_excerpt(sent, query="cobalt quay")
    from context_tokens import token_count

    assert "Cobalt Quay platform 17" in excerpt and token_count(excerpt) <= 150
