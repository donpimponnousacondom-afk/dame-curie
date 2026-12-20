"""Drive the real foreground handler with synthetic transport and context fixtures."""

import asyncio
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
import json
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import discord
import pytest

from bot import DameCurieBot, TokenBudgetTracker
from bot_tools import MoreToolsTool, SendFileTool, SendMessageTool
from control_defaults import DEFAULT_CONTROL
from error_reporting import FailureNotices
from smoke_runtime import _NoticeInput
from provider_telemetry import CallMetrics
from providers import OpenAICompatibleProvider, ProviderIncompleteResponseError, ProviderResult
from turn_budget import TurnBudgetExceeded, current_foreground_turn
from response_observability import DeliveryMeasurements, FOOTER_MARKER, HARNESS_OPEN, RunningBuild, harness_block
from tool_schemas import CORE_TOOL_NAMES, TOOL_DISCOVERY_GROUPS, TOOL_PARAMETERS, build_openai_tools


class Channel:
    id = 100
    guild = SimpleNamespace(id=9)

    def __init__(self):
        self.sent = []
        self.stop_after = None

    async def send(self, content=None, **kwargs):
        if self.stop_after is not None and len(self.sent) >= self.stop_after:
            return None
        assert len(content or "") <= 2000
        sent = SimpleNamespace(
            id=1000 + len(self.sent), channel=self, content=content, kwargs=kwargs
        )
        self.sent.append(sent)
        return sent


class Message:
    id = 7
    author = SimpleNamespace(id=7, bot=False, display_name="root")
    content = "hello"
    reference = None

    def __init__(self):
        self.channel = Channel()
        self.guild = self.channel.guild

    async def reply(self, content=None, **kwargs):
        reference = discord.MessageReference(
            message_id=int(self.id), channel_id=self.channel.id, guild_id=self.guild.id,
        )
        return await self.channel.send(content, reference=reference, **kwargs)


@pytest.fixture
def measured_call():
    return CallMetrics(
        call_id="A",
        provider="provider.example",
        endpoint="primary",
        model="model-A",
        input_tokens=123,
        output_tokens=50,
        reasoning_tokens=10,
        input_source="provider",
        output_source="provider",
        elapsed_ms=2000,
        ttft_ms=125,
        ttft_estimated=False,
        stream=True,
        attempt=1,
        output_bytes=160,
    )


@pytest.fixture
def foreground_bot():
    bot = SimpleNamespace(
        _control={"max_tool_iterations": 3, "footer_format": "{{MODEL}} {{TTFT}}"},
        config=SimpleNamespace(ENABLE_IMAGE_INPUT=False, OPENAI_MAX_TOKENS=1000),
        bot_name="Curie",
        user=SimpleNamespace(id=42),
        tools={},
        memory=SimpleNamespace(record_summary_link=Mock()),
        _delivery_measurements=DeliveryMeasurements(),
        _replying_channels=set(),
        _active_requests={},
        _active_request_user={},
        _message_snapshots={},
        _message_update_state={},
        _current_progress_by_channel={},
        _last_bot_reply={},
        _token_tracker=TokenBudgetTracker(),
        _failure_notices=FailureNotices(),
        _check_sleep_gate=AsyncMock(return_value=True),
        _begin_inflight_context=lambda message, content: {"message_ids": set()},
        _enter_live_typing=AsyncMock(),
        _exit_live_typing=AsyncMock(),
        _directly_addressed=lambda message: False,
        _arm_conversation_watch=Mock(),
        _record_rem_event=AsyncMock(),
        _is_short_live_turn=lambda *args: False,
        _extract_media=AsyncMock(return_value=([], [])),
        _extract_embeds=AsyncMock(return_value=[]),
        _extract_linked_media=AsyncMock(return_value=[]),
        _ensure_reply_chain_resolved=AsyncMock(return_value=""),
        _iter_resolved_reply_chain=lambda message: [],
        _reply_media_message_id=lambda *args: None,
        _should_use_cached_media_context=lambda *args: False,
        _current_binary_media=lambda media: [],
        _format_media_summary=lambda *args: "",
        _message_carries_media=lambda message: False,
        _cache_media_context=Mock(),
        _message_update_fingerprint=lambda message: (),
        _message_media_fingerprint=lambda message: (),
        _progress_enabled=lambda guild: False,
        _progress_servers_off=set(),
        _build_messages=AsyncMock(return_value=[{"role": "user", "content": "hello"}]),
        _build_openai_tools=lambda *args, **kwargs: [],
        _select_tool_protocol=lambda tools: (False, []),
        _acquire_ai_slot=AsyncMock(),
        _release_ai_slot=AsyncMock(),
        _ensure_reasoning_trace=AsyncMock(),
        _render_custom_emojis=lambda text, guild: text,
        _extract_stickers_from_text=lambda text, guild: (text, []),
        _reply_typing=lambda *args, **kwargs: nullcontext(),
        _respect_slowmode=AsyncMock(),
        _mark_bot_sent=Mock(),
        add_message_to_memory=AsyncMock(),
        _mark_inbox_announced=AsyncMock(),
        _end_inflight_context=Mock(),
        _tick_media_context=Mock(),
        _flush_deferred_context_extraction=Mock(),
    )

    async def refresh(context, *args):
        return args

    bot._apply_inflight_refresh = refresh
    bot._wait_for_late_embeds = AsyncMock(side_effect=lambda message, content: message)
    bot._message_tool_platform = MethodType(DameCurieBot._message_tool_platform, bot)
    bot._compatible_tool_names = MethodType(DameCurieBot._compatible_tool_names, bot)
    bot._turn_tool_names = MethodType(DameCurieBot._turn_tool_names, bot)
    bot._preserve_input_actor = DameCurieBot._preserve_input_actor
    for name in (
        "_native_calls_from",
        "_usage_from",
        "_send_with_slowmode",
    ):
        setattr(bot, name, MethodType(getattr(DameCurieBot, name), bot))
    bot._split_response = DameCurieBot._split_response
    return bot


@pytest.fixture
def raw_update_foreground(foreground_bot):
    bot = object.__new__(DameCurieBot)
    bot.__dict__.update(vars(foreground_bot))
    bot._connection = SimpleNamespace(user=foreground_bot.user)
    bot._message_tool_platform = MethodType(DameCurieBot._message_tool_platform, bot)
    bot._compatible_tool_names = MethodType(DameCurieBot._compatible_tool_names, bot)
    bot._turn_tool_names = MethodType(DameCurieBot._turn_tool_names, bot)
    bot._inflight_context = {}
    bot._provider_rounds_active = 0
    bot._media_context = {}
    bot._recent_users = {}
    bot._blacklist = set()
    bot._is_admin = lambda user_id: False
    bot._update_recent_users = Mock()
    bot._load_control = Mock()
    for name in (
        "_begin_inflight_context", "_end_inflight_context", "_apply_inflight_refresh",
        "_wait_for_late_embeds", "_message_update_fingerprint", "_message_media_fingerprint",
    ):
        delattr(bot, name)
    bot._send_with_slowmode = MethodType(DameCurieBot._send_with_slowmode, bot)
    message = Message()
    message.embeds = []
    bot.get_channel = lambda channel_id: message.channel

    async def build_messages(current, content, **kwargs):
        if bot._build_messages.await_count == 1:
            await bot.on_raw_message_edit(SimpleNamespace(
                cached_message=message, message_id=message.id, channel_id=message.channel.id,
                data={"content": "edited request", "embeds": [{"title": "late preview"}]},
            ))
        return [{"role": "user", "content": bot._message_memory_content(current)}]

    bot._build_messages = AsyncMock(side_effect=build_messages)
    return bot, message


@pytest.mark.parametrize("cached_proxy", [False, True])
def test_notice_update_builds_with_actor_and_refreshed_poster_snapshot(
    raw_update_foreground, measured_call, cached_proxy
):
    """An in-flight rebuild must not substitute the notice poster for its actor."""
    bot, notice = raw_update_foreground
    operator = notice.author
    poster = SimpleNamespace(id=bot.user.id, bot=True, display_name="Dame")
    notice.author = poster
    injected = _NoticeInput(notice, operator)
    bot._is_admin = lambda user_id: user_id == operator.id
    bot.config.ENABLE_IMAGE_INPUT = True
    image_url = "https://synthetic.example/updated.png"
    image = {"is_image": True, "b64": "c3ludGhldGlj", "mime_type": "image/png"}
    bot._extract_context_media = AsyncMock(return_value=[image])
    bot._format_media_summary = Mock(return_value="refreshed visual")
    bot._current_binary_media = lambda media: []

    async def build_messages(current, content, *, has_media, media_summary):
        """Inspect the real refresh boundary without booting unrelated RAG machinery."""
        assert current.author is operator
        assert current.notice_author is poster
        assert bot._is_admin(current.author.id)
        if bot._build_messages.await_count == 1:
            await bot.on_raw_message_edit(SimpleNamespace(
                cached_message=injected if cached_proxy else notice,
                message_id=notice.id, channel_id=notice.channel.id,
                data={
                    "content": "edited notice",
                    "embeds": [{"title": "late preview", "image": {"url": image_url}}],
                },
            ))
        else:
            assert content == current.content == "edited notice"
            assert current.embeds[0].title == "late preview"
            assert has_media is True
            assert media_summary == "refreshed visual"
            assert bot._format_media_summary.call_args.args == ([image], [image])
        return [{"role": "user", "content": f"actor={current.author.id}: {content}"}]

    bot._build_messages = AsyncMock(side_effect=build_messages)
    bot._generate_response = AsyncMock(return_value=ProviderResult("Answer", metrics=measured_call))
    bot._dispatch_tool_calls = AsyncMock(return_value=("Answer", [], []))
    asyncio.run(bot._handle_message(injected))

    assert bot._build_messages.await_count == 2
    bot._extract_context_media.assert_awaited_once()
    assert bot._extract_context_media.call_args.args[0].embeds[0].image.url == image_url
    bot._generate_response.assert_awaited_once()
    prompt = bot._generate_response.call_args.args[0]
    assert prompt == [{"role": "user", "content": f"actor={operator.id}: edited notice"}]
    assert bot._generate_response.call_args.kwargs["media"] == [image]
    assert bot._dispatch_tool_calls.call_args.args[0].author is operator
    refreshed = bot._message_snapshots[str(notice.id)]
    assert refreshed.author is operator
    assert refreshed.notice_author is poster
    assert refreshed.content == "edited notice"
    assert notice.content == "hello" and notice.embeds == []
    assert len(notice.channel.sent) == 1


def configure_dispatch(bot, *, expand_catalog=False, native_continuations=False):
    tool = SendMessageTool(bot)
    more_tools = MoreToolsTool(bot) if expand_catalog else None

    async def dispatch(
        message, response, *, native_tool_calls=None, response_metrics=None, **kwargs
    ):
        results = []
        paired_calls = []
        paired_results = []
        if native_continuations:
            bot._observed_turns.append(current_foreground_turn())
        for call in native_tool_calls or []:
            function = call["function"]
            if function["name"] == "send_message":
                result = await tool.execute(
                    message,
                    _response_metrics=response_metrics,
                    **json.loads(function["arguments"]),
                )
                results.append("Tool send_message: " + result)
            elif function["name"] == "more_tools" and more_tools is not None:
                arguments = json.loads(function["arguments"])
                result = await more_tools.execute(message, **arguments)
                result = "Tool more_tools: " + ("synthetic paired result " * 1000 if not paired_results else result)
                results.append(result)
                paired_calls.append(call)
                paired_results.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": result}
                )
            elif function["name"] == "no_response":
                results.append("Tool no_response: __NO_RESPONSE__")
            elif function["name"] == "react":
                results.append("Tool react: Reacted")
            else:
                results.append("Tool web_search: synthetic result")
                if native_continuations:
                    paired_calls.append(call)
                    paired_results.append({"role": "tool", "tool_call_id": call["id"], "content": results[-1]})
        if paired_calls:
            bot._last_native_followup_messages = [
                {"role": "assistant", "content": str(response), "tool_calls": paired_calls},
                *paired_results,
            ]
        # Like the real dispatch, return the text unchanged.
        return str(response), results, []

    bot._dispatch_tool_calls = AsyncMock(side_effect=dispatch)


TEXT_TOOL_CALL = '{"name": "send_message", "arguments": {"content": "hola"}}'
HELLO_REPLY = (
    'Present, Sir. You called "hello" like a man checking whether the '
    "machine is still plugged in."
)


def tool_call(name, **arguments):
    return {
        "id": "tool-1",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


@pytest.mark.parametrize("delivery", ["file_caption", "plain_final", "file_then_final"])
def test_foreground_raw_update_preserves_file_and_final_reply(
    raw_update_foreground, measured_call, delivery
):
    async def scenario():
        bot, message = raw_update_foreground
        file_tool = SendFileTool(bot)
        file_results = []
        calls = []
        if delivery != "plain_final":
            calls.append(tool_call(
                "send_file", filename="result.txt", content="synthetic artifact", caption="Here is the result",
            ))
        if delivery == "file_then_final":
            calls.append(tool_call("web_search", query="synthetic followup"))
        responses = [ProviderResult("Final answer", tool_calls=calls, metrics=measured_call)]
        if delivery == "file_then_final":
            responses.append(ProviderResult("Final answer", metrics=measured_call))

        async def dispatch(current, response, *, native_tool_calls=None, **kwargs):
            results = []
            for call in native_tool_calls or []:
                function = call["function"]
                if function["name"] == "send_file":
                    result = await file_tool.execute(current, **json.loads(function["arguments"]))
                    file_results.append(result)
                    results.append("Tool send_file: " + result)
                else:
                    assert function["name"] == "web_search"
                    results.append("Tool web_search: synthetic result")
            return str(response), results, []

        bot._dispatch_tool_calls = AsyncMock(side_effect=dispatch)
        bot._generate_response = AsyncMock(side_effect=responses)
        await bot._handle_message(message)

        assert bot._build_messages.await_count == 2
        refreshed = bot._dispatch_tool_calls.call_args.args[0]
        assert refreshed.content == "edited request"
        assert refreshed.embeds[0].title == "late preview"
        prompt = bot._generate_response.call_args_list[0].args[0][0]["content"]
        assert "edited request" in prompt and "late preview" in prompt
        assert message.content == "hello" and message.embeds == []
        assert bot._generate_response.await_count == len(responses)
        assert len(message.channel.sent) == (2 if delivery == "file_then_final" else 1)
        for sent in message.channel.sent:
            reference = sent.kwargs["reference"].to_message_reference_dict()
            assert str(reference["message_id"]) == str(message.id)
            assert str(reference["channel_id"]) == str(message.channel.id)
        if delivery != "plain_final":
            assert file_results[0].startswith("__FILE_SENT__")
            assert "__CAPTION_SENT__" in file_results[0]
            attachment = message.channel.sent[0]
            assert attachment.content == "Here is the result"
            assert attachment.kwargs["file"].filename == "result.txt"
            assert attachment.kwargs["file"].fp.getvalue() == b"synthetic artifact"
        if delivery != "file_caption":
            final = message.channel.sent[-1]
            assert final.kwargs.get("file") is None
            assert final.content.startswith("Final answer\n")
            assert final.content.endswith(FOOTER_MARKER)
            assert bot._delivery_measurements.lookup("100", str(final.id))[1] is measured_call

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "mode",
    [
        "plain", "beside_update", "repeat_update", "beside_no_response", "ack_alone", "cleanup_empty", "blank_followup", "limit_cleanup_empty", "terminal", "followup", "followup_incomplete", "empty_followup", "incomplete",
        "beside_final_send", "beside_silent", "early_update_refused", "beside_disabled",
        "expanded_catalog", "expanded_catalog_overflow",
        "incomplete_partial", "incomplete_truncated", "reasoning_only", "incomplete_empty",
        "configured_output_64000", "configured_output_omitted",
        "native_continuations_unlimited", "native_continuations_limited", "native_round_limit",
        "zero_rounds", "silent_round_limit", "attempts_exhausted",
        "deadline", "upstream_timeout", "cancelled",
    ],
)
def test_real_foreground_handler_preserves_producing_call(
    foreground_bot, measured_call, mode, monkeypatch, caplog
):
    async def scenario():
        bot, message = foreground_bot, Message()
        first = measured_call
        second = replace(first, call_id="B", model="model-B", ttft_ms=777)
        expand_catalog = mode in {"expanded_catalog", "expanded_catalog_overflow"}
        if expand_catalog:
            descriptions = {
                name: name for name in CORE_TOOL_NAMES.union(*TOOL_DISCOVERY_GROUPS.values())
                if name in TOOL_PARAMETERS
            }
            bot.tools = {
                name: SimpleNamespace(get_description=lambda name=name: descriptions[name])
                for name in descriptions
            }
            from context_tokens import prompt_tokens, schema_tokens
            from tool_schemas import TOOL_TAIL_NEWEST_GROUP_TOKENS, message_tokens

            bare_tokens = schema_tokens(build_openai_tools(bot.tools))
            target = 34000 if mode == "expanded_catalog_overflow" else 24000
            padding = max(0, (target - bare_tokens + len(bot.tools) - 1) // len(bot.tools))
            for name in descriptions:
                descriptions[name] += " " + "123" * padding
            bot._control["prompt_context_tokens"] = 32000
            bot._build_openai_tools = MethodType(DameCurieBot._build_openai_tools, bot)
            bot._select_tool_protocol = MethodType(DameCurieBot._select_tool_protocol, bot)
            bot._native_tools_enabled = MethodType(DameCurieBot._native_tools_enabled, bot)
            bot._is_admin = lambda user_id: True
            bot._shell_whitelist = set()
            bot._reply_parent = lambda current: None
            personality = "Protected personality sentinel\n## Tool contract\nKeep this personality."
            server = "Server-specific instructions: ## Tool contract\nKeep this server instruction."
            bot._build_messages = AsyncMock(side_effect=lambda *args, **kwargs: [
                {"role": "system", "content": personality},
                {"role": "system", "content": server},
                {"role": "system", "content": DameCurieBot._tool_system_prompt(bot, message=message)},
                {"role": "user", "content": "Protected live input sentinel"},
            ])
            budget_spy = Mock(wraps=DameCurieBot._apply_prompt_budget)
            monkeypatch.setattr(DameCurieBot, "_apply_prompt_budget", budget_spy)
        configure_dispatch(
            bot, expand_catalog=expand_catalog,
            native_continuations=mode in {"native_continuations_unlimited", "native_continuations_limited", "native_round_limit"},
        )
        flushed_turns = []
        bot._flush_deferred_context_extraction.side_effect = (
            lambda channel: flushed_turns.append(current_foreground_turn())
        )
        if mode == "deadline":
            bot._control["turn_deadline_seconds"] = 1
            bot._generate_response = Mock(
                side_effect=lambda *args, **kwargs: asyncio.sleep(2)
            )
        elif mode in {"configured_output_64000", "configured_output_omitted"}:
            bot._control["turn_output_token_budget"] = 1
            bot.config.OPENAI_MAX_TOKENS = 64000 if mode == "configured_output_64000" else None
            bot._is_short_live_turn = lambda *args: True
            bot.ai_provider = OpenAICompatibleProvider(
                base_url="https://provider.example/v1", model="model-A",
                max_tokens=bot.config.OPENAI_MAX_TOKENS,
            )
            responses = [ProviderResult("configured output unchanged", metrics=first)]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode in {"native_continuations_unlimited", "native_continuations_limited", "native_round_limit"}:
            assert "turn_generation_attempt_budget" not in DEFAULT_CONTROL
            bot._control["max_tool_iterations"] = 4 if mode == "native_round_limit" else 20
            if mode == "native_continuations_limited":
                bot._control["turn_generation_attempt_budget"] = 12
            bot._observed_turns = []
            provider_tools = [{"type": "function", "function": {
                "name": "web_search", "description": "Synthetic native search",
                "parameters": TOOL_PARAMETERS["web_search"],
            }}]
            bot._build_openai_tools = Mock(return_value=provider_tools)
            bot._select_tool_protocol = Mock(return_value=(False, provider_tools))
            bot.ai_provider = OpenAICompatibleProvider(
                base_url="https://provider.example/v1", model="model-A", retry_attempts=1,
            )
            bot.ai_provider.available = True
            session = MagicMock(closed=False)
            http_responses = []
            for index in range(14):
                assistant = {"role": "assistant", "content": "final answer after 13 tool continuations"}
                if index < 13:
                    call = tool_call("web_search", query=f"query {index}")
                    call["id"] = f"search-{index}"
                    assistant = {"role": "assistant", "content": "", "tool_calls": [call]}
                response = MagicMock(status=200, headers={"Content-Type": "application/json"})
                response.__aenter__ = AsyncMock(return_value=response)
                response.__aexit__ = AsyncMock(return_value=None)
                response.json = AsyncMock(return_value={
                    "model": "model-A",
                    "choices": [{"message": assistant, "finish_reason": "tool_calls" if index < 13 else "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                })
                http_responses.append(response)
            session.post.side_effect = http_responses
            bot.ai_provider._session = session
            bot._generate_response = AsyncMock(wraps=bot.ai_provider.generate_response)
        elif mode == "attempts_exhausted":
            bot._generate_response = AsyncMock(
                side_effect=TurnBudgetExceeded("provider_attempts")
            )
        elif mode == "upstream_timeout":
            bot._generate_response = AsyncMock(
                side_effect=TimeoutError("synthetic upstream timeout")
            )
        elif mode == "cancelled":
            bot._generate_response = AsyncMock(side_effect=asyncio.CancelledError())
        elif mode in {
            "incomplete", "incomplete_partial", "incomplete_truncated", "reasoning_only", "incomplete_empty"
        }:
            partial = (
                " ".join(f"segment-{index:04d}" for index in range(2000 if mode == "incomplete_truncated" else 1200))
                + " UNDELIVERED-TAIL"
                if mode in {"incomplete", "incomplete_partial", "incomplete_truncated"}
                else "private reasoning sentinel"
                if mode == "reasoning_only"
                else " \n "
            )
            incomplete = ProviderIncompleteResponseError(
                partial_content=partial,
                finish_reason="length",
                usage={
                    "input_tokens": 123,
                    "output_tokens": 50,
                    "reasoning_tokens": 10,
                },
                metrics=first,
                classification=(
                    "reasoning_only" if mode == "reasoning_only" else "output_token_limit"
                ),
            )
            if mode == "incomplete_partial":
                message.channel.stop_after = 1
            bot._generate_response = AsyncMock(side_effect=incomplete)
        elif mode == "plain":
            responses = [ProviderResult("plain answer", metrics=first)]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "beside_update":
            bot.tools = {"web_search": SimpleNamespace()}
            responses = [
                ProviderResult("Looking it up now.", tool_calls=[tool_call("web_search", query="news")], metrics=first),
                ProviderResult("Here is the answer.", metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
            # Record what the channel showed when each dispatch started.
            dispatch_effect = bot._dispatch_tool_calls.side_effect
            seen_at_dispatch = []

            async def recording_dispatch(*args, **kwargs):
                seen_at_dispatch.append([sent.content for sent in message.channel.sent])
                return await dispatch_effect(*args, **kwargs)

            bot._dispatch_tool_calls.side_effect = recording_dispatch
        elif mode == "beside_disabled":
            bot.tools = {"web_search": SimpleNamespace()}
            bot._control["disabled_tools"] = ["web_search"]
            responses = [
                ProviderResult("Looking it up now.", tool_calls=[tool_call("web_search", query="news")], metrics=first),
                ProviderResult("Search is off here.", metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
            dispatch_effect = bot._dispatch_tool_calls.side_effect
            seen_at_dispatch = []

            async def recording_dispatch(*args, **kwargs):
                seen_at_dispatch.append([sent.content for sent in message.channel.sent])
                return await dispatch_effect(*args, **kwargs)

            bot._dispatch_tool_calls.side_effect = recording_dispatch
        elif mode == "beside_silent":
            responses = [
                ProviderResult("nice one", tool_calls=[tool_call("react", emoji="fire")], metrics=first),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "early_update_refused":
            bot.tools = {"web_search": SimpleNamespace()}
            responses = [
                ProviderResult("Looking it up now.", tool_calls=[tool_call("web_search", query="news")], metrics=first),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
            channel_send = message.channel.send
            refused = []

            async def refusing_send(content=None, **kwargs):
                if not refused:
                    refused.append(content)
                    raise discord.HTTPException(
                        SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions"
                    )
                return await channel_send(content, **kwargs)

            message.channel.send = refusing_send
        elif mode == "beside_final_send":
            responses = [
                ProviderResult(
                    "Here you go.",
                    tool_calls=[tool_call("web_search", query="news"), tool_call("send_message", content="the answer")],
                    metrics=first,
                ),
                ProviderResult("", metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "repeat_update":
            responses = [
                ProviderResult("Here it is.", tool_calls=[tool_call("web_search", query="news")], metrics=first),
                ProviderResult("Here it is.", metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "ack_alone":
            responses = [
                ProviderResult("", tool_calls=[tool_call("send_message", content="on it")], metrics=first),
                ProviderResult("", metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "beside_no_response":
            responses = [
                ProviderResult(
                    "I will stay quiet.",
                    tool_calls=[tool_call("web_search", query="news"), tool_call("no_response")],
                    metrics=first,
                ),
                ProviderResult("", metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "silent_round_limit":
            bot._control["max_tool_iterations"] = 1
            responses = [
                ProviderResult(
                    "", tool_calls=[tool_call("no_response"), tool_call("web_search", query="news")],
                    metrics=first,
                ),
                ProviderResult("", tool_calls=[tool_call("web_search", query="more")], metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "zero_rounds":
            bot._control["max_tool_iterations"] = 0
            responses = [
                ProviderResult("", tool_calls=[tool_call("web_search", query="news")], metrics=first),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "blank_followup":
            responses = [
                ProviderResult("", tool_calls=[tool_call("web_search", query="news")], metrics=first),
                ProviderResult(" ", metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "limit_cleanup_empty":
            bot._control["max_tool_iterations"] = 1
            responses = [
                ProviderResult("", tool_calls=[tool_call("web_search", query="news")], metrics=first),
                ProviderResult("<system-reminder>internal</system-reminder>", metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "cleanup_empty":
            # A tool call written as text is not executed (root, 1 November
            # 2026: native tool calls only); it reaches Discord as text.
            responses = [ProviderResult(TEXT_TOOL_CALL, metrics=first)]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode == "terminal":
            responses = [
                ProviderResult(
                    "",
                    # Root, 1 November 2026: a final reply that contains
                    # "checking" was taken for a promise and posted twice.
                    tool_calls=[tool_call("send_message", content=HELLO_REPLY)],
                    metrics=first,
                )
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        elif mode in {"followup", "followup_incomplete"}:
            responses = [
                ProviderResult(
                    "",
                    # send_message next to a [returns output] tool: the
                    # result brings the model back for a follow-up answer.
                    tool_calls=[tool_call("send_message", content="checking"), tool_call("web_search", query="test")],
                    metrics=first,
                ),
                ProviderResult("finished answer", metrics=second),
            ]
            if mode == "followup_incomplete":
                incomplete = ProviderIncompleteResponseError(
                    partial_content="provider follow-up partial",
                    finish_reason="length",
                    usage={
                        "input_tokens": 222,
                        "output_tokens": 60,
                        "reasoning_tokens": 15,
                    },
                    metrics=second,
                    classification="output_token_limit",
                )
                responses[1] = incomplete
            bot._generate_response = AsyncMock(side_effect=responses)
        elif expand_catalog:
            calls = [
                {
                    "id": f"expand-{group}",
                    "type": "function",
                    "function": {
                        "name": "more_tools",
                        "arguments": json.dumps({"reasoning": "Inspect this tool group.", "group": group}),
                    },
                }
                for group in TOOL_DISCOVERY_GROUPS if group != "plugins"
            ]
            responses = [
                ProviderResult("expand the catalog", tool_calls=calls, metrics=first),
                ProviderResult("catalog expanded", metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        else:
            responses = [
                ProviderResult(
                    "partial answer",
                    tool_calls=[tool_call("web_search", query="test")],
                    metrics=first,
                ),
                ProviderResult("", metrics=second),
            ]
            bot._generate_response = AsyncMock(side_effect=responses)
        if mode == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await DameCurieBot._handle_message(bot, message)
            assert not message.channel.sent
        else:
            await DameCurieBot._handle_message(bot, message)
        assert flushed_turns == [None]
        flag = "empty final response after an earlier delivery"
        # The empty answer after the final send of "beside_final_send" is
        # flagged so its rate can be measured.
        assert (flag in caplog.text) is (mode == "beside_final_send")
        if mode == "ack_alone":
            # send_message ends the turn whatever its words: no second model
            # call follows an "on it".
            assert bot._generate_response.await_count == 1
            assert len(message.channel.sent) == 1
            assert message.channel.sent[0].content.startswith("on it")
            return
        if mode == "beside_disabled":
            # A disabled tool gives no early update: the channel was empty
            # when the dispatch started.
            assert seen_at_dispatch[0] == []
            assert message.channel.sent[-1].content.startswith("Search is off here.")
            return
        if mode == "beside_silent":
            # Text next to only silent calls is the reply: a quote-reply with
            # the footer, from one model call.
            assert bot._generate_response.await_count == 1
            assert len(message.channel.sent) == 1
            assert message.channel.sent[0].content.startswith("nice one")
            assert message.channel.sent[0].content.endswith(FOOTER_MARKER)
            assert "reference" in message.channel.sent[0].kwargs
            return
        if mode == "early_update_refused":
            # Discord refused the update: no tool ran, and the stop notice
            # states the cause.
            assert refused == ["Looking it up now."]
            assert not bot._dispatch_tool_calls.await_args_list
            assert [sent.content for sent in message.channel.sent] == [
                harness_block(
                    "Stopped: the progress update could not be posted "
                    "(403 Forbidden (error code: 0): Missing Permissions)."
                )
            ]
            assert (
                "failed: the tool loop stopped: the progress update could not be posted. "
                "Cause: HTTPException: 403 Forbidden (error code: 0): Missing Permissions."
            ) in bot._failure_notices.pending("100")[1]
            return
        if mode == "beside_final_send":
            # Text beside a final send_message is no update; the answer posts once.
            assert bot._generate_response.await_count == 2
            assert len(message.channel.sent) == 1
            assert message.channel.sent[0].content.startswith("the answer")
            return
        if mode == "beside_no_response":
            # A chosen silence stays silent: no progress update, no notice.
            assert message.channel.sent == []
            return
        if mode == "repeat_update":
            # A final answer equal to the update is not posted twice and is
            # not reported as missing.
            assert [sent.content for sent in message.channel.sent] == ["Here it is."]
            return
        if mode == "beside_update":
            # Text next to tool calls is posted before the calls run, then the
            # final reply.
            assert seen_at_dispatch[0] == ["Looking it up now."]
            assert message.channel.sent[0].content == "Looking it up now."
            assert message.channel.sent[1].content.startswith("Here is the answer.")
            assert len(message.channel.sent) == 2
            return
        if mode == "blank_followup":
            # A tool round followed by a blank answer is stated, not silent.
            assert [sent.content for sent in message.channel.sent] == [
                harness_block("No reply: my final response was empty."),
            ]
            assert (
                "- Your reply to message 7 failed: your final response after the tools was empty. "
                "The channel got an error reply."
            ) in bot._failure_notices.pending("100")[1]
            return
        if mode in ("limit_cleanup_empty", "cleanup_empty"):
            # Root, 1 November 2026: no cleanup removes injected context tags.
            # No text is turned into a tool call. The text reaches Discord as
            # the model wrote it.
            assert len(message.channel.sent) == 1
            assert message.channel.sent[0].content.startswith(
                TEXT_TOOL_CALL
                if mode == "cleanup_empty"
                else "<system-reminder>internal</system-reminder>"
            )
            return
        if mode == "silent_round_limit":
            # She chose silence; the stop still reaches her next prompt.
            assert bot._generate_response.await_count == 2
            assert message.channel.sent == []
            assert (
                "failed: the tool loop stopped: the tool round limit (1) was reached with "
                "1 tool call(s) not run. The channel got no error reply."
            ) in bot._failure_notices.pending("100")[1]
            return
        if mode == "zero_rounds":
            # The stop notice names the failure once; the empty reply only
            # gets its public text.
            assert [sent.content for sent in message.channel.sent] == [
                harness_block("Stopped: the tool round limit (0) was reached with 1 tool call(s) not run."),
                harness_block("No reply: my final response was empty."),
            ]
            notices = bot._failure_notices.pending("100")[1]
            assert notices.count("- Your reply to message 7 failed") == 1
            assert "failed: the tool loop stopped: the tool round limit (0) was reached" in notices
            return
        if mode == "native_round_limit":
            # Four rounds run, the fifth response still asks for a tool: the
            # stop and the empty reply are both stated, not silent.
            assert session.post.call_count == 5
            assert [sent.content for sent in message.channel.sent] == [
                harness_block("Stopped: the tool round limit (4) was reached with 1 tool call(s) not run."),
            ]
            assert (
                "failed: the tool loop stopped: the tool round limit (4) was reached"
                in bot._failure_notices.pending("100")[1]
            )
            return
        if mode in {"native_continuations_unlimited", "native_continuations_limited"}:
            expected_posts = 14 if mode == "native_continuations_unlimited" else 12
            assert session.post.call_count == expected_posts
            assert len(bot._observed_turns) == expected_posts
            turn = bot._observed_turns[0]
            assert all(observed is turn for observed in bot._observed_turns)
            assert turn.attempts == expected_posts
            assert turn.attempt_limit == (None if mode == "native_continuations_unlimited" else 12)
            assert current_foreground_turn() is None
            assert not bot._replying_channels
            assert not bot._active_requests
            assert not bot._active_request_user
            assert bot._end_inflight_context.called
            for index, request in enumerate(session.post.call_args_list):
                assert request.args == ("https://provider.example/v1/chat/completions",)
                assert "max_tokens" not in request.kwargs["json"]
                if index:
                    assert any(item["role"] == "tool" for item in request.kwargs["json"]["messages"])
            assert len(message.channel.sent) == 1
            if mode == "native_continuations_unlimited":
                sent = message.channel.sent[0]
                assert sent.content.startswith("final answer after 13 tool continuations")
                assert sent.content.endswith(FOOTER_MARKER)
                final_metrics = bot._dispatch_tool_calls.call_args.kwargs["response_metrics"]
                assert final_metrics.model == "model-A"
                assert bot._delivery_measurements.lookup("100", str(sent.id))[1] is final_metrics
            else:
                assert "provider-attempt allowance exhausted" in message.channel.sent[0].content
                http_responses[12].json.assert_not_awaited()
            return
        if mode in {
            "incomplete", "incomplete_partial", "incomplete_truncated", "followup_incomplete",
            "reasoning_only", "incomplete_empty",
            "attempts_exhausted", "deadline", "upstream_timeout", "cancelled",
        }:
            expected_generations = 2 if mode == "followup_incomplete" else 1
            assert bot._generate_response.call_count == expected_generations
            if mode != "deadline":
                assert bot._generate_response.await_count == expected_generations
            if mode == "followup_incomplete":
                assert bot._dispatch_tool_calls.await_count == 1
            else:
                assert not bot._dispatch_tool_calls.await_args_list
            assert current_foreground_turn() is None
            assert not bot._replying_channels
            assert "100" not in bot._active_requests
            assert "100" not in bot._active_request_user
            assert bot._end_inflight_context.called
            if mode in {"incomplete", "incomplete_partial", "incomplete_truncated"}:
                assert bot._token_tracker._prompt_tokens == 123
                assert bot._token_tracker._completion_tokens == 50
                assert bot._token_tracker._total_tokens == 0
                assert incomplete.partial_content == partial[:16 * 1024]
                assert incomplete.partial_content_truncated == (mode == "incomplete_truncated")
                assert incomplete.finish_reason == "length"
                assert message.channel.sent[0].content.startswith(
                    HARNESS_OPEN + "INCOMPLETE RESPONSE:"
                )
                assert bot._delivery_measurements.lookup(
                    "100", str(message.channel.sent[0].id)
                )[1] is first
                assistant_memory = [
                    call.args[1]
                    for call in bot.add_message_to_memory.call_args_list
                    if call.args[1].get("author_is_bot")
                ]
                assistant_events = [
                    call for call in bot._record_rem_event.call_args_list
                    if call.args[1] == "assistant"
                ]
                # One row per Discord message (root, 1 November 2026): the
                # gateway stores delivered chunks; the bot stores only the
                # note of an incomplete delivery.
                assert all(item["message_id"].startswith("bot_delivery_note:") for item in assistant_memory)
                assert len(assistant_events) == 1
                if mode == "incomplete":
                    assert len(message.channel.sent) > 1
                    assert any(
                        "UNDELIVERED-TAIL" in sent.content
                        for sent in message.channel.sent
                    )
                    assert message.channel.sent[-1].content.endswith(FOOTER_MARKER)
                    assert "model-A" in message.channel.sent[-1].content
                    assert "125ms" in message.channel.sent[-1].content
                    assert all(
                        bot._delivery_measurements.lookup("100", str(sent.id))[1]
                        is first
                        for sent in message.channel.sent
                    )
                    assert assistant_memory == []
                elif mode == "incomplete_truncated":
                    assert "visible partial text was also truncated" in message.channel.sent[0].content
                    assert len(message.channel.sent) > 1
                    assert all("UNDELIVERED-TAIL" not in sent.content for sent in message.channel.sent)
                    assert "visible partial text was also truncated" in assistant_events[0].args[2]
                else:
                    sent = message.channel.sent[0]
                    assert len(message.channel.sent) == 1
                    assert "UNDELIVERED-TAIL" not in sent.content
                    assert len(assistant_memory) == 1
                    assert assistant_memory[0]["message_id"] == f"bot_delivery_note:{sent.id}"
                    assert assistant_memory[0]["content"].startswith("[Delivery incomplete: 1 of ")
                    assert "UNDELIVERED-TAIL" not in assistant_memory[0]["content"]
                    assert "UNDELIVERED-TAIL" not in assistant_events[0].args[2]
                    assert "Delivery incomplete" in assistant_events[0].args[2]
            elif mode == "followup_incomplete":
                assert incomplete.partial_content == "provider follow-up partial"
                assert incomplete.finish_reason == "length"
                assert bot._token_tracker._prompt_tokens == 222
                assert bot._token_tracker._completion_tokens == 60
                assert bot._token_tracker._total_tokens == 0
                assert len(message.channel.sent) == 2
                assert message.channel.sent[0].content.startswith("checking")
                assert (
                    "failed: the provider response after the tools was incomplete. "
                    "Cause: ProviderIncompleteResponseError"
                ) in bot._failure_notices.pending("100")[1]
                sent = message.channel.sent[1]
                assert sent.content.startswith(HARNESS_OPEN + "INCOMPLETE RESPONSE:")
                # Her partial text follows the harness block, plain.
                assert "executed.\n```\nprovider follow-up partial" in sent.content
                assert sent.content.endswith(FOOTER_MARKER)
                assert "model-B" in sent.content and "777ms" in sent.content
                assert bot._delivery_measurements.lookup("100", str(sent.id))[1] is second
                assistant_memory = [
                    call.args[1]
                    for call in bot.add_message_to_memory.call_args_list
                    if call.args[1].get("author_is_bot")
                ]
                # The delivered reply is stored by the gateway, not as a copy.
                assert assistant_memory == []
                assistant_events = [
                    call for call in bot._record_rem_event.call_args_list
                    if call.args[1] == "assistant"
                ]
                assert len(assistant_events) == 1
                assert assistant_events[0].args[2] == harness_block(
                    "INCOMPLETE RESPONSE: The provider stopped at the output-token limit. "
                    "No tool calls from this response were executed."
                ) + "\nprovider follow-up partial"
            elif mode == "reasoning_only":
                assert len(message.channel.sent) == 1
                assert message.channel.sent[0].content.startswith(HARNESS_OPEN + "The provider returned reasoning without a usable answer.")
                assert "private reasoning sentinel" not in message.channel.sent[0].content
                assert message.channel.sent[0].content.endswith(FOOTER_MARKER)
                notices = bot._failure_notices.pending("100")[1]
                assert "failed: the provider response was incomplete. Cause: ProviderIncompleteResponseError" in notices
                assert "private reasoning sentinel" not in notices
                assert bot._delivery_measurements.lookup(
                    "100", str(message.channel.sent[0].id)
                )[1] is first
            elif mode == "incomplete_empty":
                assert len(message.channel.sent) == 1
                assert message.channel.sent[0].content.startswith(HARNESS_OPEN + "The provider stopped at the output-token limit")
                assert "INCOMPLETE RESPONSE" not in message.channel.sent[0].content
                assert message.channel.sent[0].content.endswith(FOOTER_MARKER)
            elif mode == "attempts_exhausted":
                assert "provider-attempt allowance exhausted" in message.channel.sent[0].content
                assert "No additional provider attempt" in message.channel.sent[0].content
            elif mode == "deadline":
                assert "foreground turn deadline" in message.channel.sent[0].content.lower()
                assert "No further model requests were made" in message.channel.sent[0].content
            elif mode == "upstream_timeout":
                assert all(
                    "foreground turn deadline" not in sent.content.lower()
                    for sent in message.channel.sent
                )
            return
        if expand_catalog:
            budget_calls = budget_spy.call_args_list
            expanded_tools = max((call.args[2] for call in budget_calls), key=len)
            core_tools = budget_calls[0].args[2]
            expanded_schema_tokens = schema_tokens(expanded_tools)
            assert {
                tool["function"]["name"] for tool in core_tools
            } == CORE_TOOL_NAMES.intersection(bot.tools) - {"save_lesson"}
            assert prompt_tokens(bot._control) == 32000
            if mode == "expanded_catalog_overflow":
                assert 33000 <= expanded_schema_tokens < 36000
                assert bot._generate_response.await_count == 1
                assert bot._dispatch_tool_calls.await_count == 1
                assert "exceed the prompt budget" in message.channel.sent[-1].content
                assert "the prompt did not fit" in bot._failure_notices.pending("100")[1]
                return
            assert bot._generate_response.await_count == 2
            assert bot._dispatch_tool_calls.await_count == 2
            followup_call = bot._generate_response.call_args_list[1]
            followup_messages = followup_call.args[0]
            followup_tools = followup_call.kwargs["tools"]
            assert followup_tools == expanded_tools
            assert {tool["function"]["name"] for tool in followup_tools} == set(bot.tools) - {"save_lesson"}
            followup_tokens = schema_tokens(followup_tools) + sum(map(message_tokens, followup_messages))
            assert followup_tokens <= prompt_tokens(bot._control) + TOOL_TAIL_NEWEST_GROUP_TOKENS
            assert followup_messages[0]["content"] == personality
            assert followup_messages[1]["content"] == server
            assert followup_messages[2]["content"].startswith("## Tools\n")
            assert "send_message" in followup_messages[2]["content"]
            assert "inbox_list" in followup_messages[2]["content"]
            assert followup_messages[3]["content"] == "Protected live input sentinel"
            assistant_calls = next(
                item for item in followup_messages if item.get("role") == "assistant"
            )
            paired_results = [
                item for item in followup_messages if item.get("role") == "tool"
            ]
            assert {call["id"] for call in assistant_calls["tool_calls"]} == {
                item["tool_call_id"] for item in paired_results
            }
            assert max(len(item["content"]) for item in paired_results) >= 20000
            assert sum(map(message_tokens, [assistant_calls, *paired_results])) <= TOOL_TAIL_NEWEST_GROUP_TOKENS
            assert bot._generate_response.call_args.kwargs["tools"] == followup_tools
            # The text next to the first tool call is posted at once as a
            # progress update; the final reply follows with its footer.
            assert len(message.channel.sent) == 2
            assert message.channel.sent[0].content == "expand the catalog"
            assert bot._delivery_measurements.lookup(
                "100", str(message.channel.sent[1].id)
            )[1] is second
            return
        assert bot._generate_response.await_count == len(responses)
        if mode == "empty_followup":
            # The text next to the tool call is posted as a progress update
            # without a footer; the empty follow-up is stated, not silent.
            assert [sent.content for sent in message.channel.sent] == [
                "partial answer",
                harness_block("No reply: my final response was empty."),
            ]
            assert (
                "- Your reply to message 7 failed: your final response after the tools was empty. "
                "The channel got an error reply."
            ) in bot._failure_notices.pending("100")[1]
            return
        if mode in {"configured_output_64000", "configured_output_omitted"}:
            call = bot._generate_response.call_args
            assert not {"max_tokens", "temperature", "model", "disable_reasoning", "prefer_fallback"} & call.kwargs.keys()
            payload = bot.ai_provider._request_payload(bot.ai_provider._endpoints[0], call.args[0])
            if mode == "configured_output_64000":
                assert payload["max_tokens"] == bot.config.OPENAI_MAX_TOKENS == 64000
            else:
                assert "max_tokens" not in payload
                assert bot.config.OPENAI_MAX_TOKENS is None
            assert current_foreground_turn() is None
        assert message.channel.sent
        assert all(
            "something broke" not in sent.content for sent in message.channel.sent
        )
        expected = [first, second] if mode == "followup" else [first]
        assert len(message.channel.sent) == len(expected)
        for sent, metrics in zip(message.channel.sent, expected):
            assert sent.content.endswith(FOOTER_MARKER)
            assert metrics.model in sent.content
            assert bot._delivery_measurements.lookup("100", str(sent.id))[1] is metrics
        dispatches = bot._dispatch_tool_calls.call_args_list
        assert dispatches[0].kwargs["response_metrics"] is first
        if mode == "followup":
            assert dispatches[1].kwargs["response_metrics"] is second
        for call in bot.add_message_to_memory.call_args_list:
            assert FOOTER_MARKER not in call.args[1]["content"]
            # One row per Discord message (root, 1 November 2026).
            assert not str(call.args[1].get("message_id", "")).startswith(
                ("bot_reply:", "bot_send_message:", "bot_update:")
            )
        for call in bot._record_rem_event.call_args_list:
            assert FOOTER_MARKER not in call.args[2]

    asyncio.run(scenario())


def test_sticker_only_send_preserves_empty_clean_chunk_and_registers_once(
    measured_call,
):
    async def scenario():
        bot = SimpleNamespace(
            _control={},
            bot_name="Curie",
            _delivery_measurements=DeliveryMeasurements(),
            _extract_stickers_from_text=lambda text, guild: ("", ["sticker"]),
        )
        message = Message()
        tool = SendMessageTool(bot)
        tool._chunks = lambda text, limit: [] if not text else [text]
        result = await tool.execute(
            message, content="sticker:wave", _response_metrics=measured_call
        )
        assert result == "__MESSAGE_SENT__\n"
        assert len(message.channel.sent) == 1
        sent = message.channel.sent[0]
        assert sent.content == ""
        assert sent.kwargs["stickers"] == ["sticker"]
        assert (
            bot._delivery_measurements.lookup("100", str(sent.id))[1] is measured_call
        )
        assert len(bot._delivery_measurements.records) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("command", ["version", "footer status", "help"])
def test_multichar_prefix_commands_and_help_fit_discord(command):
    async def scenario():
        bot = SimpleNamespace(
            _control={},
            command_prefix="!!",
            _is_admin=lambda uid: True,
            _running_build=RunningBuild(
                "a" * 40, "branch", "date", "subject", False, "start", "3.14"
            ),
        )
        bot._handle_footer_command = MethodType(DameCurieBot._handle_footer_command, bot)
        message = Message()
        message.content = "!!" + command
        await DameCurieBot._handle_command(bot, message)
        assert message.channel.sent
        assert not any(
            "Something went wrong" in sent.content for sent in message.channel.sent
        )
        text = "\n".join(sent.content for sent in message.channel.sent)
        assert {
            "version": "Provenance: checkout at boot",
            "footer status": "Footer: on",
            "help": "!!footer",
        }[command] in text
        assert all(len(sent.content) <= 2000 for sent in message.channel.sent)

    asyncio.run(scenario())


@pytest.mark.parametrize("image_enabled", [True, False])
def test_a_failed_extraction_is_in_her_prompt_and_sends_no_file_to_see_image(
    foreground_bot, measured_call, image_enabled
):
    """Root, 1 December 2026: she sees why the attachments are missing."""
    bot, message = foreground_bot, Message()
    bot.config.ENABLE_IMAGE_INPUT = image_enabled
    file_url = "https://cdn.discordapp.com/attachments/1/2/report.pdf"
    image_url = "https://cdn.discordapp.com/attachments/1/3/cat.png"
    message.attachments = [
        SimpleNamespace(filename="report.pdf", content_type="application/pdf", url=file_url),
        SimpleNamespace(filename="cat.png", content_type="image/png", url=image_url),
        SimpleNamespace(filename="note.ogg", content_type="audio/ogg", url="https://cdn.example/note.ogg"),
        SimpleNamespace(filename="clip.mp4", content_type="video/mp4", url="https://cdn.example/clip.mp4"),
    ]
    bot._extract_media = AsyncMock(side_effect=ValueError("synthetic parse failure"))
    bot._message_carries_media = lambda current: True
    bot._payload_attr_list = DameCurieBot._payload_attr_list
    bot._format_media_summary = DameCurieBot._format_media_summary
    bot._generate_response = AsyncMock(return_value=ProviderResult("Answer", metrics=measured_call))
    bot._dispatch_tool_calls = AsyncMock(return_value=("Answer", [], []))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    summary = bot._build_messages.call_args.kwargs["media_summary"]
    assert summary.startswith(
        "The harness could not read the attachments, embeds and linked media of this "
        "message (ValueError: synthetic parse failure). None of them is in your prompt."
    )
    assert file_url not in summary
    if image_enabled:
        assert summary.endswith(f"fetch it with see_image (one URL at a time): {image_url}")
    else:
        assert "see_image" not in summary


def test_a_failed_download_does_not_stop_the_linked_media_retry(foreground_bot, measured_call):
    """A failed attachment keeps its link out of skip_urls (Sol, PR #59 round 3)."""
    bot, message = foreground_bot, Message()
    url = "https://cdn.discordapp.com/attachments/1/3/cat.png"
    failed = DameCurieBot._media_item(
        b64="", mime_type="image/png", filename="cat.png", is_image=False,
        message_id=message.id, url=url,
    )
    failed["error"] = "RuntimeError: 404 Not Found"
    bot._extract_media = AsyncMock(return_value=([], [failed]))
    bot._format_media_summary = DameCurieBot._format_media_summary
    bot._generate_response = AsyncMock(return_value=ProviderResult("Answer", metrics=measured_call))
    bot._dispatch_tool_calls = AsyncMock(return_value=("Answer", [], []))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert url not in bot._extract_linked_media.call_args.kwargs["skip_urls"]


@pytest.mark.parametrize("route", ["normal", "progress", "send_message"])
def test_summary_includes_every_confirmed_chunk(
    tmp_path: Path, foreground_bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """The gateway can store the reply after delivery without a Discord reference."""
    from rag_memory import RAGMemoryManager

    async def run() -> None:
        """Exercise all three delivery paths against an isolated transcript."""
        message = Message()
        bot = foreground_bot
        bot.memory = RAGMemoryManager(str(tmp_path))
        await bot.memory.add_to_channel_memory("100", {
            "message_id": "7", "guild_id": "9", "author_id": "7", "content": "Boat name?",
        })
        result = "Oregano. " + "x" * 2200 + " Final correction is Thyme."
        if route == "send_message":
            await SendMessageTool(bot).execute(message, content=result)
        else:
            if route == "progress":
                bot._progress_enabled = lambda guild: True
                progress = AsyncMock()

                async def transition(text: str, *, on_delivered: Callable[[object], None]) -> bool:
                    """Replace the existing Discord placeholder with the first chunk."""
                    on_delivered(await message.channel.send(text))
                    return True

                progress.transition_to_final = AsyncMock(side_effect=transition)
                monkeypatch.setattr("bot._make_tool_progress", lambda message: progress)
            bot._generate_response = AsyncMock(return_value=ProviderResult(result))
            configure_dispatch(bot)
            await DameCurieBot._handle_message(bot, message)
            if route == "progress":
                progress.transition_to_final.assert_awaited_once()
        assert len(message.channel.sent) == 2
        for sent in message.channel.sent:
            await bot.memory.add_to_channel_memory("100", {
                "message_id": str(sent.id), "guild_id": "9", "author_id": "42",
                "author_is_bot": True, "content": sent.content,
            })
        callback = AsyncMock(return_value='{"recap":[],"facts":[]}')
        bot.memory._ltm_summarizer_fn = callback
        await bot.memory.summarize_recent_to_ltm()
        text = callback.await_args.args[0]
        assert "Oregano" in text and "Thyme" in text
        assert text.count('"reply_to":"7"') == 2
        bot.memory._db.close()

    asyncio.run(run())


def test_uncaptioned_voice_note_reaches_chat_without_an_image_retry(
    raw_update_foreground: tuple[DameCurieBot, Message], measured_call: CallMetrics,
) -> None:
    """A voice-only Discord turn still needs a text reply when the model cannot listen."""
    bot, message = raw_update_foreground
    url = "https://cdn.example/voice-message.ogg"
    message.content = ""
    message.attachments = [
        SimpleNamespace(filename="voice-message.ogg", duration=37, waveform=b"sample", content_type="audio/ogg", url=url)
    ]
    bot.ai_provider = SimpleNamespace(model="vision")
    bot._control.update(process_audio=True, audio_input_disabled_models=["vision"])
    # Use the real attachment handling and media summary on this turn.
    for name in ("_message_carries_media", "_extract_media", "_current_binary_media", "_format_media_summary"):
        delattr(bot, name)
    bot._read_attachment_bytes = AsyncMock(return_value=b"recording")
    bot._build_messages = AsyncMock(return_value=[{"role": "user", "content": "voice message"}])
    bot._generate_response = AsyncMock(return_value=ProviderResult("Please send the words.", metrics=measured_call))
    bot._dispatch_tool_calls = AsyncMock(return_value=("Please send the words.", [], []))
    asyncio.run(DameCurieBot._handle_message(bot, message))
    bot._read_attachment_bytes.assert_not_awaited()
    summary = bot._build_messages.call_args.kwargs["media_summary"]
    assert "see_image" not in summary and url in summary and "Direct audio input was off" in summary
    assert bot._build_messages.call_args.kwargs["has_media"] is False
    assert bot._generate_response.await_count == 1
    assert bot._generate_response.call_args.kwargs["media"] == []
    assert any("Please send the words." in sent.content for sent in message.channel.sent)
