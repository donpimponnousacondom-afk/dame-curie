import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from error_reporting import FailureNotices, PUBLIC_ERROR_TEXT
from provider_telemetry import CallMetrics
from response_observability import (
    DEFAULT_FOOTER_FORMAT,
    FOOTER_MARKER,
    HARNESS_OPEN,
    TURN_INPUT,
    DeliveryMeasurements,
    RunningBuild,
    footer_template_error,
    format_debug,
    harness_block,
    prepare_delivery,
    record_delivery,
    render_footer,
    strip_footer,
)


@pytest.fixture
def metrics():
    return CallMetrics(
        call_id="call-one",
        provider="provider.example",
        endpoint="primary",
        model="model-one",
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


class Channel:
    def __init__(self, channel_id=100, fail_after=None):
        self.id = channel_id
        self.guild = SimpleNamespace(id=9)
        self.sent = []
        self.fail_after = fail_after

    async def send(self, content=None, **kwargs):
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise RuntimeError("synthetic send failure")
        sent = SimpleNamespace(id=1000 + len(self.sent), channel=self, content=content)
        self.sent.append(sent)
        return sent


class Message:
    def __init__(self, channel=None, content="hello"):
        self.channel = channel or Channel()
        self.guild = self.channel.guild
        self.author = SimpleNamespace(id=7, display_name="root", bot=False)
        self.id = 7
        self.content = content
        self.reference = None
        self.attachments = []
        self.embeds = []
        self.stickers = []
        self.mentions = []

    async def reply(self, content=None, **kwargs):
        return await self.channel.send(content, **kwargs)


def fake_bot(**kwargs):
    return SimpleNamespace(
        _failure_notices=FailureNotices(),
        _control=kwargs.pop("_control", {}),
        _delivery_measurements=DeliveryMeasurements(),
        bot_name="Dame Curie",
        user=SimpleNamespace(id=42),
        **kwargs,
    )


class RecordingObserver:
    """Stands in for the optional smoke observer."""

    def __init__(self):
        self.token = object()
        self.started = []
        self.delivered_calls = []
        self.finished = []

    def start(self, input_id, channel_id, task):
        self.started.append((input_id, channel_id, task))
        return self.token

    def delivered(self, input_id, channel_id, message_id, notice=False):
        self.delivered_calls.append((input_id, channel_id, message_id))

    def finish(self, input_id, channel_id, returned, token):
        self.finished.append((input_id, channel_id, returned, token))


def test_broken_observer_cannot_cost_a_delivery(metrics):
    class BrokenObserver(RecordingObserver):
        def delivered(self, input_id, channel_id, message_id, notice=False):
            raise RuntimeError("observer down")

    bot = fake_bot(_turn_observer=BrokenObserver())
    registry = bot._delivery_measurements = DeliveryMeasurements()
    token = TURN_INPUT.set("4242")
    try:
        record_delivery(bot, Channel(100), SimpleNamespace(id=11), metrics)
    finally:
        TURN_INPUT.reset(token)
    assert registry.lookup("100", "11") is not None


def test_run_queued_reply_forwards_unchanged_without_an_observer():
    from bot import DameCurieBot

    async def scenario():
        async def handle(message, content):
            return "answer"

        bot = SimpleNamespace(_handle_message=handle)
        message = SimpleNamespace(id=77, channel=SimpleNamespace(id=100))
        return await DameCurieBot._run_queued_reply(bot, message, "hi")

    assert asyncio.run(scenario()) == "answer"


@pytest.mark.parametrize(
    "template",
    ["", "   ", "x" * 301, "a\nb", "a\r", "a\u2028b", "{{UNKNOWN}}", FOOTER_MARKER],
)
def test_invalid_footer_template(template):
    assert footer_template_error(template)


@pytest.mark.parametrize("bad", [None, {}, 123, "\n", "{{BAD}}", "x" * 301])
def test_persisted_bad_format_falls_back(metrics, bad):
    bot = fake_bot(_control={"footer_format": bad})
    clean, wire = prepare_delivery(bot, "answer", metrics)
    assert clean == ["answer"]
    assert wire == [
        "answer\n" + render_footer(DEFAULT_FOOTER_FORMAT, metrics, bot.bot_name)
    ]


def test_registry_channel_exact_reply_eviction_and_no_call(metrics):
    bot = fake_bot()
    registry = bot._delivery_measurements = DeliveryMeasurements(limit=2)
    first = Channel(100)
    second = Channel(200)
    record_delivery(bot, first, SimpleNamespace(id=1), metrics)
    record_delivery(bot, second, SimpleNamespace(id=2), replace(metrics, model="other"))
    assert "model-one" in format_debug(registry, "100")
    assert "Measured bot message: 1 (channel 100)" in format_debug(registry, "100")
    assert "No measurements" in format_debug(registry, "100", "2")
    record_delivery(bot, first, SimpleNamespace(id=3), None)
    assert registry.lookup("100")[0] == "1"
    record_delivery(bot, first, SimpleNamespace(id=4), metrics)
    assert registry.lookup("100", "1") is None
    record_delivery(bot, first, SimpleNamespace(id=4), None, replace=True)
    assert registry.lookup("100") is None


def test_targeted_send_registers_destination(metrics):
    from bot_tools import SendMessageTool

    async def scenario():
        destination = Channel(200)
        bot = fake_bot(get_channel=lambda cid: destination)
        message = Message(Channel(100))
        await SendMessageTool(bot).execute(
            message,
            content="cross channel",
            channel_id="200",
            _response_metrics=metrics,
        )
        assert bot._delivery_measurements.lookup("100") is None
        assert bot._delivery_measurements.lookup("200") is not None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "edit_fails,send_fails", [(False, False), (True, False), (True, True)]
)
def test_progress_registers_only_actual_success(metrics, edit_fails, send_fails):
    from tool_progress import ToolProgress

    async def scenario():
        bot = fake_bot()
        message = Message(Channel(fail_after=0 if send_fails else None))
        posted = SimpleNamespace(
            id=33,
            edit=AsyncMock(side_effect=RuntimeError("gone") if edit_fails else None),
        )
        progress = ToolProgress(message)
        progress._posted = posted
        callbacks = []
        done = asyncio.Event()

        def delivered(sent):
            callbacks.append(sent.id)
            record_delivery(bot, message.channel, sent, metrics)
            done.set()

        settled = await progress.transition_to_final("answer", on_delivered=delivered)
        assert settled is not (edit_fails and send_fails)
        if send_fails:
            assert bot._delivery_measurements.lookup("100") is None
            assert not done.is_set()
            assert callbacks == []
        else:
            assert done.is_set()
            expected = 1000 if edit_fails else 33
            assert callbacks == [expected]
            assert bot._delivery_measurements.lookup("100")[0] == str(expected)

    asyncio.run(scenario())


def test_footer_commands_auth_validation_and_static_replies(
    metrics, monkeypatch, tmp_path
):
    import response_observability as observability
    from bot import DameCurieBot

    writes = []
    atomic_write = observability._atomic_json_write_sync

    def write(path, control):
        writes.append((path, dict(control)))
        atomic_write(path, control)

    monkeypatch.setattr(observability, "_atomic_json_write_sync", write)

    async def scenario():
        bot = fake_bot(
            _is_admin=lambda uid: uid == 7,
            config=SimpleNamespace(DATA_DIR=str(tmp_path), DAME_CURIE_PROMPTS_DIR=""),
            command_prefix="!",
            _ai_concurrency=2,
            _sync_audio_input_flags=lambda: None,
            _conversation_watch_enabled=lambda: True,
        )
        bot._load_control = lambda force: DameCurieBot._load_control(bot, force=force)
        message = Message()
        record_delivery(bot, message.channel, SimpleNamespace(id=999), metrics)
        await DameCurieBot._handle_footer_command(bot, message, "disable")
        assert bot._control["footer_enabled"] is False
        await DameCurieBot._handle_footer_command(bot, message, "enable")
        assert bot._control["footer_enabled"] is True
        await DameCurieBot._handle_footer_command(
            bot, message, "format {{MODEL}} {{CONTEXT}}"
        )
        assert bot._control["footer_format"] == "{{MODEL}} {{CONTEXT}}"
        await DameCurieBot._handle_footer_command(bot, message, "format " + "x" * 301)
        message.author.id = 8
        await DameCurieBot._handle_footer_command(bot, message, "off")
        assert message.channel.sent[-1].content.startswith(HARNESS_OPEN + "not authorized\n")
        await DameCurieBot._handle_footer_command(bot, message, "status")
        assert "Footer: on" in message.channel.sent[-1].content
        assert FOOTER_MARKER not in message.channel.sent[0].content
        assert message.channel.sent[1].content.endswith(
            "\nTTFT - | TPS -" + FOOTER_MARKER + "\n```"
        )
        assert all(
            sent.content.endswith("\n- -" + FOOTER_MARKER + "\n```")
            and sent.content.startswith(HARNESS_OPEN)
            for sent in message.channel.sent[2:-1]
        )
        assert message.channel.sent[-1].content.startswith(HARNESS_OPEN + "Footer: on\n")
        assert message.channel.sent[-1].content.endswith("- -" + FOOTER_MARKER + "\n```")
        assert message.channel.sent[-1].content.count("```") == 2
        assert bot._delivery_measurements.lookup("100")[0] == "999"
        assert len(writes) == 3

    asyncio.run(scenario())


def test_debug_command_exact_reference_and_version_are_unmeasured(metrics):
    from bot import DameCurieBot

    async def scenario():
        build = RunningBuild(
            "a" * 40, "branch", "date", "subject", False, "start", "3.14.4"
        )
        bot = fake_bot(
            _is_admin=lambda uid: uid == 7, command_prefix="!", _running_build=build
        )
        message = Message(content="!debug")
        record_delivery(bot, message.channel, SimpleNamespace(id=999), metrics)
        await DameCurieBot._handle_command(bot, message)
        assert "message: 999" in message.channel.sent[-1].content
        message.reference = SimpleNamespace(message_id=123, channel_id=100)
        await DameCurieBot._handle_command(bot, message)
        assert "No measurements" in message.channel.sent[-1].content
        message.reference = SimpleNamespace(message_id=999, channel_id=200)
        await DameCurieBot._handle_command(bot, message)
        assert "must be in this channel" in message.channel.sent[-1].content
        message.content = "!version"
        await DameCurieBot._handle_command(bot, message)
        assert "Provenance: checkout at boot" in message.channel.sent[-1].content
        assert all(
            sent.content.startswith(HARNESS_OPEN) and sent.content.endswith("\n```")
            and FOOTER_MARKER not in sent.content
            for sent in message.channel.sent[:-1]
        )
        assert message.channel.sent[-1].content == (
            HARNESS_OPEN + build.format() + "\nTTFT - | TPS -" + FOOTER_MARKER + "\n```"
        )
        assert len(bot._delivery_measurements.records) == 1
        bot._control["footer_enabled"] = False
        await DameCurieBot._handle_command(bot, message)
        assert message.channel.sent[-1].content == harness_block(build.format())
        message.content = "!debug"
        message.author.id = 8
        await DameCurieBot._handle_command(bot, message)
        assert message.channel.sent[-1].content == harness_block("not authorized")

    asyncio.run(scenario())


@pytest.fixture
def runtime_provider():
    from providers import OpenAICompatibleProvider

    provider = OpenAICompatibleProvider(
        base_url="https://private-user:private-pass@loaded.example/secret-path?token=secret-query#secret-fragment",
        model="loaded-model",
        max_tokens=100,
        temperature=0.6,
        api_key="secret-api-key",
        extra_headers={"X-Private": "secret-header"},
        extra_body={"private": "secret-body"},
    )
    provider.initialize = AsyncMock(side_effect=AssertionError("unexpected probe"))
    provider.generate_response = AsyncMock(side_effect=AssertionError("unexpected inference"))
    return provider


def test_debug_fences_every_chunk_and_neutralizes_embedded_fences(runtime_provider):
    from bot import DameCurieBot

    async def scenario():
        runtime_provider._endpoints[0] = replace(
            runtime_provider._endpoints[0], model="```embedded``` " * 300
        )
        bot = fake_bot(
            _is_admin=lambda uid: True, command_prefix="!", ai_provider=runtime_provider,
            _split_response=DameCurieBot._split_response,
        )
        message = Message(content="!debug")
        await DameCurieBot._handle_command(bot, message)
        assert len(message.channel.sent) > 1
        for sent in message.channel.sent:
            assert sent.content.startswith(HARNESS_OPEN) and sent.content.endswith("\n```")
            assert sent.content.count("```") == 2
            assert len(sent.content) <= 2000
            assert FOOTER_MARKER not in sent.content

    asyncio.run(scenario())


@pytest.mark.parametrize("enabled", [True, False])
def test_fenced_report_bounds_footer_hygiene_and_embedded_fences(enabled):
    from bot import DameCurieBot

    bot = fake_bot(_control={"footer_enabled": enabled, "footer_format": "```" * 100})
    clean, wire = prepare_delivery(
        bot,
        "Subject: ```example```\n" * 200,
        None,
        DameCurieBot._split_response,
        unmeasured=True,
        code_block=True,
    )
    assert len(wire) > 1
    assert all(len(chunk) <= 2000 for chunk in wire)
    assert all(chunk.startswith(HARNESS_OPEN) and chunk.endswith("\n```") for chunk in wire)
    assert all(chunk.count("```") == 2 for chunk in wire)
    assert sum(FOOTER_MARKER in chunk for chunk in wire) == int(enabled)
    assert [strip_footer(chunk, self_authored=True) for chunk in wire] == clean
    assert [strip_footer(chunk, self_authored=False) for chunk in wire] == wire
    if enabled:
        assert len(wire[-1].splitlines()[-2]) <= 300
        assert not wire[-1].splitlines()[-2].startswith("-# ")


@pytest.mark.parametrize("fail_followup", [False, True, "read"])
def test_background_producing_call_survives_string_recovery_without_error_borrow(
    metrics, fail_followup
):
    from jobs import BackgroundJob, run_background_job
    from providers import ProviderResult

    async def scenario():
        message = Message()
        job = BackgroundJob(
            id="job", guild_id="9", channel_id="100", user_id="7", goal="test", context=""
        )
        manager = SimpleNamespace(
            get=lambda job_id: job,
            runtime=lambda job_id: {"message": message, "channel": message.channel},
            mark=lambda job_id, **updates: vars(job).update(updates),
            cleanup_runtime=lambda job_id: None,
        )
        if fail_followup:
            call = {"id": "tool", "function": {"name": "web_search", "arguments": "{}"}}
            responses = [
                ProviderResult("", tool_calls=[call], metrics=metrics),
                RuntimeError("synthetic failure"),
            ]
            dispatched = [("", ["Tool web_search: found things"])]
        else:
            # A tool call written as text stays text (root, 1 November 2026).
            text = '{"name": "send_message", "arguments": {}} ' + "x" * 3460
            responses = [ProviderResult(text, metrics=metrics)]
            dispatched = [(text, [])]
        bot = fake_bot(
            bg_jobs=manager,
            config=SimpleNamespace(),
            memory=SimpleNamespace(get_server_prompt=lambda server_id: None),
            _get_personality=lambda: "Synthetic personality",
            _message_tool_platform=lambda message: "discord",
            _tool_system_prompt=lambda *args, **kwargs: "",
            _build_openai_tools=lambda *args, **kwargs: [],
            _select_tool_protocol=lambda tools: (False, []),
            _acquire_ai_slot=AsyncMock(),
            _release_ai_slot=AsyncMock(),
            _generate_response=AsyncMock(side_effect=responses),
            _native_calls_from=(
                Mock(side_effect=RuntimeError("synthetic read failure"))
                if fail_followup == "read"
                else lambda response: response.tool_calls
            ),
            _dispatch_tool_calls=AsyncMock(side_effect=dispatched),
        )
        await run_background_job(bot, "job")
        if fail_followup == "read":
            # A failure to read the tool calls stops the job with its cause.
            assert not bot._dispatch_tool_calls.await_args_list
            assert "reading tool calls failed at step 1" in str(job.progress)
        else:
            kwargs = bot._dispatch_tool_calls.call_args.kwargs
            assert kwargs["response_metrics"] is metrics
        assert message.channel.sent
        if fail_followup:
            assert message.channel.sent[-1].content == PUBLIC_ERROR_TEXT
            assert job.status == "error"
            assert not bot._delivery_measurements.records
            assert all(
                FOOTER_MARKER not in sent.content for sent in message.channel.sent
            )
        else:
            assert bot._dispatch_tool_calls.call_args.args[1] == text
            assert "native_tool_calls" not in bot._dispatch_tool_calls.call_args.kwargs
            assert len(message.channel.sent) > 1
            assert message.channel.sent[-1].content.endswith(FOOTER_MARKER)
            assert FOOTER_MARKER not in job.result
            for sent in message.channel.sent:
                assert (
                    bot._delivery_measurements.lookup("100", str(sent.id))[1] is metrics
                )

    asyncio.run(scenario())


def test_autonomy_post_splits_clean_memory_and_tracks_plan_metrics(metrics):
    from autonomy import AutonomyEngine

    async def scenario():
        channel = Channel()
        bot = fake_bot(
            _control={"footer_format": "x" * 300}, get_channel=lambda cid: channel
        )
        engine = object.__new__(AutonomyEngine)
        engine.bot = bot
        engine._channel_allowed = lambda cid: True
        engine._guild_allowed = lambda gid: True
        engine._note_autonomy_post = lambda *args: None
        engine._remember_visible_self_message = AsyncMock()
        result = {}
        await engine._exec_post_channel(
            {"target_channel_id": "100", "content": "x" * 1900},
            result,
            response_metrics=metrics,
        )
        assert len(channel.sent) == 2
        assert all(len(sent.content) <= 2000 for sent in channel.sent)
        assert channel.sent[-1].content.endswith(FOOTER_MARKER)
        remembered = [
            call.args[2]
            for call in engine._remember_visible_self_message.call_args_list
        ]
        assert "".join(remembered) == "x" * 1900
        assert all(FOOTER_MARKER not in text for text in remembered)
        assert all(
            measured is metrics
            for measured in bot._delivery_measurements.records.values()
        )

    asyncio.run(scenario())


def test_autonomy_followup_slice_preserves_each_plan_call(metrics):
    from autonomy import AutonomyEngine
    from response_observability import MeasuredActions

    async def scenario():
        engine = object.__new__(AutonomyEngine)
        first = MeasuredActions([{"kind": "run_tool"}], metrics)
        second_metrics = replace(metrics, call_id="plan-two")
        second = MeasuredActions([{"kind": "post_channel"}], second_metrics)
        engine._should_call_planner = AsyncMock(return_value=True)
        engine.plan = AsyncMock(side_effect=[first, second])
        engine.policy_gate = AsyncMock(
            side_effect=lambda actions, channels: [
                SimpleNamespace(allowed=True) for action in actions
            ]
        )
        engine.run_allowed = AsyncMock(return_value=[{"result": "success"}])
        engine._tool_loop_feedback = lambda rows: (
            "continue" if engine.plan.await_count == 1 else ""
        )
        await engine._plan_execute_loop("context")
        calls = engine.run_allowed.call_args_list
        assert calls[0].kwargs["response_metrics"] is metrics
        assert calls[1].kwargs["response_metrics"] is second_metrics

    asyncio.run(scenario())


@pytest.mark.parametrize("has_metrics", [False, True])
def test_dispatch_overwrites_forged_metrics_without_polluting_tool_history(
    metrics, monkeypatch, has_metrics
):
    import bot as bot_module
    from bot import DameCurieBot

    trace = AsyncMock()
    monkeypatch.setattr(bot_module, "record_explanation", trace)

    async def scenario():
        tool = SimpleNamespace(
            execute=AsyncMock(return_value="__MESSAGE_SENT__\\nanswer")
        )
        breaker = SimpleNamespace(
            is_open=lambda name: False, record_success=lambda name: None
        )
        bot = fake_bot(
            tools={"send_message": tool},
            _tool_breaker=breaker,
            _render_custom_emojis=lambda text, guild: text,
        )
        measured = metrics if has_metrics else None
        result = await DameCurieBot._execute_tool_by_name(
            bot,
            Message(),
            "send_message",
            {
                "content": "<tool:react /> answer",
                "_response_metrics": {"call_id": "forged"},
            },
            disabled=set(),
            compatible={"send_message"},
            response_metrics=measured,
        )
        assert "__MESSAGE_SENT__" in result
        # Root, 1 November 2026: send_message content is not stripped.
        assert tool.execute.call_args.kwargs["content"] == "<tool:react /> answer"
        assert tool.execute.call_args.kwargs.get("_response_metrics") is measured
        assert "_response_metrics" not in trace.call_args.kwargs["params"]

    asyncio.run(scenario())


def test_an_autonomous_post_is_stored_with_its_guild_for_server_wide_recall():
    """Root, 2 November 2026: recall reads her messages in every channel of the server."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from autonomy import AutonomyEngine

    memory = SimpleNamespace(add_to_channel_memory=AsyncMock())
    engine = object.__new__(AutonomyEngine)
    engine.bot = SimpleNamespace(
        memory=memory, user=SimpleNamespace(id=1545541390392369165, display_name="Red Queen"),
        bot_name="Dame Curie", _recent_users={},
    )
    channel = SimpleNamespace(id=100, guild=SimpleNamespace(id=1545673830960340992))
    sent = SimpleNamespace(id=5, channel=channel, created_at=None, content="hello", mentions=[],
                           role_mentions=[], channel_mentions=[], attachments=[], embeds=[], stickers=[])
    asyncio.run(engine._remember_visible_self_message(channel, sent, "hello"))
    item = memory.add_to_channel_memory.await_args.args[1]
    assert item["guild_id"] == "1545673830960340992"
