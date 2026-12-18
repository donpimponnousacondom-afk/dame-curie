"""Background sub-agent jobs (jobs.py): caps, budgets, ack-then-deliver.

Style follows the repo: sync test functions, asyncio.run() for async paths,
fake Discord objects instead of a connection.
"""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from context_tokens import token_count
from control_defaults import SERVER_PROMPT_MAX_BYTES
from bot import DameCurieBot
from error_reporting import FailureNotices, PUBLIC_ERROR_TEXT
from job_routing import JobProvider, parse_background_request
from tool_schemas import TOOL_PARAMETERS
from turn_budget import (
    TOOL_GROUPS_CONTEXT,
    ForegroundTurn,
    current_foreground_turn,
    current_tool_groups,
    reset_foreground_turn,
    set_foreground_turn,
)
import jobs as jobs_module
from response_observability import HARNESS_OPEN, harness_block
from jobs import (
    JOB_COMPACT_PROMPT,
    JOB_SUMMARY_HEADER,
    JOB_TURN,
    BackgroundJobManager,
    SpawnBackgroundTool,
    background_messages,
    estimate_job_tokens,
    next_prompt_tokens,
    run_background_job,
)


class FakeConfig:
    OPENAI_MAX_TOKENS = 16384


class FakeAuthor:
    def __init__(self, uid="111"):
        self.id = uid


class FakeThread:
    def __init__(self):
        self.id = "thread-1"
        self.sent = []
        self.jump_url = "http://thread.local/t1"
        self.native_result_owner = None
        self.foreign_overwrites = 0

    async def send(self, text):
        self.sent.append(text)
        if self.native_result_owner is not None and text.startswith(HARNESS_OPEN + "step "):
            self.foreign_overwrites += 1
            self.native_result_owner._last_native_followup_messages = [
                {"role": "assistant", "content": "FOREIGN_ROUND"},
                {"role": "user", "content": "FOREIGN_TOOL_RESULT"},
            ]
        return


class FakeChannel:
    def __init__(self, cid="222", parent_id=""):
        self.id = cid
        self.parent_id = parent_id
        self.sent = []
        self.thread = FakeThread()

    async def send(self, text):
        self.sent.append(text)
        return


class FakeGuild:
    def __init__(self, gid="333"):
        self.id = gid


class FakeMessage:
    def __init__(self, channel=None, content=",bg a portfolio site"):
        self.id = "900"
        self.channel = channel or FakeChannel()
        self.content = content
        self.author = FakeAuthor()
        self.guild = FakeGuild()

    async def create_thread(self, name=None, auto_archive_duration=None):
        return self.channel.thread


class StubBot:
    def __init__(self, manager):
        self.bg_jobs = manager
        self._control = {}
        self._failure_notices = FailureNotices()
        self.config = FakeConfig()
        self.memory = SimpleNamespace(get_server_prompt=lambda server_id: None)
        self._get_personality = lambda: "Synthetic personality"


class FakeParentChannel(FakeChannel):
    """The channel that owns a thread; a job started in the thread lands here."""

    def __init__(self, cid="666"):
        super().__init__(cid)
        self.created_threads = []

    async def create_thread(self, **kwargs):
        self.created_threads.append(kwargs)
        self.thread = FakeThread()
        return self.thread


class FakeThreadChannel:
    """A live Discord thread: sendable, and it names its parent channel."""

    def __init__(self, parent):
        self.id = "555"
        self.parent = parent
        self.parent_id = str(getattr(parent, "id", "") or "")
        self.sent = []

    async def send(self, text):
        self.sent.append(text)
        return


class GateMessage:
    """The message surface the allowlist gates read."""

    def __init__(self, channel):
        self.id = "900"
        self.channel = channel
        self.content = "hello there"
        self.author = SimpleNamespace(id=111, bot=False, display_name="root")
        self.guild = SimpleNamespace(id=333)


class AllowlistBot:
    """Only the bot surface the allowed_channels gates actually touch."""

    _blacklist = set()
    _stop_until = {}
    command_prefix = "!"
    user = SimpleNamespace(id=42)

    _channel_allowed = DameCurieBot._channel_allowed
    _solo_blocks = DameCurieBot._solo_blocks
    _solo_channel_for = DameCurieBot._solo_channel_for
    _message_update_allowed = DameCurieBot._message_update_allowed

    def __init__(self, allowed=(), blocked=()):
        self._control = {
            "bot_enabled": True,
            "allowed_channels": list(allowed),
            "blocked_channels": list(blocked),
        }
        self.dispatched = []

    def _is_admin(self, user_id):
        return False

    def _load_control(self):
        return None

    def _dispatch_reply(self, message, content, *, directed):
        self.dispatched.append((str(getattr(message, "id", "")), bool(directed)))
        return "started"


class FakeRefusingMessage(FakeMessage):
    """A thread origin, where Discord refuses a thread of a thread."""

    async def create_thread(self, name=None, auto_archive_duration=None):
        raise RuntimeError("no nested threads")


# budgets


# manager


def test_manager_caps_per_user_then_global(tmp_path):
    manager = BackgroundJobManager(
        data_path=str(tmp_path / "jobs.json"), max_jobs=2, max_per_user=1
    )
    assert parse_background_request("build a page") == ("build a page", JobProvider.MAIN, None)
    assert parse_background_request("-- build a page") == ("build a page", JobProvider.MAIN, None)
    for selector in ("--provider main -- goal", "--provider aux -- goal", "--model other -- goal"):
        with pytest.raises(ValueError, match="active provider configuration"):
            parse_background_request(selector)
    for selectors in ({"provider": "aux"}, {"model": "other"}):
        with pytest.raises(ValueError, match="active provider configuration"):
            manager.create(guild_id="g", channel_id="c", user_id="u1", goal="one", **selectors)
    assert not {"provider", "model"} & TOOL_PARAMETERS["spawn_background"]["properties"].keys()
    manager.create(guild_id="g", channel_id="c", user_id="u1", goal="one")
    with pytest.raises(RuntimeError, match="ALREADY_RUNNING"):
        manager.create(guild_id="g", channel_id="c", user_id="u1", goal="two")
    manager.create(guild_id="g", channel_id="c", user_id="u2", goal="three")
    with pytest.raises(RuntimeError, match="ALL_BUSY"):
        manager.create(guild_id="g", channel_id="c", user_id="u3", goal="four")


def test_manager_cancel_owner_vs_stranger(tmp_path):
    manager = BackgroundJobManager(data_path=str(tmp_path / "jobs.json"))
    job = manager.create(guild_id="g", channel_id="c", user_id="owner", goal="x")
    ok, _ = manager.cancel(job.id, requester_id="stranger", is_admin=False)
    assert ok is False
    ok, _ = manager.cancel(job.id, requester_id="", is_admin=False)
    assert ok is False
    ok, msg = manager.cancel(job.id, requester_id="owner", is_admin=False)
    assert ok is True and job.id in msg
    assert manager.get(job.id).status == "cancelled"


def test_manager_restart_cancels_inflight(tmp_path):
    path = str(tmp_path / "jobs.json")
    manager = BackgroundJobManager(data_path=path)
    job = manager.create(guild_id="g", channel_id="c", user_id="u", goal="x")
    manager.mark(job.id, status="running")
    manager._save()
    again = BackgroundJobManager(data_path=path)
    assert again.get(job.id).status == "cancelled"


# spawn tool


@pytest.mark.parametrize("selectors", [{}, {"provider": "main"}, {"provider": "aux"}, {"model": "other"}])
def test_spawn_tool_acks_and_tracks_job(tmp_path, selectors):
    async def scenario():
        manager = BackgroundJobManager(data_path=str(tmp_path / "jobs.json"))
        tool = SpawnBackgroundTool(StubBot(manager))
        message = FakeMessage()
        launched = {}

        async def fake_runner(bot, jid):
            launched["jid"] = jid

        import jobs as jobs_mod

        real = jobs_mod.run_background_job
        jobs_mod.run_background_job = fake_runner
        try:
            result = await tool.execute(message, goal="a portfolio site", **selectors)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        finally:
            jobs_mod.run_background_job = real
        if selectors:
            assert "provider/model selection is not available to tools" in result
            assert manager.active_count() == 0
            assert launched == {}
        else:
            assert "Background job `" in result
            assert manager.active_count() == 1
            assert launched["jid"] is not None
        return result

    result = asyncio.run(scenario())
    if not selectors:
        assert "send_message" in result


def test_spawn_tool_refuses_recursion(tmp_path):
    async def scenario():
        manager = BackgroundJobManager(data_path=str(tmp_path / "jobs.json"))
        tool = SpawnBackgroundTool(StubBot(manager))
        token = JOB_TURN.set(True)
        try:
            return await tool.execute(FakeMessage(), goal="nested")
        finally:
            JOB_TURN.reset(token)

    assert "ALREADY INSIDE" in asyncio.run(scenario())


def test_spawn_tool_second_spawn_tells_model_to_ack(tmp_path):
    """The live turn's own second attempt is a limit, not "you are inside a job"."""

    async def scenario():
        manager = BackgroundJobManager(data_path=str(tmp_path / "jobs.json"))
        tool = SpawnBackgroundTool(StubBot(manager))
        message = FakeMessage()
        first = await tool.execute(message, goal="first")
        assert "Background job `" in first
        return await tool.execute(message, goal="second")

    result = asyncio.run(scenario())
    assert "ALREADY RUNNING" in result
    assert "ALREADY INSIDE" not in result
    assert "send_message" in result


# runner (ack-then-deliver with stubbed LLM seams)


JOB_RESULT = "status=42\n" * 300


class RunnerStubBot(StubBot):
    """Runner seams plus the allowlist gate the real bot always has."""

    _channel_allowed = DameCurieBot._channel_allowed

    def __init__(self, manager):
        super().__init__(manager)
        self.slot_priority = None
        self.generated_with = {}
        self.generated_messages = []
        self.generated_prompts = []
        self.generated_turns = []
        self.catalog_groups = []
        self.discover = False
        self.refuse_ending = False
        self.long_steps = 0
        self.compact_requests = []
        self.compact_kwargs = []
        self.summary_text = ""
        self.dispatch_delay = 0.0
        self.dispatch_events = []

    def _message_tool_platform(self, message):
        return "discord"

    def _tool_system_prompt(self, platform, message=None, content=None):
        return "catalog: " + (", ".join(sorted(current_tool_groups() or [])) or "core")

    def _build_openai_tools(self, platform, message=None, content=None):
        groups = current_tool_groups()
        assert groups is not None
        self.catalog_groups.append(set(groups))
        names = ["more_tools", "extra_tool"] if "identity" in groups else ["more_tools"]
        return [{"type": "function", "function": {"name": name}} for name in names] if self.discover else []

    def _select_tool_protocol(self, openai_tools):
        return False, openai_tools

    async def _acquire_ai_slot(self, timeout, *, priority="background", key=""):
        self.slot_priority = priority

    async def _release_ai_slot(self):
        return None

    async def _generate_response(self, messages, **kwargs):
        if messages[0]["content"] == JOB_COMPACT_PROMPT:
            self.compact_requests.append(messages[1]["content"])
            self.compact_kwargs.append(dict(kwargs))
            return self.summary_text or f"summary {len(self.compact_requests)} of the older steps"
        self.generated_with = dict(kwargs)
        self.generated_messages = messages
        self.generated_prompts.append(messages[0]["content"])
        self.generated_turns.append(current_foreground_turn())
        if self.discover and len(self.generated_prompts) == 1:
            return "discover"
        if self.refuse_ending and len(self.generated_prompts) == 1 + self.discover:
            return "refused"
        if len(self.generated_prompts) <= self.discover + self.refuse_ending + self.long_steps:
            return f"step {len(self.generated_prompts)}"
        return "built it: http://example.local/site"

    def _native_calls_from(self, response):
        if response.startswith("step "):
            return [{"id": "call_" + response.split()[1], "type": "function", "function": {
                "name": "shell", "arguments": '{"command":"true"}',
            }}]
        if response == "refused":
            return [{"id": "send_1", "type": "function", "function": {
                "name": "send_message", "arguments": '{"content":"page"}',
            }}]
        return [{"id": "discover_1", "type": "function", "function": {
            "name": "more_tools", "arguments": '{"group":"identity"}',
        }}] if response == "discover" else []

    async def _dispatch_tool_calls(self, message, response, **kwargs):
        self.dispatch_events.append("started")
        try:
            await asyncio.sleep(self.dispatch_delay)
        finally:
            await asyncio.sleep(0)
            self.dispatch_events.append("settled")
        self.dispatch_events.append("completed")
        self._last_native_followup_messages = []
        if response == "discover":
            current_tool_groups().add("identity")
            call = kwargs["native_tool_calls"][0]
            self._last_native_followup_messages = [
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call["id"], "content": "Expanded identity tools."},
            ]
            return "", ["Expanded identity tools."]
        if response == "refused":
            refusal = (
                "Tool send_message: Error - batch refused because the batch carries "
                "40,000 bytes of arguments; the limit is 32,000; no calls in this batch were executed."
            )
            call = kwargs["native_tool_calls"][0]
            self._last_native_followup_messages = [
                {"role": "assistant", "content": "refused", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call["id"], "content": refusal},
            ]
            return "refused", [refusal]
        if str(response).startswith("step "):
            call = kwargs["native_tool_calls"][0]
            result = f"Tool shell: ok {call['id']} " + JOB_RESULT
            self._last_native_followup_messages = [
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call["id"], "content": result},
            ]
            return "", [result]
        return str(response), []


@pytest.mark.parametrize(
    "discover, descendant, dispatch_delay, refuse_ending, long_steps",
    [
        (False, False, 0.0, False, 0),
        (True, False, 0.0, False, 0),
        (True, False, 0.0, True, 0),
        (False, True, 0.0, True, 10),
        (True, True, 0.2, False, 10),
    ],
)
def test_runner_delivers_final_reply_with_mention(
    tmp_path, monkeypatch, discover, descendant, dispatch_delay, refuse_ending, long_steps,
):
    # This test covers the model summary; masking would keep these prompts
    # under the limit, so it is off here. Masking has its own test.
    monkeypatch.setattr(jobs_module, "BG_MASK_KEEP_ROUNDS", 10_000)
    oversized_prompt = "x" * (SERVER_PROMPT_MAX_BYTES + 1)

    async def scenario():
        manager = BackgroundJobManager(data_path=str(tmp_path / "jobs.json"))
        bot = RunnerStubBot(manager)
        bot.discover = discover
        bot.refuse_ending = refuse_ending
        bot.long_steps = long_steps
        bot.dispatch_delay = dispatch_delay
        bot.command_prefix = "?"
        bot.memory.get_server_prompt = lambda server_id: oversized_prompt
        message = FakeMessage()
        message.channel.thread.native_result_owner = bot
        job = manager.create(
            guild_id="g", channel_id="222", user_id="111", goal="a portfolio site"
        )
        manager.attach_runtime(job.id, message=message, channel=message.channel)
        if long_steps:
            head = estimate_job_tokens(background_messages(bot, job, message, "discord"))
            call = {"id": "call_9", "type": "function", "function": {"name": "shell", "arguments": '{"command":"true"}'}}
            step_tokens = estimate_job_tokens([
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "call_9", "content": "Tool shell: ok call_9 " + JOB_RESULT},
            ])
            # Compaction fires at the 7th and the 10th long step. 4 kept
            # steps fit under the limit minus the summary reserve.
            limit = head + int(6.5 * step_tokens)
            assert head + 4 * step_tokens < limit - min(limit // 5, 16_000)
            bot._control["bg_compact_at_tokens"] = limit
        turn = ForegroundTurn(12, asyncio.get_running_loop().time() + 600) if descendant else None
        turn_token = set_foreground_turn(turn) if descendant else None
        parent_groups = {"games"}
        groups_token = TOOL_GROUPS_CONTEXT.set(parent_groups)
        try:
            await run_background_job(bot, job.id)
            assert current_tool_groups() is parent_groups and parent_groups == {"games"}
            assert current_foreground_turn() is turn
            assert all(observed is turn for observed in bot.generated_turns)
        finally:
            TOOL_GROUPS_CONTEXT.reset(groups_token)
            if turn_token is not None:
                reset_foreground_turn(turn_token)
        return manager.get(job.id), message.channel, bot

    job, channel, bot = asyncio.run(scenario())
    assert job.status == "done"
    assert bot.slot_priority == "background"  # user turns outrank it
    assert not {"disable_reasoning", "max_tokens", "temperature", "model", "prefer_fallback"} & bot.generated_with.keys()
    assert bot.dispatch_events == ["started", "settled", "completed"] * (1 + discover + refuse_ending + long_steps)
    if not descendant:
        assert 600 < bot.generated_with["timeout"] <= 7200
    system_prompt = bot.generated_messages[0]["content"]
    assert "Stored server prompt omitted" in system_prompt
    assert "?longprompt" in system_prompt
    assert oversized_prompt not in system_prompt
    assert bot.memory.get_server_prompt("333") == oversized_prompt
    expected_groups = [set(), {"identity"}] if discover else [set()]
    assert bot.catalog_groups == expected_groups + expected_groups[-1:] * (refuse_ending + long_steps)
    assert channel.thread.foreign_overwrites == int(discover) + refuse_ending + long_steps
    assert "catalog: core" in bot.generated_prompts[0]
    if discover and not long_steps:
        assert "catalog: identity" in bot.generated_prompts[1]
        assert len(bot.generated_messages) == 4 + 2 * refuse_ending
        assert bot.generated_messages[2]["tool_calls"][0]["id"] == "discover_1"
        assert bot.generated_messages[3]["tool_call_id"] == "discover_1"
    if discover:
        assert "FOREIGN_" not in json.dumps(bot.generated_messages)
        assert [tool["function"]["name"] for tool in bot.generated_with["tools"]] == ["more_tools", "extra_tool"]
    delivery = next(text for text in channel.sent if text.startswith("<@111>\n"))
    header, _, answer = delivery.partition("\n```\n")
    assert header.startswith(f"<@111>\n{HARNESS_OPEN}job {job.id} done (")
    assert answer and not answer.startswith("```")
    assert any("http://example.local/site" in text for text in channel.sent)
    if long_steps:
        # Older steps are replaced by a model-written summary; the newest four
        # rounds stay verbatim and keep their call/result pairing.
        compactions = 2
        assert len(bot.compact_requests) == compactions
        assert all(set(kwargs) == {"timeout"} for kwargs in bot.compact_kwargs)
        assert "Steps to summarize:" in bot.compact_requests[0]
        assert "Previous summary:" not in bot.compact_requests[0]
        assert "null" not in bot.compact_requests[0]
        assert all("Previous summary:\n" + JOB_SUMMARY_HEADER in r for r in bot.compact_requests[1:])
        final = bot.generated_messages
        assert final[2]["content"].startswith(JOB_SUMMARY_HEADER)
        assert final[2]["role"] == "assistant"
        assert harness_block(f"summary {compactions} of the older steps") in channel.thread.sent
        assert f"summary {compactions} of the older steps" in final[2]["content"]
        assert len(final) == 3 + 2 * 4
        assert [m["tool_calls"][0]["id"] for m in final[3::2]] == [m["tool_call_id"] for m in final[4::2]]
        assert sum("Context compacted" in text for text in channel.thread.sent) == compactions
    else:
        assert bot.compact_requests == []


@pytest.mark.parametrize(
    ("failure", "discover"),
    [
        ("generation", False), ("catalog", False), ("catalog_growth", True), ("sizing", True),
        ("deadline", False), ("deadline", True), ("expired", True),
        ("unresolved", False),
        ("compaction", False),
        ("summary_too_big", False),
        ("summary_bad_payload", False),
    ],
)
def test_runner_marks_error_and_notifies(tmp_path, monkeypatch, caplog, failure, discover):
    class BrokenBot(RunnerStubBot):
        def _build_openai_tools(self, platform: str, message: object = None, content: str | None = None) -> list[dict]:
            tools = super()._build_openai_tools(platform, message=message, content=content)
            if failure == "catalog_growth" and "identity" in current_tool_groups():
                tools[-1]["function"]["description"] = JOB_RESULT * 2
            return tools

        async def _generate_response(self, messages, **kwargs):
            if failure == "summary_bad_payload" and messages[0]["content"] == JOB_COMPACT_PROMPT:
                raise AttributeError("provider returned a null message")
            if failure in {"generation", "catalog"}:
                raise RuntimeError("provider down api_key=sk-live-123")
            return await super()._generate_response(messages, **kwargs)

    async def scenario():
        manager = BackgroundJobManager(data_path=str(tmp_path / "jobs.json"))
        bot = BrokenBot(manager)
        bot.discover = discover
        bot.dispatch_delay = 0.2
        if failure == "unresolved":
            bot.refuse_ending = True
            bot._control["bg_max_iters"] = 1
        if failure == "compaction":
            bot.long_steps = 6
            bot._control["bg_compact_at_tokens"] = 1
        if failure == "catalog_growth":
            bot._control["bg_compact_at_tokens"] = 1000
        if failure in {"summary_too_big", "summary_bad_payload"}:
            bot.long_steps = 6
            bot.summary_text = JOB_RESULT * 30
            step_tokens = estimate_job_tokens([
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "call_9", "type": "function", "function": {"name": "shell", "arguments": '{"command":"true"}'}}
                ]},
                {"role": "tool", "tool_call_id": "call_9", "content": "Tool shell: ok call_9 " + JOB_RESULT},
            ])
            bot._control["bg_compact_at_tokens"] = 400 + int(2.5 * step_tokens)
        provider = SimpleNamespace(
            generate_response=bot._generate_response, close=AsyncMock(),
        )
        bot._create_background_provider = Mock(return_value=provider)
        if failure == "catalog":
            monkeypatch.setattr(bot, "_build_openai_tools", Mock(side_effect=RuntimeError("catalog unavailable")))
        if failure == "sizing":
            monkeypatch.setattr(jobs_module, "schema_tokens", Mock(side_effect=ValueError("tokenizer hash mismatch")))
        message = FakeMessage()
        job = manager.create(
            guild_id="g", channel_id="222", user_id="111", goal="x",
        )
        manager.attach_runtime(job.id, message=message, channel=message.channel)
        parent_groups = {"games"}
        token = TOOL_GROUPS_CONTEXT.set(parent_groups)
        turn = ForegroundTurn(
            12, asyncio.get_running_loop().time() + (0.05 if failure == "deadline" else -1),
        )
        turn_token = set_foreground_turn(turn) if failure in {"deadline", "expired"} else None
        try:
            task = asyncio.create_task(run_background_job(bot, job.id))
            manager.track_task(job.id, task)
            await task
            assert current_tool_groups() is parent_groups and parent_groups == {"games"}
            assert not JOB_TURN.get()
            assert not manager._tasks and not manager.runtime(job.id)
            if turn_token is not None:
                assert current_foreground_turn() is turn
                assert all(observed is turn for observed in bot.generated_turns)
                assert turn.attempts == 0
        finally:
            TOOL_GROUPS_CONTEXT.reset(token)
            if turn_token is not None:
                reset_foreground_turn(turn_token)
        provider.close.assert_not_awaited()
        bot._create_background_provider.assert_not_called()
        return manager.get(job.id), message.channel, bot

    with caplog.at_level(logging.WARNING):
        job, channel, bot = asyncio.run(scenario())
    assert job.status == "error"
    assert job.finished_at > 0
    assert channel.sent == [PUBLIC_ERROR_TEXT]
    # Root, 13 December 2026: the first log line names the step and the cause.
    headings = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Job ")]
    if failure == "generation":
        assert headings == [
            f"Job generation failed at step 1: RuntimeError: provider down api_key=[REDACTED]. Job {job.id}."
        ]
    if failure == "catalog":
        assert headings == [f"Job tool catalog failed at step 1: RuntimeError: catalog unavailable. Job {job.id}."]
    if failure == "sizing":
        assert headings == [f"Job prompt sizing failed at step 1: ValueError: tokenizer hash mismatch. Job {job.id}."]
        assert bot.generated_prompts == []
    # Root, 13 December 2026: her next prompt in the origin channel names the cause.
    notices = bot._failure_notices.pending("222")[1]
    assert f"- Background job {job.id} failed: " in notices
    assert "sk-live-123" not in notices
    if failure == "sizing":
        assert "ValueError: tokenizer hash mismatch" in notices
    if failure == "generation":
        # One copy of the exception text, so the notice limit keeps the type.
        assert "failed: generation failed at step 1. Cause: RuntimeError: provider down" in notices
        assert notices.count("provider down") == 1
    if failure == "unresolved":
        assert f"- Background job {job.id} failed: the job stopped. Cause: RuntimeError: the job reached" in notices
    thread_clause = (
        " The job thread got an error reply." if PUBLIC_ERROR_TEXT in channel.thread.sent else ""
    )
    assert notices.endswith("The channel got an error reply." + thread_clause)
    if failure in {"deadline", "expired"}:
        assert thread_clause
        assert job.progress == "Foreground turn deadline expired"
        assert job.result == ""
        assert bot.dispatch_events == (["started", "settled"] if failure == "deadline" else [])
        assert len(bot.generated_turns) == int(failure == "deadline")
        assert channel.thread.sent[-1] == PUBLIC_ERROR_TEXT
    if failure == "expired":
        assert bot.slot_priority is None and bot.catalog_groups == []
    if failure == "summary_bad_payload":
        assert "context compaction failed at step 3" in job.progress
        assert "provider returned a null message" in notices
    if failure == "summary_too_big":
        assert job.progress.startswith(
            "context compaction failed at step 3: after compaction the prompt is still about "
        )
        assert len(bot.compact_requests) == 1
    if failure == "compaction":
        assert job.progress.startswith("prompt sizing failed at step 1: the initial prompt needs ")
        assert "reaches the 1-token compaction limit" in notices
        assert bot.generated_prompts == []
        assert bot.compact_requests == []
    if failure == "catalog_growth":
        assert bot.catalog_groups == [set(), {"identity"}]
        assert len(bot.generated_prompts) == 1
        assert job.progress.startswith("context compaction failed at step 1: the history has one step")
    if failure == "unresolved":
        assert job.progress.startswith(
            "the job reached its step limit with an unresolved tool error: "
            "Tool send_message: Error - batch refused"
        )
        assert job.result == "refused"


# progress thread targeting and honest thread failure


@pytest.mark.parametrize("configured_ids", [[], ["666"], [666]])
def test_runner_puts_progress_thread_in_parent_channel_for_thread_origin(tmp_path, monkeypatch, configured_ids):
    """A job started inside a thread cannot nest: progress goes to its parent."""
    monkeypatch.setattr(discord, "Thread", FakeThreadChannel)

    async def scenario():
        manager = BackgroundJobManager(data_path=str(tmp_path / "jobs.json"))
        bot = RunnerStubBot(manager)
        bot._control["allowed_channels"] = configured_ids
        parent = FakeParentChannel()
        channel = FakeThreadChannel(parent)
        message = FakeRefusingMessage(channel=channel)
        job = manager.create(
            guild_id="g", channel_id="555", user_id="111", goal="a portfolio site"
        )
        manager.attach_runtime(job.id, message=message, channel=channel)
        await run_background_job(bot, job.id)
        return manager.get(job.id), parent, channel

    job, parent, channel = asyncio.run(scenario())
    assert job.status == "done"
    assert [entry["name"] for entry in parent.created_threads] == ["build: a portfolio site"]
    assert job.thread_id == "thread-1"
    assert job.thread_error == ""
    assert parent.thread.sent[0].startswith(f"<@111>\n{HARNESS_OPEN}Job {job.id} running")
    assert not any("no progress thread" in text for text in channel.sent)


def test_job_command_shows_thread_link_or_honest_thread_failure(tmp_path):
    async def scenario():
        manager = BackgroundJobManager(
            data_path=str(tmp_path / "jobs.json"), max_jobs=2, max_per_user=1
        )
        channel = FakeChannel("222")
        bot = SimpleNamespace(
            command_prefix="!",
            _control={},
            _is_admin=lambda _uid: False,
            bg_jobs=manager,
        )
        message = SimpleNamespace(
            content="",
            channel=channel,
            author=SimpleNamespace(id=111),
            guild=SimpleNamespace(id="333"),
        )
        linked = manager.create(
            guild_id="333", channel_id="222", user_id="111", goal="linked job"
        )
        manager.mark(linked.id, thread_id="thread-1")
        threadless = manager.create(
            guild_id="333", channel_id="222", user_id=222, goal="threadless job"
        )
        manager.mark(threadless.id, thread_error="Forbidden")
        message.content = f"!job {linked.id}"
        await DameCurieBot._handle_command(bot, message)
        message.content = f"!job {threadless.id}"
        await DameCurieBot._handle_command(bot, message)
        return channel

    channel = asyncio.run(scenario())
    assert "https://discord.com/channels/333/thread-1" in channel.sent[0]
    assert "no progress thread: Forbidden" in channel.sent[1]


# allowed_channels: a thread inherits an allowed parent, never a blocked one


def test_on_message_gate_denies_a_thread_of_a_blocked_parent(monkeypatch):
    monkeypatch.setattr(discord, "Thread", FakeThreadChannel)
    bot = AllowlistBot(allowed=["100"], blocked=["200"])
    message = GateMessage(FakeThreadChannel(SimpleNamespace(id="200")))
    asyncio.run(DameCurieBot._on_message_impl(bot, message))
    assert bot.dispatched == []


# a job inside an explicitly allowed thread must not touch its refused parent


class ThreadScopedJobBot(RunnerStubBot):
    """A bot whose allowlist names one thread inside a refused parent."""

    def __init__(self, manager, allowed, blocked):
        super().__init__(manager)
        self._control = {
            "allowed_channels": list(allowed),
            "blocked_channels": list(blocked),
            "error_replies": True,
        }


@pytest.mark.parametrize("allowed", [[], ["555"], ["555", "666"], ["555", 666]])
@pytest.mark.parametrize("blocked", [["666"], [666]])
def test_runner_never_creates_a_progress_thread_in_a_blocked_parent(tmp_path, monkeypatch, allowed, blocked):
    """The allowed thread is usable; the refused parent gets nothing at all."""
    monkeypatch.setattr(discord, "Thread", FakeThreadChannel)

    async def scenario():
        manager = BackgroundJobManager(data_path=str(tmp_path / "jobs.json"))
        bot = ThreadScopedJobBot(manager, allowed=allowed, blocked=blocked)
        parent = FakeParentChannel("666")
        channel = FakeThreadChannel(parent)
        message = FakeRefusingMessage(channel=channel)
        job = manager.create(
            guild_id="g", channel_id="555", user_id="111", goal="a portfolio site"
        )
        manager.attach_runtime(job.id, message=message, channel=channel)
        await run_background_job(bot, job.id)
        return manager.get(job.id), parent, channel

    job, parent, channel = asyncio.run(scenario())
    # The refused parent is untouched: no thread, and not one single message.
    assert parent.created_threads == []
    assert parent.sent == []
    # The job itself still runs to completion where the requester is.
    assert job.status == "done"
    assert job.thread_id == ""
    assert job.thread_error == "the origin thread's parent channel is not allowed for this bot"
    assert any("no progress thread" in text for text in channel.sent)
    assert any("<@111>" in text and job.id in text for text in channel.sent)


@pytest.mark.parametrize("masking", [True, False])
def test_job_masks_old_tool_results_and_keeps_the_newest_rounds(tmp_path, monkeypatch, masking):
    # Root, 1 November 2026 (Fable's research, arXiv 2508.21433): results of
    # rounds older than the newest BG_MASK_KEEP_ROUNDS become one line, so a
    # long job stays under the compaction limit without a model summary.
    from jobs import BG_MASK_KEEP_ROUNDS, BG_MASK_PREFIX

    if not masking:
        monkeypatch.setattr(jobs_module, "BG_MASK_KEEP_ROUNDS", 10_000)

    async def scenario():
        manager = BackgroundJobManager(data_path=str(tmp_path / "jobs.json"))
        bot = RunnerStubBot(manager)
        bot.long_steps = 10
        message = FakeMessage()
        message.channel.thread.native_result_owner = bot
        job = manager.create(guild_id="g", channel_id="222", user_id="111", goal="a portfolio site")
        manager.attach_runtime(job.id, message=message, channel=message.channel)
        head = estimate_job_tokens(background_messages(bot, job, message, "discord"))
        call = {"id": "call_9", "type": "function", "function": {"name": "shell", "arguments": '{"command":"true"}'}}
        step_tokens = estimate_job_tokens([
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call_9", "content": "Tool shell: ok call_9 " + JOB_RESULT},
        ])
        # 10 long steps exceed 9.5 steps of results, so without masking the
        # job compacts. Batched masking keeps at most 8 steps unmasked.
        bot._control["bg_compact_at_tokens"] = head + int(9.5 * step_tokens)
        await run_background_job(bot, job.id)
        return manager.get(job.id), message.channel, bot

    job, channel, bot = asyncio.run(scenario())
    assert job.status == "done"
    if not masking:
        # The same job without masking needs a model summary.
        assert len(bot.compact_requests) >= 1
        return
    assert bot.compact_requests == []
    final = bot.generated_messages
    results = [m for m in final if m.get("role") == "tool"]
    masked = [m for m in results if m["content"].startswith(BG_MASK_PREFIX)]
    kept = [m for m in results if not m["content"].startswith(BG_MASK_PREFIX)]
    # Batches: masking waits for 2 * BG_MASK_KEEP_ROUNDS open rounds, then
    # keeps the newest BG_MASK_KEEP_ROUNDS.
    assert BG_MASK_KEEP_ROUNDS <= len(kept) < 2 * BG_MASK_KEEP_ROUNDS
    assert len(masked) == len(results) - len(kept) > 0
    # The marker names the producing call (Dame Curie's request, 1 November
    # 2026) next to the first output line.
    assert masked[0]["content"].startswith(
        f'{BG_MASK_PREFIX} the result of the older call shell {{"command":"true"}} ('
    )
    assert "is masked to keep the job prompt small. It began: Tool shell: ok call_" in masked[0]["content"]
    assert masked[0]["content"].endswith("Call it again only if repeating it is safe.")
    # A masked row keeps its call pairing.
    pairs = [(a["tool_calls"][0]["id"], t["tool_call_id"]) for a, t in zip(final[2::2], final[3::2]) if a.get("tool_calls")]
    assert all(left == right for left, right in pairs)


def test_job_history_uses_the_source_of_a_marker() -> None:
    """Raw call text can resemble both a summary heading and a masking notice."""
    from jobs import BG_MASK_PREFIX, mask_old_tool_results

    first = JOB_SUMMARY_HEADER + " is part of the call"
    result = BG_MASK_PREFIX + " is literal tool output. " + JOB_RESULT
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "goal"},
        {"role": "assistant", "content": first,
         "tool_calls": [{"id": "a", "function": {"name": "shell", "arguments": "{}"}}]},
        {"role": "tool", "content": result, "tool_call_id": "a"},
    ]
    assert mask_old_tool_results(messages, keep_rounds=0)[0] == 1
    assert messages[2]["content"] == first
    assert messages[3]["content"] != result
    assert mask_old_tool_results(messages, keep_rounds=0) == (0, 0)
    assert json.loads(json.dumps(messages)) == messages


@pytest.mark.parametrize("keep", [0, 1, 4])
def test_mask_old_tool_results_is_deterministic_and_skips_short_results(keep):
    from jobs import BG_MASK_PREFIX, mask_old_tool_results

    def round_(index: int, content: str) -> list[dict]:
        call = {"id": f"c{index}", "type": "function", "function": {"name": "fetch_url", "arguments": "{}"}}
        return [
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": f"c{index}", "content": content},
        ]

    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "goal"}]
    for index in range(6):
        messages += round_(index, "r" * 50 if index == 0 else JOB_RESULT)
    before = estimate_job_tokens(messages)
    count, removed = mask_old_tool_results(messages, keep_rounds=keep)
    assert removed == before - estimate_job_tokens(messages)
    results = [m["content"] for m in messages if m.get("role") == "tool"]
    if keep == 4:
        # 5 open rounds are fewer than 2 * 4: the batch waits.
        assert (count, removed) == (0, 0)
        assert results == ["r" * 50] + [JOB_RESULT] * 5
        return
    old = results[: max(0, 6 - keep)]
    # The short result of round 0 stays; long old results are masked.
    assert old[0] == "r" * 50
    assert all(text.startswith(BG_MASK_PREFIX) for text in old[1:])
    assert results[max(0, 6 - keep):] == [JOB_RESULT] * min(keep, 6)
    assert count == max(0, len(old) - 1)
    assert removed > 0
    assert all(f"({token_count(JOB_RESULT):,} tokens)" in text for text in old[1:])
    snapshot = [dict(m) for m in messages]
    # A second pass changes nothing: a masked row is never rewritten.
    assert mask_old_tool_results(messages, keep_rounds=keep) == (0, 0)
    assert messages == snapshot


@pytest.mark.parametrize(
    ("arguments", "excerpt"),
    [
        ('{"explanation": "why", "command": "cat index.html"}', 'shell {"command":"cat index.html"}'),
        ({"command": "ls"}, 'shell {"command":"ls"}'),
        ("", "shell {}"),
        ("not json", "shell not json"),
        ("not\n  json", "shell not json"),
        ("null", "shell null"),
        ("[1, 2]", "shell [1,2]"),
    ],
)
def test_call_excerpt_names_the_tool_and_shortens_its_arguments(arguments, excerpt):
    from jobs import BG_MASK_CALL_TOKENS, _call_excerpt

    text = _call_excerpt({"id": "c1", "function": {"name": "shell", "arguments": arguments}})
    assert text == excerpt
    assert token_count(text.removeprefix("shell ")) <= BG_MASK_CALL_TOKENS


def test_call_excerpt_charges_the_marker_and_keeps_complete_unicode() -> None:
    """Preserve the exact beginning of an argument when the token budget splits a character."""
    from jobs import BG_MASK_CALL_TOKENS, _call_excerpt

    arguments = {"command": "山🌌" * 150}
    text = _call_excerpt({"function": {"name": "shell", "arguments": arguments}}).removeprefix("shell ")
    assert text.endswith("...")
    assert json.dumps(arguments, ensure_ascii=False, separators=(",", ":")).startswith(text[:-3])
    assert token_count(text) <= BG_MASK_CALL_TOKENS


def test_job_prompt_charges_current_schemas_and_only_changes_since_provider_usage() -> None:
    """A provider count already includes the original system, tool schemas and masked history."""
    calls = [{"id": "c1", "function": {"name": "shell", "arguments": "{}"}}]
    messages = [
        {"role": "system", "content": "expanded system"},
        {"role": "user", "content": "what next?"},
        {"role": "assistant", "content": "", "reasoning_content": "check it", "tool_calls": calls},
        {"role": "tool", "content": "result 夜🌌", "tool_call_id": "c1"},
    ]
    added = (
        token_count("check it")
        + token_count(json.dumps(calls, ensure_ascii=False, separators=(",", ":")))
        + token_count("result 夜🌌")
        + token_count("c1")
    )
    schemas = 300
    current_overhead = token_count("expanded system") + schemas
    assert next_prompt_tokens(None, messages, 2, 60, 170, schemas) == current_overhead + token_count("what next?") + added
    assert next_prompt_tokens(1000, messages, 2, 60, 170, schemas) == 1000 - 60 + current_overhead - 170 + added
    assert next_prompt_tokens(1000, messages, 2, 0, current_overhead, schemas) == 1000 + added
