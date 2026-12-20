import asyncio
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import bot as bot_mod
from bot import DameCurieBot


@pytest.fixture
def shared_bot():
    bot = DameCurieBot.__new__(DameCurieBot)
    bot.config = SimpleNamespace(
        AUX_BASE_URL="",
        AUX_API_KEY=None,
        AUX_MODEL="",
        AUX_DISABLE_REASONING=True,
        AUTONOMY_BASE_URL="",
        AUTONOMY_API_KEY=None,
        AUTONOMY_MODEL="",
        AUTONOMY_DISABLE_REASONING=False,
        OPENAI_TEMPERATURE=0.6,
    )
    bot.bot_name = "dame_curie"
    bot._control = {}
    bot._provider_rounds_active = 0
    bot._failure_notices = bot_mod.FailureNotices()
    bot._blacklist = set()
    bot.ai_provider = SimpleNamespace(
        available=True,
        temperature=0.6,
        disable_reasoning=False,
        generate_response=AsyncMock(return_value='{"should_store": false}'),
    )
    bot.aux_provider = None
    bot._aux_provider_sig = ""
    bot.autonomy_provider = None
    bot._autonomy_provider_sig = ""
    bot._night_fallback_active = Mock(return_value=False)
    bot._acquire_ai_slot = AsyncMock()
    bot._release_ai_slot = AsyncMock()
    bot._is_admin = Mock(return_value=False)
    return bot


@pytest.fixture(
    params=[
        (True, {}, True),
        (False, {}, False),
        (False, {"aux_disable_reasoning": True}, True),
        (True, {"aux_disable_reasoning": False}, False),
    ],
    ids=["env-disabled", "env-native", "control-disabled", "control-native"],
)
def aux_policy(shared_bot, request):
    env_disabled, control, expected = request.param
    shared_bot.config.AUX_DISABLE_REASONING = env_disabled
    shared_bot._control = dict(control)
    return shared_bot, expected


def _watcher_message():
    return SimpleNamespace(
        content="I prefer Python for my projects.",
        author=SimpleNamespace(id=7, display_name="root"),
        channel=SimpleNamespace(id=8),
        guild=SimpleNamespace(id=9),
        attachments=[],
        embeds=[],
    )


def test_context_watcher_limit_used_before_the_provider_call(shared_bot, caplog):
    bot = shared_bot
    bot._control = {"cross_context_extract_timeout_seconds": 5}

    async def late_provider():
        await asyncio.sleep(4.5)
        return bot.ai_provider

    bot._get_aux_provider = late_provider
    caplog.set_level("INFO", logger="bot")

    elapsed = asyncio.run(_timed(bot._extract_shared_context_fact(_watcher_message())))

    assert elapsed < 9
    bot.ai_provider.generate_response.assert_not_awaited()
    bot._release_ai_slot.assert_awaited_once()
    assert (
        "Context extraction error: TimeoutError: the slot wait and the provider "
        "setup left less than 1 s of the 5 s watcher limit"
    ) in caplog.text


def test_context_watcher_slot_wait_failure_names_its_cause(shared_bot, caplog):
    bot = shared_bot
    bot._acquire_ai_slot = AsyncMock(side_effect=TimeoutError())
    caplog.set_level("INFO", logger="bot")

    asyncio.run(bot._extract_shared_context_fact(_watcher_message()))

    bot.ai_provider.generate_response.assert_not_awaited()
    bot._release_ai_slot.assert_not_awaited()
    assert bot._acquire_ai_slot.await_args.kwargs["timeout"] == 120
    assert (
        "Context extraction error: TimeoutError: "
        "no background model slot became free in 120 s"
    ) in caplog.text


async def _timed(coro):
    loop = asyncio.get_running_loop()
    start = loop.time()
    await coro
    return loop.time() - start


@pytest.mark.parametrize("night_fallback", [False, True])
def test_ltm_summary_overrides_shared_main_policy(monkeypatch, shared_bot, night_fallback):
    bot = shared_bot
    bot.config.DATA_DIR = "unused"
    bot.config.MEMORY_MESSAGE_LIMIT = 100
    bot.config.REM_EVENT_BUFFER_MAX = 10
    bot.config.REM_RUN_HISTORY = 5
    bot._night_fallback_active.return_value = night_fallback
    answer = '{"recap":[],"facts":[{"summary":"root prefers Python","sources":[1],"quote":"prefer Python"}]}'
    bot.ai_provider.generate_response.return_value = answer
    memory = SimpleNamespace(_summary_self_id="99")
    monkeypatch.setattr(bot_mod, "RAGMemoryManager", Mock(return_value=memory))
    monkeypatch.setattr(bot_mod, "RemEventLog", Mock(return_value=SimpleNamespace()))
    monkeypatch.setattr(bot_mod, "RemStore", Mock(return_value=SimpleNamespace()))
    monkeypatch.setattr(bot_mod, "InboxStore", Mock(return_value=SimpleNamespace()))
    bot._setup_memory()

    facts = asyncio.run(bot.memory._ltm_summarizer_fn('1 {"author":"root","text":"I prefer Python"}'))

    assert facts == answer
    bot._acquire_ai_slot.assert_awaited_once()
    bot._release_ai_slot.assert_awaited_once()
    bot.ai_provider.generate_response.assert_awaited_once()
    kwargs = bot.ai_provider.generate_response.await_args.kwargs
    assert kwargs == {}
    assert bot.ai_provider.temperature == 0.6
    assert bot.ai_provider.disable_reasoning is False


@pytest.mark.parametrize("idle", [False, True])
def test_summary_payload_at_the_http_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_bot: DameCurieBot, idle: bool
) -> None:
    """The real summary bridge keeps messages and the configured main model options only."""
    from providers import OpenAICompatibleProvider
    from test_providers import FakeResponse, FakeSequenceSession

    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model", extra_body=settings)
    provider.available = True
    response = FakeResponse()
    response.json = AsyncMock(return_value={
        "choices": [{"message": {"role": "assistant", "content": '{"recap":[],"facts":[]}'}}]
    })
    session = FakeSequenceSession([response])
    provider._session = session
    bot = shared_bot
    bot.ai_provider = provider
    bot.config = bot_mod.Config()
    bot.config.DATA_DIR = str(tmp_path)
    bot.config.MEMORY_MESSAGE_LIMIT = 100
    bot.config.REM_EVENT_BUFFER_MAX = 10
    bot.config.REM_RUN_HISTORY = 5
    monkeypatch.setattr(bot_mod, "RemEventLog", Mock())
    monkeypatch.setattr(bot_mod, "RemStore", Mock())
    monkeypatch.setattr(bot_mod, "InboxStore", Mock())
    bot._setup_memory()
    bot.memory._summary_self_id = "99"
    now = datetime.now().astimezone()
    monkeypatch.setattr("rag_memory._utcnow", lambda: now)
    asyncio.run(bot.memory.add_to_channel_memory("10", {
        "message_id": "11", "guild_id": "20", "author_id": "30",
        "content": "The lake is beautiful today.",
    }))
    if idle:
        now += timedelta(seconds=90)
        assert asyncio.run(bot.memory.summarize_recent_to_ltm(min_posts=40, on_error=pytest.fail)) == 0
    else:
        assert asyncio.run(bot.memory.summarize_recent_to_ltm()) == 0
    payload, = session.payloads
    system, transcript = payload["messages"]
    assert system["role"] == "system" and "quote" in system["content"]
    assert '"recap"' in system["content"] and "replaces" in system["content"]
    assert "A correction to a durable fact goes in facts" in system["content"]
    assert "Your Discord author_id is 99" in system["content"]
    assert "Do not quote your own replies" in system["content"]
    assert transcript["role"] == "user" and "The lake is beautiful today." in transcript["content"]
    assert payload == {"model": "model", "messages": [system, transcript], **settings}
    bot._release_ai_slot.assert_awaited_once()
    bot.memory._db.close()


def test_summary_scan_failure_waits_and_stays_visible_until_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_bot: DameCurieBot, caplog: pytest.LogCaptureFixture
) -> None:
    """A broken scan must not run every 30 seconds or look like a quiet room."""
    from rag_memory import RAGMemoryManager

    manager = RAGMemoryManager(str(tmp_path))
    shared_bot.memory = manager
    run = AsyncMock(side_effect=[sqlite3.OperationalError("storage unavailable"), 0])
    monkeypatch.setattr(manager, "summarize_recent_to_ltm", run)
    reports = []

    async def read_status(delay: int) -> None:
        """Read the report at each scheduler pause."""
        reports.append((delay, manager.compaction_status("20", "10")))
        if len(reports) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(bot_mod.asyncio, "sleep", read_status)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(shared_bot._conversation_summary_loop())
    assert [delay for delay, _ in reports] == [90, 600, 30]
    assert "storage unavailable" in reports[1][1] and "storage unavailable" in caplog.text
    assert "storage unavailable" not in reports[2][1]
    assert [call.kwargs["min_posts"] for call in run.await_args_list] == [1, 1]
    manager._db.close()


def test_background_summary_error_reaches_the_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_bot: DameCurieBot, caplog: pytest.LogCaptureFixture
) -> None:
    """An invalid provider reply stops the pass and leaves a notice for that room."""
    from error_reporting import FailureNotices
    from rag_memory import RAGMemoryManager

    bot = shared_bot
    bot.memory = RAGMemoryManager(str(tmp_path))
    bot._provider_rounds_active = 0
    bot._failure_notices = FailureNotices()
    asyncio.run(bot.memory.add_to_channel_memory("10", {
        "message_id":"11", "guild_id":"20", "author_id":"30","content":"I like lanterns.",
    }))
    bot.memory._ltm_summarizer_fn = AsyncMock(return_value="this is not JSON")
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr(bot_mod.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._conversation_summary_loop())
    assert [entry.args[0] for entry in sleep.await_args_list] == [90, 30]
    _, notice = bot._failure_notices.pending("10")
    assert notice and "JSONDecodeError" in notice and "Expecting value" in notice
    assert "JSONDecodeError" in caplog.text
    assert bot._failure_notices.pending("9")[1] is None
    assert bot._provider_rounds_active == 0
    assert not bot.memory.get_long_term_memory()
    bot.memory._db.close()


def test_rem_guard_forwards_aux_policy_on_shared_main(monkeypatch, aux_policy):
    bot, expected_disabled = aux_policy
    bot.config.DATA_DIR = "unused"
    bot.config.OPENAI_REM_MODEL = "rem-model"
    bot.config.REM_RUN_HISTORY = 5
    bot._rem_running = False
    bot.rem_max_turns = 3
    bot.rem_prompt_body = "Assimilate the recent facts."
    bot.memory = SimpleNamespace()
    bot.rem_log = SimpleNamespace()
    bot.rem_store = SimpleNamespace(patch_state=AsyncMock())
    run = {"audit": "no changes"}
    runner = AsyncMock(return_value=run)
    monkeypatch.setattr(bot_mod, "run_rem_once", runner)

    result = asyncio.run(bot._run_rem_once_guarded())

    assert result == (True, "ok", run)
    runner.assert_awaited_once()
    kwargs = runner.await_args.kwargs
    assert kwargs["provider"] is bot.ai_provider
    assert not {"disable_reasoning", "model", "max_tokens", "temperature"} & kwargs.keys()
    assert bot._rem_running is False
    bot._release_ai_slot.assert_awaited_once()
    bot.ai_provider.generate_response.assert_not_awaited()


HER_ID = 1545541390392369165
LOKI = SimpleNamespace(id=1548576826778194011, display_name="_LOKI_", name="_LOKI_", bot=True)
ROOT = SimpleNamespace(id=1482143139828596916, display_name="SirRooT", name="SirRooT", bot=False)
HER = SimpleNamespace(id=HER_ID, display_name="Red Queen", name="Red Queen", bot=True)


def _discord_message(content, author, mentions=(), reply_to=None):
    reference = None
    if reply_to is not None:
        reference = SimpleNamespace(message_id=reply_to.id, resolved=reply_to)
    return SimpleNamespace(
        id=1566879296734367795,
        content=content,
        author=author,
        channel=SimpleNamespace(id=1548588998983946290),
        guild=SimpleNamespace(id=1545673830960340992),
        attachments=[],
        embeds=[],
        stickers=[],
        mentions=list(mentions),
        role_mentions=[],
        channel_mentions=[],
        reference=reference,
    )


def test_watcher_prompt_names_who_a_reply_to_another_bot_speaks_to(shared_bot):
    """Root, 2 November 2026: "your cot" in a reply to _LOKI_ was read as words to her."""
    bot = shared_bot
    bot._connection = SimpleNamespace(user=SimpleNamespace(id=HER_ID))
    loki_message = _discord_message("ah THAT. locked in the iron vault", LOKI)
    message = _discord_message(
        "(i am reading your cot idiot)", ROOT, mentions=[LOKI], reply_to=loki_message
    )

    asyncio.run(bot._extract_shared_context_fact(message))

    system, user = [m["content"] for m in bot.ai_provider.generate_response.await_args.args[0]]
    assert "Author: SirRooT (1482143139828596916)\n" in user
    assert (
        'Replying to: _LOKI_(1548576826778194011) [bot]. That message said: '
        '"ah THAT. locked in the iron vault"'
    ) in user
    assert "Mentions: _LOKI_(1548576826778194011) [bot]" in user
    assert "Addressed to dame_curie: no" in user
    assert "They mean dame_curie only when 'Addressed to dame_curie' is yes." in system
    assert "never write 'you', 'I' or 'me'" in system


@pytest.mark.parametrize(
    ("mentions", "reply_author", "verdict"),
    [
        ([], HER, "yes"),
        ([HER], None, "yes"),
        ([LOKI, HER], LOKI, "yes"),
        ([], LOKI, "no"),
        ([LOKI], None, "no"),
        ([], None, "not stated (no reply and no mention)"),
    ],
)
def test_watcher_addressing_verdict_comes_from_discord_data(shared_bot, mentions, reply_author, verdict):
    bot = shared_bot
    bot._connection = SimpleNamespace(user=SimpleNamespace(id=HER_ID))
    reply_to = _discord_message("an earlier message", reply_author) if reply_author else None
    lines = bot._watcher_addressing(
        _discord_message("you did well", ROOT, mentions=mentions, reply_to=reply_to)
    )
    assert lines.splitlines()[-1] == f"Addressed to dame_curie: {verdict}"
    if HER in mentions:
        assert f"dame_curie({HER_ID})" in lines


def test_her_mention_after_ten_others_still_counts(shared_bot):
    bot = shared_bot
    bot._connection = SimpleNamespace(user=SimpleNamespace(id=HER_ID))
    others = [SimpleNamespace(id=100 + i, display_name=f"u{i}", name=f"u{i}", bot=False) for i in range(10)]
    lines = bot._watcher_addressing(_discord_message("hi all", ROOT, mentions=[*others, HER]))
    assert lines.splitlines()[-1] == "Addressed to dame_curie: yes"


def test_an_unloaded_reply_target_is_named_and_not_called_a_message_without_reply(shared_bot):
    bot = shared_bot
    bot._connection = SimpleNamespace(user=SimpleNamespace(id=HER_ID))
    message = _discord_message("you were wrong", ROOT)
    message.reference = SimpleNamespace(message_id=42, resolved=None)
    lines = bot._watcher_addressing(message).splitlines()
    assert lines == [
        "Replying to: a message that could not be loaded",
        "Addressed to dame_curie: not stated (the reply target could not be loaded)",
    ]


def test_a_quote_with_double_quotes_cannot_end_the_quote(shared_bot):
    bot = shared_bot
    bot._connection = SimpleNamespace(user=SimpleNamespace(id=HER_ID))
    loki_message = _discord_message('he said "stop" twice', LOKI)
    lines = bot._watcher_addressing(_discord_message("lol", ROOT, reply_to=loki_message))
    assert "That message said: \"he said 'stop' twice\"" in lines


def test_summary_sources_respect_blacklist_and_test_receipts(
    shared_bot: DameCurieBot, tmp_path: Path
) -> None:
    """Root kept server text and voice input. Exclude a closed room and linked smoke replies."""
    from rag_memory import RAGMemoryManager

    bot = shared_bot
    bot._blacklist = {"15", "16", "17", "85"}
    bot.get_channel = Mock(side_effect=lambda cid: SimpleNamespace(id=cid))
    bot._in_blacklisted_place = Mock(side_effect=lambda place: place.id == 14)
    bot._turn_observer = SimpleNamespace(test_message_ids={"109"})
    memory = RAGMemoryManager(str(tmp_path))
    memory._summary_input_allowed = bot._summary_input_allowed
    for mid, label, channel in [
        ("101", "normal", "10"), ("102", "role-limited", "11"),
        ("103", "private thread", "12"), ("104", "voice transcript", "13"),
        ("105", "closed category", "14"), ("106", "closed room", "15"),
        ("107", "closed server", "20"), ("108", "closed user", "10"),
        ("109", "test reply", "10"), ("110", "real reply", "10"),
    ]:
        asyncio.run(memory.add_to_channel_memory(channel, {
            "message_id": mid, "guild_id": "16" if mid == "107" else "9",
            "author_id": "85" if mid == "108" else "31", "content": label,
            "author_is_bot": mid in ("109", "110"),
            "reply_to_message_id": "101" if mid in ("109", "110") else "",
        }))
    callback = AsyncMock(return_value='{"recap":[],"facts":[]}')
    memory._ltm_summarizer_fn = callback
    asyncio.run(memory.summarize_recent_to_ltm())
    texts = " ".join(call.args[0] for call in callback.await_args_list)
    assert all(text in texts for text in ("normal", "role-limited", "private thread", "voice transcript", "real reply"))
    assert "closed" not in texts and "test reply" not in texts
    memory._db.close()


def test_stored_reference_survives_an_unresolved_edit(shared_bot: DameCurieBot) -> None:
    """An unresolved valid reply ID can connect two stored posts without a Discord fetch."""
    message = SimpleNamespace(
        id=500, author=SimpleNamespace(bot=True, id=31), channel=SimpleNamespace(id=10),
        content="a reply", reference=SimpleNamespace(message_id=499, channel_id=10, resolved=None),
    )
    shared_bot._message_memory_content = Mock(return_value=message.content)
    assert shared_bot._message_memory_item(message, edited=True)["reply_to_message_id"] == "499"
    message.reference.channel_id = 11
    assert "reply_to_message_id" not in shared_bot._message_memory_item(message)
    message.reference.channel_id = 10
    message.reference.type = SimpleNamespace(name="forward")
    assert "reply_to_message_id" not in shared_bot._message_memory_item(message)
