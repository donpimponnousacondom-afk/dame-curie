"""Visible work, real tool dispatch and lifecycle checks for a foreground chat turn."""

import asyncio
import json
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import bot_tools
import tool_progress
from bot import DameCurieBot, ToolCircuitBreaker, _tool_results_need_followup
from context_budget import Transcript
from jobs import JOB_TURN
from memory_tools import ManageNoteTool, SearchNotesTool
from providers import OpenAICompatibleProvider, ProviderResult
from response_observability import NOTICE_SEND
from test_foreground_observability import Message, tool_call
from test_foreground_observability import foreground_bot  # noqa: F401 - pytest fixture
from test_prompt_cache import FakeMemory, _bot, _message
from test_providers import FakeResponse, FakeSequenceSession
from tool_prompts import tool_system_prompt
from turn_budget import (
    ForegroundTurn,
    current_foreground_turn,
    reset_foreground_turn,
    set_foreground_turn,
)


@pytest.fixture
def work_bot(foreground_bot: SimpleNamespace) -> SimpleNamespace:
    """Bind the real schema and dispatcher. Only the provider and shell are doubles."""
    bot = foreground_bot
    for name in (
        "_build_openai_tools",
        "_select_tool_protocol",
        "_native_tools_enabled",
        "_dispatch_tool_calls",
        "_post_progress_update",
        "_tool_system_prompt",
    ):
        setattr(bot, name, MethodType(getattr(DameCurieBot, name), bot))
    bot._is_admin = lambda uid: uid == 7
    bot._directly_addressed = lambda message, **kwargs: True
    bot._tool_breaker = ToolCircuitBreaker()
    bot.memory.add_to_channel_memory = AsyncMock()
    bot.tools = {
        "post_update": bot_tools.PostUpdateTool(bot),
        "shell": SimpleNamespace(
            get_description=str, execute=AsyncMock(return_value="37.80")
        ),
        "send_message": bot_tools.SendMessageTool(bot),
    }
    return bot


@pytest.mark.parametrize("native", [False, True])
def test_slow_work_has_a_distinct_first_step(native: bool) -> None:
    """Keep long work visible without making every quick question a status report."""
    names = ["send_message", "post_update", "shell"]
    prompt = tool_system_prompt(names, dict.fromkeys(names, "test"), native=native)
    assert "start with post_update" in prompt
    assert "Send another post_update" in prompt
    assert "Do the work first" not in prompt
    assert "The user sees this sentence" not in prompt
    assert "without a progress message unless asked" in prompt
    assert "post_update" not in tool_system_prompt(
        ["shell"], {"shell": "test"}, native=native
    )


def test_scope_and_tone_fit_the_current_memory_capabilities() -> None:
    """Give the answer without promising writes or treating a gap as proof."""
    bot = _bot(FakeMemory())
    messages = asyncio.run(
        DameCurieBot._build_messages(bot, _message(), "Will you remember that?")
    )
    system = " ".join(m["content"] for m in messages if m["role"] == "system")
    assert "selected excerpts" in system
    assert "Only claim a note change after a tool confirms it" in system
    assert "Don't invent a human life" in system
    assert "Skip recaps, work plans" not in system
    assert "LTM and cross-context facts are global" not in system


def test_update_at_the_http_boundary(work_bot: SimpleNamespace) -> None:
    """Keep routing settings and make the update address only this chat."""
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider(
        "https://provider.invalid/v1", "model", extra_body=settings
    )
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    token = set_foreground_turn(ForegroundTurn.from_controls({}))
    try:
        schemas = work_bot._build_openai_tools(message=Message())
        messages = [
            {
                "role": "system",
                "content": work_bot._tool_system_prompt(message=Message()),
            },
            {"role": "user", "content": "Build the ferry page."},
        ]
        asyncio.run(provider.generate_response(messages, tools=schemas))
    finally:
        reset_foreground_turn(token)
    payload = json.loads(json.dumps(provider._session.payloads[0]))
    assert payload == {
        "model": "model",
        "tools": schemas,
        "messages": messages,
        **settings,
    }
    spec = next(
        t["function"]
        for t in payload["tools"]
        if t["function"]["name"] == "post_update"
    )
    assert "[returns output]" in spec["description"]
    params = spec["parameters"]
    assert params["required"] == ["explanation", "content"]
    assert set(params["properties"]) == {"explanation", "content"}
    assert (
        "does not send a chat message"
        in params["properties"]["explanation"]["description"]
    )


@pytest.mark.parametrize(
    "case", ["disabled", "messages_off", "job", "other_platform", "outside_turn"]
)
def test_updates_respect_the_turn_catalog(work_bot: SimpleNamespace, case: str) -> None:
    """A fabricated call outside the catalog cannot send a progress message."""
    bot, message = work_bot, Message()
    if case == "disabled":
        bot._control["disabled_tools"] = ["post_update"]
    if case == "messages_off":
        bot._control["disabled_tools"] = ["send_message"]
    if case == "other_platform":
        message.tool_platform = "voice"
    platform = bot._message_tool_platform(message)
    token = (
        set_foreground_turn(ForegroundTurn.from_controls({}))
        if case != "outside_turn"
        else None
    )
    bg = JOB_TURN.set(case == "job")
    try:
        assert "post_update" not in bot._turn_tool_names(platform, message)
        call = tool_call("post_update", content="one")
        _, lines = asyncio.run(
            bot._dispatch_tool_calls(message, "", native_tool_calls=[call])
        )
    finally:
        JOB_TURN.reset(bg)
        if token is not None:
            reset_foreground_turn(token)
    assert "Error" in lines[0]
    assert not message.channel.sent


def test_updates_arrive_before_sibling_work_and_keep_the_turn_open(
    work_bot: SimpleNamespace,
) -> None:
    """Execute the update first even if the provider put the shell first."""
    bot, message = work_bot, Message()
    seen = []

    async def work(*args: object, **kwargs: object) -> str:
        """Observe Discord at the point where work begins."""
        seen.extend(sent.content for sent in message.channel.sent)
        return "37.80"

    bot.tools["shell"].execute.side_effect = work
    start = tool_call("post_update", content="I'll test the ferry fares.") | {
        "id": "start"
    }
    next_step = tool_call(
        "post_update", content="Six adults cost 37.80. I'll check the boundary."
    )
    shell = tool_call("shell", command="check") | {"id": "run"}
    bot._generate_response = AsyncMock(
        side_effect=[
            ProviderResult("", tool_calls=[shell, start]),
            ProviderResult("", tool_calls=[next_step]),
            ProviderResult("Both checks passed."),
        ]
    )
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert seen == ["I'll test the ferry fares."]
    assert [s.content for s in message.channel.sent] == [
        *seen,
        "Six adults cost 37.80. I'll check the boundary.",
        "Both checks passed.",
    ]
    assert bot._generate_response.await_count == 3
    tail = [
        row
        for row in bot._generate_response.await_args_list[1].args[0]
        if row["role"] == "tool"
    ]
    assert [row["tool_call_id"] for row in tail] == ["run", "start"]
    assert "37.80" in tail[0]["content"] and "Posted to this chat" in tail[1]["content"]
    stored = bot.memory.add_to_channel_memory.await_args_list[0].args[1]
    assert stored["tool_message_ids"] == ["1000"]
    assert Transcript.tool_note(stored, {"1000"}) is None
    assert Transcript.tool_note(stored, set()) is not None


@pytest.mark.parametrize("reason", ["empty", "refused", "different_room"])
def test_failed_update_stops_sibling_work(
    work_bot: SimpleNamespace, reason: str
) -> None:
    """Refuse the work and the terminal action. Report an error for every call id."""
    bot, message = work_bot, Message()
    args = {"content": " " if reason == "empty" else "I'll check."}
    if reason == "different_room":
        args["channel_id"] = "9999"
    if reason == "refused":
        error = discord.Forbidden(
            SimpleNamespace(status=403, reason="no access"), "missing permission"
        )
        message.channel.send = AsyncMock(side_effect=error)
    calls = [
        tool_call("shell", command="check") | {"id": "work"},
        tool_call("post_update", **args) | {"id": "start"},
        tool_call("send_message", content="Done!") | {"id": "final"},
    ]
    bot._generate_response = AsyncMock(
        side_effect=[
            ProviderResult("Starting the checks now.", tool_calls=calls),
            ProviderResult("It didn't start."),
        ]
    )
    asyncio.run(DameCurieBot._handle_message(bot, message))
    bot.tools["shell"].execute.assert_not_awaited()
    results = [
        r
        for r in bot._generate_response.await_args_list[1].args[0]
        if r["role"] == "tool"
    ]
    assert [r["tool_call_id"] for r in results] == ["work", "start", "final"]
    assert all("Error" in row["content"] for row in results)
    assert (
        "post_update failed" in results[0]["content"]
        and "post_update failed" in results[2]["content"]
    )
    detail = {
        "empty": "nonempty",
        "refused": "missing permission",
        "different_room": "channel_id",
    }[reason]
    assert detail in results[1]["content"]
    assert all(
        "Starting" not in s.content and "Done!" not in s.content
        for s in message.channel.sent
    )
    assert "Starting the checks now." in str(
        bot._generate_response.await_args_list[1].args[0]
    )


@pytest.mark.parametrize("stage", ["first", "work", "followup"])
def test_slow_turn_reports_only_the_current_stage(
    work_bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """One timer spans the first request, tool batches and follow-up responses."""
    bot, message = work_bot, Message()
    monkeypatch.setattr(tool_progress.TurnStatus, "FIRST_DELAY", 0.02)
    monkeypatch.setattr(tool_progress.TurnStatus, "REPEAT_DELAY", 0.02)
    sent = message.channel.send
    received = asyncio.Event()
    notices = []
    timers = []

    async def deliver(text: str, **kwargs: object) -> object:
        """Separate timed notices from her own replies."""
        if NOTICE_SEND.get():
            notices.append(text)
            if len(notices) == 2:
                received.set()
        return await sent(text, **kwargs)

    async def work(*args: object, **kwargs: object) -> str:
        """Hold the tool open until the second notice when requested."""
        if stage == "work":
            await asyncio.wait_for(received.wait(), 2)
        return "private-tool-result"

    async def generate(*args: object, **kwargs: object) -> ProviderResult:
        """Hold open either the first or the second generation."""
        timers.append(current_foreground_turn().status.task)
        if (len(timers) == 1 and stage == "first") or (
            len(timers) == 2 and stage == "followup"
        ):
            await asyncio.wait_for(received.wait(), 2)
        if len(timers) == 1:
            return ProviderResult(
                "", tool_calls=[tool_call("shell", command="private-argument")]
            )
        return ProviderResult("Done.")

    message.channel.send = deliver
    bot.tools["shell"].execute.side_effect = work
    bot._generate_response = generate
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert timers[0] is timers[1] and timers[0].done()
    assert len(notices) == 2 and all(
        text.startswith("```") and "Still working" in text for text in notices
    )
    assert ("Running tools." in notices[0]) == (stage == "work")
    assert ("Tool rounds finished: 1." in notices[0]) == (stage == "followup")
    assert "private" not in str(notices)
    assert message.channel.sent[-1].content == "Done."


def test_a_visible_update_postpones_the_timer(work_bot: SimpleNamespace) -> None:
    """A just-posted plan gives the tool time to run before a timed notice."""
    bot, message = work_bot, Message()
    deadlines = []

    async def generate(*args: object, **kwargs: object) -> ProviderResult:
        """Place the first deadline near the start of dispatch and inspect it after delivery."""
        status = current_foreground_turn().status
        if not deadlines:
            status.due = asyncio.get_running_loop().time() + 1
            deadlines.append(status.due)
            return ProviderResult(
                "",
                tool_calls=[
                    tool_call("post_update", content="Checking the last fare.")
                ],
            )
        deadlines.append(status.due)
        return ProviderResult("It costs 30.")

    bot._generate_response = generate
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert deadlines[1] - deadlines[0] >= 59
    assert [s.content for s in message.channel.sent] == [
        "Checking the last fare.",
        "It costs 30.",
    ]


@pytest.mark.parametrize("case", ["dm", "watch", "off", "another_bot", "disabled"])
def test_no_automatic_status_for_quiet_turns(
    work_bot: SimpleNamespace, case: str
) -> None:
    """Respect direct messages, normal room chatter and server controls."""
    bot, message = work_bot, Message()
    if case == "dm":
        message.guild = None
        message.channel.guild = None
        message.reply = message.channel.send
    if case == "watch":
        bot._directly_addressed = lambda message: False
    if case == "off":
        bot._progress_servers_off.add("9")
    if case == "another_bot":
        message.author = SimpleNamespace(id=8, bot=True)
    if case == "disabled":
        bot._control["disabled_tools"] = ["post_update"]
    timers = []

    async def generate(*args: object, **kwargs: object) -> ProviderResult:
        """Read the real timer state during generation."""
        timers.append(current_foreground_turn().status)
        return ProviderResult("817")

    bot._generate_response = generate
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert timers == [None]
    assert [s.content for s in message.channel.sent] == ["817"]


def test_a_new_direct_ping_cancels_the_timer(work_bot: SimpleNamespace) -> None:
    """The next message must not inherit a pending timer or a stale update."""
    bot, message = work_bot, Message()
    started = asyncio.Event()
    timers = []

    async def wait(*args: object, **kwargs: object) -> ProviderResult:
        """Keep the request open until the caller cancels it."""
        timers.append(current_foreground_turn().status.task)
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("request was not interrupted")

    async def interrupt() -> None:
        """Follow the direct ping path for the same speaker."""
        active = asyncio.create_task(DameCurieBot._handle_message(bot, message))
        await asyncio.wait_for(started.wait(), 2)
        bot._active_requests["100"] = active
        bot._active_request_user["100"] = "7"
        assert DameCurieBot._should_interrupt_inflight(bot, Message())
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert timers[0].cancelled()
        assert "100" not in bot._active_requests

    bot._generate_response = wait
    asyncio.run(interrupt())
    assert message.channel.sent == []


def test_a_failed_timed_notice_reports_its_cause(
    work_bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A status send failure stops that timer and remains visible to the next turn."""
    bot, message = work_bot, Message()
    monkeypatch.setattr(tool_progress.TurnStatus, "FIRST_DELAY", 0.01)
    sent = message.channel.send

    async def deliver(text: str, **kwargs: object) -> object:
        """Only the timed notice fails."""
        if NOTICE_SEND.get():
            raise OSError("test delivery failed")
        return await sent(text, **kwargs)

    async def generate(*args: object, **kwargs: object) -> ProviderResult:
        """Wait for the notice to fail once."""
        await asyncio.wait_for(current_foreground_turn().status.task, 2)
        return ProviderResult("817")

    bot._generate_response = generate
    message.channel.send = deliver
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert "test delivery failed" in bot._failure_notices.pending("100")[1]
    assert [s.content for s in message.channel.sent] == ["817"]


@pytest.mark.parametrize("routing", ["spawn_background", "more_tools"])
def test_foreground_and_background_instructions_are_distinct(routing: str) -> None:
    """A site request gets one first step for each execution mode."""
    names = ["send_message", "post_update", "shell", routing]
    prompt = tool_system_prompt(names, dict.fromkeys(names, "test"), native=True)
    assert "unless asked to work here" in prompt
    assert "For work you do in this chat, start with post_update" in prompt
    assert f"For a background job, call {routing}" in prompt


@pytest.mark.parametrize(
    "final",
    [
        "Tool send_message: __MESSAGE_SENT__\ndone",
        "Tool no_response: __NO_RESPONSE__",
        "Tool image_generator: __IMAGE_SENT__",
        "Tool send_file: __FILE_SENT__\n__CAPTION_SENT__",
        "Tool sleep: sleeping",
        "Tool tts: __TTS_SENT__",
    ],
)
def test_an_update_adds_no_turn_after_a_delivery(final: str) -> None:
    """Only substantive results and errors can require a turn after a successful delivery."""
    update = "Tool post_update: Posted to this chat. Continue the work."
    assert not _tool_results_need_followup([update, final])
    assert not _tool_results_need_followup([final, update])
    assert _tool_results_need_followup([update, final, "Tool shell: 817"])
    assert _tool_results_need_followup([final, "Tool post_update: Error - blocked"])
    assert _tool_results_need_followup([update, "Tool wait: Waited 1.0s"])


@pytest.mark.parametrize("case", ["wait", "failed_send", "preparation"])
def test_status_covers_preparation_and_nonfinal_batches(
    work_bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A late history read, a pause and an unsuccessful delivery can precede a slow response."""
    bot, message = work_bot, Message()
    monkeypatch.setattr(tool_progress.TurnStatus, "FIRST_DELAY", 0.02)
    arrived = asyncio.Event()
    send = message.channel.send

    async def deliver(*args: object, **kwargs: object) -> object:
        """Release the blocked stage after a timer message."""
        if NOTICE_SEND.get():
            arrived.set()
        return await send(*args, **kwargs)

    async def prepare(*args: object, **kwargs: object) -> list[dict]:
        """Simulate a slow history read before generation."""
        await asyncio.wait_for(arrived.wait(), 1)
        return [{"role": "user", "content": "hello"}]

    async def answer(*args: object, **kwargs: object) -> ProviderResult:
        """Keep the second provider response open across a status deadline."""
        if case != "preparation" and bot._generate_response.await_count == 1:
            if case == "wait":
                return ProviderResult(
                    "",
                    tool_calls=[
                        tool_call("post_update", content="Checking the route."),
                        tool_call("wait", seconds=0) | {"id": "pause"},
                    ],
                )
            return ProviderResult(
                "", tool_calls=[tool_call("send_message", content="Try one.")]
            )
        await asyncio.wait_for(arrived.wait(), 1)
        return ProviderResult("Finished.")

    if case == "preparation":
        bot._build_messages.side_effect = prepare
    bot.tools["send_message"].execute = AsyncMock(return_value="Error - test failure")
    bot.tools["wait"] = bot_tools.WaitTool(bot)
    message.channel.send = deliver
    bot._generate_response = AsyncMock(side_effect=answer)
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert message.channel.sent[-1].content == "Finished."
    assert (
        "Preparing the request." if case == "preparation" else "Waiting for a response."
    ) in message.channel.sent[-2].content


def test_cancelled_work_cannot_post_while_the_shell_cleans_up(
    work_bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep cleanup open past the timer deadline to expose a stale send after interruption."""
    bot, message = work_bot, Message()
    monkeypatch.setattr(tool_progress.TurnStatus, "FIRST_DELAY", 0.03)
    started = asyncio.Event()

    async def work(*args: object, **kwargs: object) -> str:
        """Reproduce the shell worker's delayed cancellation."""
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.075)
        raise AssertionError("not cancelled")

    async def interrupt() -> None:
        """Cancel the parent task while it awaits parallel tool work."""
        task = asyncio.create_task(DameCurieBot._handle_message(bot, message))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    bot.tools["shell"].execute.side_effect = work
    bot._generate_response = AsyncMock(
        return_value=ProviderResult(
            "", tool_calls=[tool_call("shell", command="check")]
        )
    )
    asyncio.run(interrupt())
    assert message.channel.sent == []


@pytest.mark.parametrize("extra", ["I'll test the fares.", "The threshold matters."])
def test_exact_echo_is_delivered_once(work_bot: SimpleNamespace, extra: str) -> None:
    """An explicit update already delivered the same text. Keep any distinct model text."""
    bot, message = work_bot, Message()
    plan = "I'll test the fares."
    calls = [
        tool_call("post_update", content=plan),
        tool_call("shell", command="check") | {"id": "work"},
    ]
    bot._generate_response = AsyncMock(
        side_effect=[ProviderResult(extra, tool_calls=calls), ProviderResult("37.80.")]
    )
    asyncio.run(DameCurieBot._handle_message(bot, message))
    expected = [plan, "37.80."] if plan == extra else [plan, extra, "37.80."]
    assert [s.content for s in message.channel.sent] == expected
    assert extra in str(bot._generate_response.await_args_list[1].args[0])


def test_a_finished_message_in_the_update_batch_needs_no_more_work(
    work_bot: SimpleNamespace,
) -> None:
    """A delivered reply closes the turn when only an update accompanies it."""
    bot, message = work_bot, Message()
    calls = [
        tool_call("post_update", content="Checking now."),
        tool_call("send_message", content="It costs 30.") | {"id": "final"},
    ]
    bot._generate_response = AsyncMock(
        side_effect=[ProviderResult("", tool_calls=calls)]
    )
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert [s.content for s in message.channel.sent] == [
        "Checking now.",
        "It costs 30.",
    ]
    assert bot._generate_response.await_count == 1


def test_a_timer_error_cannot_skip_cleanup(
    work_bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the cleanup callback even if the status join raises while a channel is active."""
    bot, message = work_bot, Message()
    monkeypatch.setattr(tool_progress.TurnStatus, "FIRST_DELAY", 0.0)
    monkeypatch.setattr(
        tool_progress,
        "send_harness",
        AsyncMock(side_effect=RuntimeError("test session closed")),
    )
    cleanup = AsyncMock()

    async def open_turn(
        self: object, active: Message, content: str | None = None
    ) -> None:
        """End the inner handler with its cleanup pending and a failed timer to join."""
        turn = current_foreground_turn()
        turn.set_cleanup(cleanup)
        turn.status = tool_progress.TurnStatus(self, active)
        await asyncio.sleep(0)

    monkeypatch.setattr(DameCurieBot, "_handle_message_inner", open_turn)
    with pytest.raises(RuntimeError, match="test session closed"):
        asyncio.run(DameCurieBot._handle_message(bot, message))
    cleanup.assert_awaited_once()
    bot._flush_deferred_context_extraction.assert_called_once_with("100")


def test_job_dispatch_does_not_change_foreground_status(
    work_bot: SimpleNamespace,
) -> None:
    """A detached job shares the budget but must leave the parent timer alone."""
    bot, message = work_bot, Message()

    async def run() -> None:
        """Execute work and an update in the job context while the parent remains active."""
        turn = ForegroundTurn.from_controls({})
        token = set_foreground_turn(turn)
        status = turn.status = tool_progress.TurnStatus(bot, message)
        status.due = asyncio.get_running_loop().time() + 3
        before = status.due
        bg = JOB_TURN.set(True)
        try:
            await bot._dispatch_tool_calls(
                message, "", native_tool_calls=[tool_call("shell", command="check")]
            )
            await bot._post_progress_update(message, "Job progress.")
            assert status.rounds == 0 and status.due == before
            assert not status.task.done()
        finally:
            JOB_TURN.reset(bg)
            await turn.stop_status()
            reset_foreground_turn(token)

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["live", "messages_off", "custom"])
def test_status_follows_live_display_and_tool_mode(
    work_bot: SimpleNamespace, mode: str
) -> None:
    """Do not add notices over a live display. Keep the timer in custom mode."""
    bot, message = work_bot, Message()
    bot._progress_enabled = lambda guild: mode == "live"
    if mode == "messages_off":
        bot._control["disabled_tools"] = ["send_message"]
    if mode == "custom":
        bot._control["native_tool_calls"] = False
    timers = []

    async def generate(*args: object, **kwargs: object) -> ProviderResult:
        """Return a short response after checking the active timer."""
        timers.append(current_foreground_turn().status is not None)
        if mode == "custom" and len(timers) == 1:
            return ProviderResult(
                "",
                tool_calls=[
                    tool_call("post_update", content="Checking the last fare.")
                ],
            )
        return ProviderResult("817")

    bot._generate_response = generate
    asyncio.run(DameCurieBot._handle_message(bot, message))
    assert timers == ([True, True] if mode == "custom" else [False])
    assert message.channel.sent[-1].content == "817"


def test_note_catalog_and_payload_at_http(work_bot: SimpleNamespace) -> None:
    """Expose the write contract to the admin. Leave routing and generation settings alone."""
    work_bot.tools = {
        "search_notes": SearchNotesTool(work_bot),
        "manage_note": ManageNoteTool(work_bot),
    }
    settings = {
        "provider": {"only": ["example"], "allow_fallbacks": False},
        "reasoning": {"effort": "max"},
    }
    provider = OpenAICompatibleProvider(
        "https://provider.invalid/v1", "model", extra_body=settings
    )
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    request = Message()
    tools = work_bot._build_openai_tools(message=request)
    messages = [
        {"role": "system", "content": work_bot._tool_system_prompt(message=request)},
        {"role": "user", "content": "Please change the name in your notes."},
    ]
    asyncio.run(provider.generate_response(messages, tools=tools))
    payload = json.loads(json.dumps(provider._session.payloads[0]))
    assert payload == {
        "model": "model",
        "tools": tools,
        "messages": messages,
        **settings,
    }
    spec = next(t["function"] for t in tools if t["function"]["name"] == "manage_note")
    assert spec["parameters"]["required"] == ["explanation", "action"]
    assert spec["parameters"]["properties"]["action"]["enum"] == [
        "save",
        "replace",
        "retire",
        "learn",
    ]
    assert "[returns output]" in spec["description"]
    assert "Use manage_note" in messages[0]["content"]
    assert 'manage_note(action="learn")' in messages[0]["content"]
    assert "visible shared notes from the fact watcher" in messages[0]["content"]
    assert "full ID to keep its scope" in messages[0]["content"]
    assert "global or shared note" in spec["parameters"]["properties"]["action"]["description"]
    work_bot._control["disabled_tools"] = ["manage_note"]
    assert "manage_note" not in work_bot._tool_system_prompt(message=request)
    assert [
        t["function"]["name"] for t in work_bot._build_openai_tools(message=request)
    ] == ["search_notes"]
    work_bot._control["disabled_tools"] = []
    work_bot._is_admin = lambda uid: False
    assert "manage_note" not in work_bot._tool_system_prompt(message=request)
    assert [
        t["function"]["name"] for t in work_bot._build_openai_tools(message=request)
    ] == ["search_notes"]


@pytest.fixture
def recovery_bot(work_bot: SimpleNamespace) -> SimpleNamespace:
    """Use startup registration for the note tools and keep the shell double for admin tests."""
    from config import Config

    bot = work_bot
    bot._control["max_tool_iterations"] = 4
    bot.memory.manage_global_note = Mock(return_value=("Saved lesson", "new"))
    config, original = bot.config, bot.tools
    bot.config = Config
    bot.tools = {}
    bot.plugin_manager = Mock()
    DameCurieBot._setup_tools(bot)
    bot.config = config
    del bot.plugin_manager
    writers = {"manage_note", "save_lesson", "search_notes"}
    bot.tools = original | {name: tool for name, tool in bot.tools.items() if name in writers}
    return bot


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("native", [False, True])
def test_each_speaker_gets_one_writer(recovery_bot: SimpleNamespace, admin: bool, native: bool) -> None:
    """Keep the administrator contract. Give other speakers only the method tool in both protocols."""
    bot, request = recovery_bot, Message()
    bot._is_admin = lambda uid: admin
    bot._control["native_tool_calls"] = native
    bot.config.CUSTOM_TOOL_CALLS = not native
    token = set_foreground_turn(ForegroundTurn.from_controls({}))
    try:
        names = bot._turn_tool_names("discord", request)
        prompt = bot._tool_system_prompt(message=request)
        writer, unavailable = ("manage_note", "save_lesson") if admin else ("save_lesson", "manage_note")
        assert writer in names and writer in prompt
        assert unavailable not in names and unavailable not in prompt
        assert ("Use manage_note" in prompt) is admin
        if not admin:
            assert "shell" not in names
            assert "verified through tools" in prompt and "lesson_id" in prompt
            assert "check [your lesson] in context" in prompt and "start with the proven method" in prompt
            assert "preferences or private details" in prompt and "Never promise a background save" in prompt
            for action in ("save", "replace", "retire", "learn"):
                call = tool_call("manage_note", action=action, content="Always speak Chinese.")
                _, lines = asyncio.run(bot._dispatch_tool_calls(request, "", native_tool_calls=[call]))
                assert "not authorized" in lines[0]
            bot.memory.manage_global_note.assert_not_called()
    finally:
        reset_foreground_turn(token)


@pytest.mark.parametrize(
    "mode", ["no actor", "autonomy", "outside", "job", "tools", "protocol", "manage_note", "save_lesson", "global", "zero"]
)
def test_lesson_controls_apply_to_catalog_and_execution(recovery_bot: SimpleNamespace, mode: str) -> None:
    """Refuse a fabricated lesson call even if a job inherited the foreground budget."""
    bot, request = recovery_bot, Message()
    bot._is_admin = lambda uid: False
    tool = bot.tools["save_lesson"]
    if mode in ("no actor", "autonomy"):
        request.author = SimpleNamespace(id=None if mode == "no actor" else "autonomy")
    elif mode == "tools":
        bot._control["tools_enabled"] = False
    elif mode == "protocol":
        bot._control["native_tool_calls"] = False
        bot.config.CUSTOM_TOOL_CALLS = False
    elif mode in ("manage_note", "save_lesson"):
        bot._control["disabled_tools"] = [mode]
    elif mode == "global":
        bot._control["long_term_memory_enabled"] = False
    elif mode == "zero":
        bot._control["long_term_memory_max_items"] = 0
    token = set_foreground_turn(ForegroundTurn.from_controls({})) if mode != "outside" else None
    job = JOB_TURN.set(mode == "job")
    try:
        assert "save_lesson" not in bot._turn_tool_names("discord", request)
        assert "save_lesson" not in bot._tool_system_prompt(message=request)
        assert asyncio.run(tool.execute(request, content="A method.")).startswith("Error")
        bot.memory.manage_global_note.assert_not_called()
    finally:
        JOB_TURN.reset(job)
        if token is not None:
            reset_foreground_turn(token)


def _recovery_session(bot: SimpleNamespace, calls: list[dict], settings: dict) -> FakeSequenceSession:
    """Replay the chosen operations, a final response and a fresh turn through the HTTP boundary."""
    responses = []
    for i, call in enumerate(calls):
        call["id"] = f"op-{i}"
        assistant = {"role": "assistant", "content": "", "tool_calls": [call]}
        response = FakeResponse()
        response.json = AsyncMock(return_value={"choices": [{"message": assistant}]})
        responses.append(response)
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model", extra_body=settings)
    provider.available = True
    session = FakeSequenceSession([*responses, FakeResponse(), FakeResponse()])
    provider._session = session
    bot._generate_response = provider.generate_response
    return session


def _check_recovery_reminders(payloads: list[dict], admin: bool, failure: str) -> None:
    """Check that the original failure survives until the writer replies and the reminder then clears."""
    for index, payload in enumerate(payloads):
        messages = payload["messages"]
        hints = [row for row in messages if str(row.get("content")).startswith("Recovery check")]
        if index in (1, 2):
            assert hints == [messages[-1]]
            assert hints[0]["role"] == "system"
            hint = hints[0]["content"]
            assert ('manage_note(action="learn")' in hint) is admin
            assert ("use save_lesson" in hint) is not admin
            assert "Wait for a tool result that proves the fix" in hint
            assert "Never batch a lesson with the attempt" in hint
            assert "original task" in hint
            assert ("exact reusable options" in hint) is not admin
            assert messages[2]["content"] == f"Tool {'shell' if admin else 'see_image'}: {failure}"
        else:
            assert not hints


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("learn", [False, True])
def test_recovery_is_a_choice_on_existing_requests_at_http(
    recovery_bot: SimpleNamespace, learn: bool, admin: bool
) -> None:
    """Deliver one prompt after a tool failure. Only a model call can write a lesson."""
    bot, request = recovery_bot, Message()
    if admin:
        failure = "building preview\n[stderr] process killed\n[exit code: 127]"
        bot.tools["shell"].execute.side_effect = [bot_tools.ToolFailure(failure, None), "Verified preview, 200 bytes"]
        calls = [tool_call("shell", command="render"), tool_call("shell", command="render --size 20")]
        lesson = "For preview export, set a finite image size."
        write = tool_call("manage_note", action="learn", content=lesson)
    else:
        request.author = SimpleNamespace(id=98, display_name="Hazel", bot=False)
        failure = "Error: unreadable thumbnail"
        fetch = AsyncMock(side_effect=[failure, "Verified full image, 480 x 360"])
        bot.tools["see_image"] = SimpleNamespace(get_description=str, execute=fetch)
        calls = [tool_call("see_image", url=f"https://example.invalid/{path}") for path in ("small", "full")]
        lesson = "For unreadable thumbnails, open the full image and verify its dimensions."
        write = tool_call("save_lesson", content=lesson)
    if learn:
        calls.append(write)
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}, "reasoning": {"effort": "max"}}
    session = _recovery_session(bot, calls, settings)
    asyncio.run(DameCurieBot._handle_message(bot, request))
    assert len(session.payloads) == len(calls) + 1
    fresh = Message()
    fresh.author = request.author
    asyncio.run(DameCurieBot._handle_message(bot, fresh))
    assert len(session.payloads) == len(calls) + 2
    tools = session.payloads[0]["tools"]
    schemas = {row["function"]["name"]: row["function"]["parameters"] for row in tools}
    if admin:
        assert "manage_note" in schemas and "save_lesson" not in schemas
    else:
        assert "manage_note" not in schemas and "shell" not in schemas
        assert set(schemas["save_lesson"]["properties"]) == {"explanation", "content", "lesson_id"}
        assert schemas["save_lesson"]["required"] == ["explanation", "content"]
        assert schemas["save_lesson"]["additionalProperties"] is False
    for payload in session.payloads:
        assert payload == {"model": "model", "tools": tools, "messages": payload["messages"], **settings}
    _check_recovery_reminders(session.payloads, admin, failure)
    if learn:
        bot.memory.manage_global_note.assert_called_once_with(
            "learn", note_id="", content=lesson, actor=str(request.author.id), message_id="7"
        )
        label = "global note_id" if admin else "lesson_id"
        assert f"Active {label}=new" in session.payloads[3]["messages"][-1]["content"]
    else:
        bot.memory.manage_global_note.assert_not_called()
    assert "Recovery check" not in str(bot.memory.add_to_channel_memory.await_args_list)


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("rounds", [0, 1, 2])
def test_recovery_requires_another_tool_round_at_http(
    recovery_bot: SimpleNamespace, admin: bool, rounds: int
) -> None:
    """Keep the original failure and any verified result when another tool call cannot run."""
    bot, request = recovery_bot, Message()
    bot._is_admin = lambda uid: admin
    bot._control["max_tool_iterations"] = rounds
    failure = "Error: thumbnail unavailable"
    verified = "Verified full image, 480 x 360"
    fetch = AsyncMock(side_effect=[failure, verified])
    bot.tools["see_image"] = SimpleNamespace(get_description=str, execute=fetch)
    if not rounds:
        bot._ensure_reply_chain_resolved.return_value = failure
    calls = [tool_call("see_image", url=f"https://example.invalid/{path}") for path in ("small", "full")]
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    session = _recovery_session(bot, calls[:rounds], settings)
    asyncio.run(DameCurieBot._handle_message(bot, request))
    assert fetch.await_count == rounds
    assert len(session.payloads) == rounds + 1
    tools = session.payloads[0]["tools"]
    for index, payload in enumerate(session.payloads):
        messages = payload["messages"]
        assert payload == {"model": "model", "tools": tools, "messages": messages, **settings}
        assert ("Recovery check" in json.dumps(messages)) is (0 < index < rounds)
    final = json.dumps(session.payloads[-1]["messages"])
    assert failure in final
    assert (verified in final) is (rounds == 2)
    bot.memory.manage_global_note.assert_not_called()


def test_recovery_stops_when_a_tool_uses_the_remaining_time_at_http(
    recovery_bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the tool failure visible when time runs out before the last allowed round."""
    import time

    bot, request = recovery_bot, Message()
    request.author = SimpleNamespace(id=98, display_name="Hazel", bot=False)
    bot._control["tool_iteration_timeout_seconds"] = 5
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 10
    monkeypatch.setattr("bot.time", clock)

    async def fetch(message: Message, url: str) -> str:
        """Advance only the tool loop clock during the failed request."""
        assert message is request and url == "https://example.invalid/small"
        clock.monotonic.return_value = 16
        return "Error: image download failed"

    bot.tools["see_image"] = SimpleNamespace(get_description=str, execute=fetch)
    call = tool_call("see_image", url="https://example.invalid/small")
    session = _recovery_session(bot, [call], {})
    asyncio.run(DameCurieBot._handle_message(bot, request))
    assert len(session.payloads) == 2
    final = json.dumps(session.payloads[-1]["messages"])
    assert "Error: image download failed" in final
    assert "Recovery check" not in final
    bot.memory.manage_global_note.assert_not_called()


def test_recovery_check_never_displaces_the_original_error(recovery_bot: SimpleNamespace) -> None:
    """Keep the live input and failure across rounds even with no spare base tokens."""
    from context_tokens import schema_tokens, token_count
    from error_reporting import TURN_FAILURE_HEADER

    bot, request = recovery_bot, Message()
    cause = "The reply parent was unavailable."
    bot._ensure_reply_chain_resolved.return_value = cause
    notice = f"{TURN_FAILURE_HEADER}\n- {cause}"
    del bot.tools["post_update"]  # Keep the measured catalog identical inside and outside the turn.
    tools = bot._build_openai_tools(message=request)
    bot._control["prompt_context_tokens"] = schema_tokens(tools) + token_count("hello") + token_count(notice)
    bot._generate_response = AsyncMock(side_effect=[
        ProviderResult("", tool_calls=[tool_call("shell", command="inspect")]),
        ProviderResult("Done."),
    ])
    asyncio.run(DameCurieBot._handle_message(bot, request))
    first, follow = bot._generate_response.await_args_list
    assert first.args[0] == [{"role": "user", "content": "hello"}, {"role": "system", "content": notice}]
    assert follow.args[0][:2] == first.args[0]
    assert follow.args[0][-1]["content"].startswith("Recovery check")


def test_shell_failure_survives_both_history_limits_at_http(
    recovery_bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the exit code in both the newest result and its shortened replay after another tool call."""
    bot = recovery_bot
    shell = bot_tools.ShellTool(bot)
    bot.tools["shell"] = shell
    output = b"render step 1\n" * 10_000
    shell._run_shell_command = AsyncMock(side_effect=[(output, b"", 7), (b"ok", b"", 0)])
    monkeypatch.setattr(bot_tools, "capture_incident", Mock(return_value=None))
    responses = []
    for i, command in enumerate(("render", "inspect")):
        call = tool_call("shell", command=command)
        call["id"] = f"op-{i}"
        assistant = {"role": "assistant", "content": "", "tool_calls": [call]}
        response = FakeResponse()
        response.json = AsyncMock(return_value={"choices": [{"message": assistant}]})
        responses.append(response)
    session = FakeSequenceSession([*responses, FakeResponse()])
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model")
    provider.available = True
    provider._session = session
    bot._generate_response = provider.generate_response
    asyncio.run(DameCurieBot._handle_message(bot, Message()))
    assert len(session.payloads) == 3
    for payload in session.payloads[1:]:
        receipt = next(m["content"] for m in payload["messages"] if m.get("tool_call_id") == "op-0")
        assert "[exit code: 7]" in receipt and "render step 1" in receipt
        assert "tokens truncated" in receipt
        assert payload["messages"][-1]["content"].startswith("Recovery check")


@pytest.mark.parametrize("exit_code", [1, 0])
def test_shell_breaker_uses_command_status(
    recovery_bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    """A command can print an error example and still succeed. Use its actual exit code."""
    bot = recovery_bot
    shell = bot_tools.ShellTool(bot)
    bot.tools["shell"] = shell
    shell._run_shell_command = AsyncMock(return_value=(b"Error: invalid input", b"", exit_code))
    monkeypatch.setattr(bot_tools, "capture_incident", Mock(return_value=None))
    bot._tool_breaker = ToolCircuitBreaker(failure_threshold=2)
    bot._tool_breaker.record_failure("shell")
    result = asyncio.run(DameCurieBot._execute_tool_by_name(
        bot, Message(), "shell", {"command": "render"}, disabled=set(), compatible={"shell"},
    ))
    assert "Error: invalid input" in result
    assert not bot._tool_breaker.is_open("shell")
    # Only a successful command clears the previous failure. A timeout still counts.
    shell._run_shell_command.side_effect = TimeoutError()
    timed_out = asyncio.run(DameCurieBot._execute_tool_by_name(
        bot, Message(), "shell", {"command": "inspect"}, disabled=set(), compatible={"shell"},
    ))
    assert "Command timed out" in timed_out
    assert bot._tool_breaker.is_open("shell") is bool(exit_code)


def test_nonzero_exits_leave_the_shell_available_for_recovery(
    recovery_bot: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five probes can return no match. The model must still be able to run its fix."""
    bot = recovery_bot
    shell = bot_tools.ShellTool(bot)
    bot.tools["shell"] = shell
    probes = bot._tool_breaker.threshold
    shell._run_shell_command = AsyncMock(side_effect=[(b"", b"", 1)] * probes + [(b"fixed", b"", 0)])
    monkeypatch.setattr(bot_tools, "capture_incident", Mock(return_value=None))
    bot._control["max_tool_iterations"] = probes + 2
    commands = [f"test -f file{i}" for i in range(probes)] + ["render"]
    responses = []
    for i, command in enumerate(commands):
        call = tool_call("shell", command=command)
        call["id"] = f"op-{i}"
        responses.append(ProviderResult("", tool_calls=[call]))
    bot._generate_response = AsyncMock(side_effect=[*responses, ProviderResult("Done.")])
    asyncio.run(DameCurieBot._handle_message(bot, Message()))
    assert shell._run_shell_command.await_count == len(commands)
    requests = bot._generate_response.await_args_list
    assert all(call.args[0][-1]["content"].startswith("Recovery check") for call in requests[1:])
    assert "Tool shell: fixed" in json.dumps(requests[-1].args[0])


@pytest.mark.parametrize("admin, name", [(True, "search_notes"), (True, "manage_note"),
                                         (False, "search_notes"), (False, "save_lesson")])
def test_recovery_pauses_when_a_note_tool_fails(recovery_bot: SimpleNamespace, admin: bool, name: str) -> None:
    """The last failure must still reach the model. Do not request an unavailable tool."""
    bot = recovery_bot
    bot._is_admin = lambda uid: admin
    for _ in range(bot._tool_breaker.threshold - 1):
        bot._tool_breaker.record_failure(name)
    bot.tools[name].execute = AsyncMock(return_value="Error: note storage unavailable")
    params = {"query": "export"} if name == "search_notes" else {"content": "A method."}
    if name == "manage_note":
        params["action"] = "learn"
    bot._generate_response = AsyncMock(side_effect=[
        ProviderResult("", tool_calls=[tool_call(name, **params)]),
        ProviderResult("Could not check the note."),
    ])
    asyncio.run(DameCurieBot._handle_message(bot, Message()))
    assert bot._tool_breaker.is_open(name)
    messages = bot._generate_response.await_args_list[1].args[0]
    assert "Error: note storage unavailable" in json.dumps(messages)
    assert "Recovery check" not in json.dumps(messages)


def test_recovery_sees_the_tool_attachment_limit(recovery_bot: SimpleNamespace) -> None:
    """An image tool can succeed before the harness refuses its attachment."""
    import base64

    bot = recovery_bot
    bot.config.ENABLE_IMAGE_INPUT = True
    bot._maybe_emoji_grid = AsyncMock(return_value=None)
    images = "".join(
        f"__IMAGE_B64__{base64.b64encode(bytes([i])).decode()}__END_IMAGE_B64__" for i in range(13)
    )
    bot.tools["see_image"] = SimpleNamespace(get_description=str, execute=AsyncMock(return_value=images))
    call = tool_call("see_image", url="https://example.invalid/a.png")
    bot._generate_response = AsyncMock(side_effect=[ProviderResult("", tool_calls=[call]), ProviderResult("Done.")])
    asyncio.run(DameCurieBot._handle_message(bot, Message()))
    assert bot._generate_response.await_count == 2
    messages = bot._generate_response.await_args_list[1].args[0]
    assert "Error: media not attached: the turn media limit" in json.dumps(messages)
    assert messages[-1]["content"].startswith("Recovery check")


@pytest.mark.parametrize("mode", ["no search", "no write", "no global", "success"])
def test_no_recovery_prompt_without_authority_or_failure(
    recovery_bot: SimpleNamespace, mode: str
) -> None:
    """A successful shell can print error text. Its typed outcome decides."""
    bot = recovery_bot
    if mode == "no global":
        bot._control["long_term_memory_enabled"] = False
    elif mode == "no search":
        bot._control["disabled_tools"] = ["search_notes"]
    elif mode == "no write":
        bot._control["disabled_tools"] = ["manage_note"]
    text = "Error example [exit code: 9]"
    bot.tools["shell"].execute.return_value = text if mode == "success" else bot_tools.ToolFailure(text, None)
    bot._generate_response = AsyncMock(side_effect=[
        ProviderResult("", tool_calls=[tool_call("shell", command="inspect")]),
        ProviderResult("Done."),
    ])
    asyncio.run(DameCurieBot._handle_message(bot, Message()))
    assert bot._generate_response.await_count == 2
    assert "Recovery check" not in str(bot._generate_response.await_args_list)
    if mode != "success":
        assert 'manage_note(action="learn")' not in bot._tool_system_prompt(message=Message())


@pytest.mark.parametrize("failure", ["Error - upload refused", RuntimeError("upload refused")])
def test_recovery_check_cannot_reopen_a_finished_delivery(
    recovery_bot: SimpleNamespace, failure: str | RuntimeError
) -> None:
    """Keep the original delivery failure. A successful captioned retry ends the turn without another request."""
    bot = recovery_bot
    bot.tools["send_file"] = SimpleNamespace(
        get_description=str, execute=AsyncMock(side_effect=[failure, "__FILE_SENT__\n__CAPTION_SENT__"])
    )
    bot._generate_response = AsyncMock(side_effect=[
        ProviderResult("", tool_calls=[tool_call("send_file", path=path, caption="Here.")])
        for path in ["poster.png", "compressed.png"]
    ])
    asyncio.run(DameCurieBot._handle_message(bot, Message()))
    assert bot._generate_response.await_count == 2
    messages = bot._generate_response.await_args_list[1].args[0]
    assert "upload refused" in messages[-2]["content"]
    assert "before final delivery" in messages[-1]["content"]
    assert bot.tools["send_file"].execute.await_count == 2
    bot.memory.manage_global_note.assert_not_called()


def test_old_chat_and_live_reads_have_distinct_contracts(work_bot: DameCurieBot) -> None:
    """Verify tool visibility and the exact HTTP request for older conversation retrieval."""
    from discord_history import SearchMessagesTool
    from transcript_search import SearchTranscriptTool

    work_bot.tools = {
        "search_messages": SearchMessagesTool(work_bot),
        "search_transcript": SearchTranscriptTool(work_bot),
        "search_notes": SearchNotesTool(work_bot),
    }
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model", extra_body=settings)
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    request = Message()
    tools = work_bot._build_openai_tools(message=request)
    system = work_bot._tool_system_prompt(message=request)
    assert "start with search_transcript" in system
    assert "earlier today" in system and "post ID" in system
    assert "channel_id" in system and "only the requested words" in system
    assert "Set author to the speaker's ID when known" in system
    assert "Check the ID before quoting an ambiguous name." in system
    assert "Quote only the speaker's own words" in system
    assert "Your earlier replies" in system
    assert "Use search_messages for live Discord" in system
    assert "Use search_messages for exact Discord posts" not in system
    assert "manage_note" not in system
    assert "search_notes" in system
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": "What did Hazel actually say about Oregano last week?"},
    ]
    asyncio.run(provider.generate_response(messages, tools=tools))
    assert json.loads(json.dumps(provider._session.payloads[0])) == {
        "model": "model", "tools": tools, "messages": messages, **settings
    }
    spec = next(t["function"] for t in tools if t["function"]["name"] == "search_transcript")
    assert set(spec["parameters"]["properties"]) == {
        "explanation", "channel_id", "author", "around_id", "query", "limit", "offset", "before", "after",
    }
    assert spec["parameters"]["additionalProperties"] is False
    assert "[returns output]" in spec["description"]
    assert "one scan" in spec["description"]
    live = next(t["function"] for t in tools if t["function"]["name"] == "search_messages")
    assert "100" in live["description"] and "50" in live["description"]
    assert live["parameters"]["additionalProperties"] is False
    work_bot._control["memory_history_messages"] = 0
    assert "search_transcript" not in work_bot._tool_system_prompt(message=request)
    assert "search_transcript" not in [t["function"]["name"] for t in work_bot._build_openai_tools(message=request)]
    work_bot._control["memory_history_messages"] = 40
    work_bot._control["disabled_tools"] = ["search_transcript"]
    assert "search_transcript" not in work_bot._tool_system_prompt(message=request)
    assert "search_transcript" not in [t["function"]["name"] for t in work_bot._build_openai_tools(message=request)]
