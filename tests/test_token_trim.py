"""Same-function token cuts: live tool packs, short turns, emoji grid, embeds.

The core catalog stays visible; specialized groups expand through more_tools.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import DameCurieBot, ToolCircuitBreaker
from bot_tools import MoreToolsTool, UpdateServerPromptTool
from turn_budget import TOOL_GROUPS_CONTEXT


class FakeTool:
    def get_description(self):
        return "fake tool"


def _live_bot(extra_tools=None):
    tools = {
        name: FakeTool()
        for name in (
            "send_message",
            "no_response",
            "react",
            "send_file",
            "send_media",
            "wait",
            "typing",
            "youtube",
            "web_search",
            "fetch_url",
            "create_site",
            "list_sites",
            "shell",
            "inbox_list",
            "inbox_act",
            "send_meme",
            "search_messages",
            "lookup_user",
            "tts",
            "image_generator",
            "join_vc",
            "more_tools",
        )
    }
    if extra_tools:
        tools.update(extra_tools)
    bot = SimpleNamespace(
        tools=tools,
        user=SimpleNamespace(id=1),
        _is_admin=lambda user_id: user_id == 1,
        _shell_whitelist=set(),
        _control={
            "tools_enabled": True,
            "disabled_tools": [],
            "native_tool_calls": True,
            "emoji_context_enabled": True,
        },
        _conversation_watch={},
        _emoji_grid_shown={},
        _tool_breaker=ToolCircuitBreaker(failure_threshold=999, recovery_seconds=0),
    )
    bot._compatible_tool_names = DameCurieBot._compatible_tool_names.__get__(bot)
    bot._native_tools_enabled = DameCurieBot._native_tools_enabled.__get__(bot)
    bot._directly_addressed = DameCurieBot._directly_addressed.__get__(bot)
    bot._conversation_watch_active = DameCurieBot._conversation_watch_active.__get__(bot)
    bot._is_short_live_turn = DameCurieBot._is_short_live_turn.__get__(bot)
    bot._lean_chat_turn = DameCurieBot._lean_chat_turn.__get__(bot)
    bot._turn_tool_names = DameCurieBot._turn_tool_names.__get__(bot)
    bot._tools_for_turn = DameCurieBot._tools_for_turn.__get__(bot)
    bot._tool_system_prompt = DameCurieBot._tool_system_prompt.__get__(bot)
    bot._build_openai_tools = DameCurieBot._build_openai_tools.__get__(bot)
    return bot


def _msg(content, *, mentions=None, watch_followup=False):
    msg = SimpleNamespace(
        content=content,
        channel=SimpleNamespace(id=99),
        mentions=list(mentions or []),
        guild=None,
        reference=None,
    )
    if watch_followup:
        msg._watch_followup = True
    return msg


def _tool_names(bot, message, content, platform="discord"):
    payload = DameCurieBot._build_openai_tools(
        bot, platform, message=message, content=content
    )
    return {item["function"]["name"] for item in payload}


def test_lean_chat_turn_is_gone():
    bot = _live_bot()
    assert DameCurieBot._lean_chat_turn(bot, _msg("wyd"), "wyd") is False
    bot._control["lean_chat_tools"] = True
    assert DameCurieBot._lean_chat_turn(bot, _msg("wyd"), "wyd") is False


def test_disabled_tools_still_hidden():
    bot = _live_bot()
    bot._control["disabled_tools"] = ["shell", "youtube", "image_generator"]
    content = "run a shell command"
    names = _tool_names(bot, _msg(content), content)
    assert "shell" not in names
    assert "youtube" not in names
    assert "image_generator" not in names
    assert "send_message" in names
    prompt = DameCurieBot._tool_system_prompt(
        bot, "discord", message=_msg(content), content=content
    )
    catalog = prompt.split("## Tool contract")[0]
    assert "shell" not in catalog
    assert "youtube" not in catalog
    assert "image_generator" not in catalog


def test_website_instructions_follow_the_shell_catalog() -> None:
    """Keep authoring rules available during work without priming ordinary chat for code."""
    bot = _live_bot({"site_status": FakeTool()})
    msg = _msg("hello")
    msg.author = SimpleNamespace(id=2)
    for native in (True, False):
        bot._control["native_tool_calls"] = native
        chat = bot._tool_system_prompt(message=msg)
        assert "DAME_CURIE_SITE_DIR" not in chat
        assert "site_status" in chat and "publisher" in chat
        assert "Never describe an action instead of doing it" in chat
        msg.author.id = 1
        work = bot._tool_system_prompt(message=msg)
        assert "DAME_CURIE_SITE_DIR" in work and "Never poll it" in work
        assert "Sites are the work you are judged on" not in work
        assert "report something broken, reproduce it and fix it" not in work
        msg.author.id = 2


def test_tool_directory_leads_to_the_authorized_schema() -> None:
    """The directory can describe a tool without enabling it before discovery."""
    bot = _live_bot()
    bot.tools["more_tools"] = MoreToolsTool(bot)
    bot._message_tool_platform = DameCurieBot._message_tool_platform.__get__(bot)
    bot.tools["update_server_prompt"] = UpdateServerPromptTool(bot)
    bot._control["disabled_tools"] = ["send_meme"]
    msg = _msg("prompt")
    msg.author = SimpleNamespace(id=1)
    token = TOOL_GROUPS_CONTEXT.set(set())
    try:
        for native in (True, False):
            bot._control["native_tool_calls"] = native
            directory = bot._tool_system_prompt(message=msg).split("## Tool contract")[0]
            assert "workflow -> update_server_prompt" in directory
            assert "send_meme" not in directory
        bot._control["native_tool_calls"] = True
        assert "update_server_prompt" not in _tool_names(bot, msg, msg.content)
        result = asyncio.run(bot.tools["more_tools"].execute(msg, group="workflow"))
        assert result == "workflow tools for the next call: update_server_prompt."
        tools = bot._build_openai_tools(message=msg)
        update = next(t["function"] for t in tools if t["function"]["name"] == "update_server_prompt")
        assert "server_id" not in update["parameters"]["required"]
        assert "text" in update["parameters"]["required"]
        msg.author.id = 2
        denied = asyncio.run(bot.tools["more_tools"].execute(msg, group="workflow"))
        assert "No tools in group 'workflow'" in denied
        assert "update_server_prompt" not in _tool_names(bot, msg, msg.content)
        assert "update_server_prompt" not in bot._tool_system_prompt(message=msg).split("## Tool contract")[0]
    finally:
        TOOL_GROUPS_CONTEXT.reset(token)


def test_plugin_directory_requires_an_available_tool() -> None:
    """Advertise plugins only to a caller with a tool in the group."""
    bot = _live_bot()
    msg = _msg("tools")
    msg.author = SimpleNamespace(id=2)
    bot.plugin_manager = SimpleNamespace(
        get_available_tools=lambda user_id, platform: {"example": FakeTool()} if user_id == 2 else {}
    )
    token = TOOL_GROUPS_CONTEXT.set(set())
    try:
        assert "plugins -> enabled plugins" in bot._tool_system_prompt(message=msg)
        bot._control["disabled_tools"] = ["example"]
        assert "plugins ->" not in bot._tool_system_prompt(message=msg)
        bot._control["disabled_tools"] = []
        msg.author.id = 3
        assert "plugins ->" not in bot._tool_system_prompt(message=msg)
    finally:
        TOOL_GROUPS_CONTEXT.reset(token)


def test_empty_discovery_does_not_disable_more_tools_for_other_turns() -> None:
    """An empty group is a valid result, even after five consecutive lookups."""
    bot = _live_bot()
    bot._tool_breaker = ToolCircuitBreaker()
    bot.tools["more_tools"] = MoreToolsTool(bot)
    bot._message_tool_platform = DameCurieBot._message_tool_platform.__get__(bot)
    msg = _msg("tools")
    msg.author = SimpleNamespace(id=2)
    for _ in range(5):
        token = TOOL_GROUPS_CONTEXT.set(set())
        try:
            result = asyncio.run(DameCurieBot._execute_tool_by_name(
                bot, msg, "more_tools", {"group": "plugins"}, disabled=set(), compatible={"more_tools"}
            ))
            assert "No tools in group 'plugins'" in result
        finally:
            TOOL_GROUPS_CONTEXT.reset(token)
    assert not bot._tool_breaker.is_open("more_tools")


def test_short_live_turn_for_watch_followup_not_hard_ping():
    bot = _live_bot()
    bot._control["short_turn_skip_enabled"] = True
    watch = _msg("dont be like him max", watch_followup=True)
    ping = _msg("wyd", mentions=[bot.user])
    assert DameCurieBot._is_short_live_turn(bot, watch, "dont be like him max") is True
    assert DameCurieBot._is_short_live_turn(bot, ping, "wyd") is False


def test_emoji_grid_skipped_unless_asked():
    bot = _live_bot()
    bot._emoji_grid_media = AsyncMock(return_value={"b64": "abcd" * 20})

    async def run():
        quiet = SimpleNamespace(guild=object(), content="wyd")
        assert await DameCurieBot._maybe_emoji_grid(bot, quiet, "1") is None
        assert bot._emoji_grid_media.await_count == 0
        asked = SimpleNamespace(guild=object(), content="what emoji can you use")
        item = await DameCurieBot._maybe_emoji_grid(bot, asked, "1")
        assert item is not None
        assert bot._emoji_grid_media.await_count == 1

    asyncio.run(run())
