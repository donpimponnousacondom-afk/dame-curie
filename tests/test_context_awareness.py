"""Check the model's actual view of history, receipts, and omissions."""

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import DameCurieBot
from context_budget import RecapLine, RecapPlan, Transcript
from context_tokens import prompt_tokens, schema_tokens, token_count
from providers import OpenAICompatibleProvider
from tool_schemas import TOOL_TAIL_MAX_TOKENS, message_tokens
from rag_memory import RAGMemoryManager
from test_conversation_memory import EMPTY, NOTE, populate
from test_prompt_tiers import _bot, _Memory, _message
from test_providers import FakeResponse, FakeSequenceSession


@pytest.mark.parametrize(
    ("count", "recap_size", "saved", "kept"),
    [
        (40, 120, True, 35),
        (40, 600, True, 30),
        (40, 1100, False, 35),
        (15, 600, False, 10),
    ],
)
def test_overfull_chat_reserves_at_most_one_older_block_for_the_recap(
    count: int, recap_size: int, saved: bool, kept: int
) -> None:
    """Keep up to ten fresh posts. Never sacrifice two extra blocks for the recap."""
    rows = [(False, f"line {i:02} " + "123" * 92) for i in range(count)]
    recap = "123" * recap_size
    limit = token_count(Transcript.render(rows, 5)) - 1
    plan = RecapPlan((RecapLine(recap, recap, count + 1),), 1400, count)
    original = plan.apply(Transcript.render([(True, "work done"), *rows], 5), 50000)
    fitted = original.fit(limit)
    assert fitted.rows == tuple(rows[-kept:])
    assert fitted.included == ((recap,) if saved else ())
    assert token_count(fitted) <= limit
    assert fitted.fit(limit) == fitted
    if count == 40 and recap_size == 600:
        smaller = fitted.fit(token_count(fitted) - 1)
        assert not smaller.recap and len(smaller.rows) == kept
    assert recap in original.recap and len(original.rows) == count + 1


def test_large_window_reaches_the_provider_on_a_cold_lookup() -> None:
    """Keep 120 recent posts, twelve notes and ten older matches on the first request."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": str(i), "author": "Ash", "content": f"Recent post {i} " + "x" * 480}
        for i in range(120)
    ])
    notes = [{"content": f"Saved detail {i}", "similarity": 0.9} for i in range(13)]
    posts = [
        {"id": str(i), "author": "May", "content": f"Older match {i}", "similarity": 0.9}
        for i in range(201, 212)
    ]
    memory.rag_search = AsyncMock(side_effect=[notes, posts])
    bot = _bot(memory, {
        "memory_history_messages": 120,
        "prompt_context_tokens": 98_304,
        "memory_context_tokens": 49_152,
        "long_term_memory_enabled": True,
        "long_term_memory_max_items": 12,
    })
    bot.config = SimpleNamespace()
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), "Any updates?"))
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider(
        "https://provider.invalid/v1", "model", extra_body=settings
    )
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    asyncio.run(provider.generate_response(messages))
    payload = provider._session.payloads[0]
    assert payload == {"model": "model", "messages": messages, **settings}
    text = "\n".join(m["content"] for m in payload["messages"])
    assert text.count("Recent post ") == 120
    assert text.count("Saved detail ") == 12
    assert text.count("Older match ") == 10
    assert memory.rag_search.await_args_list[1].kwargs["top_k"] >= 10
    assert prompt_tokens(bot._control) == 98_304


def test_context_report_tracks_the_http_request_after_expansion() -> None:
    """Only fitted messages count. Local fields must not become provider parameters."""
    from memory_tools import ContextStatusTool

    memory = _Memory(ltm=[{"content": "The last crossing was cancelled."}])
    memory.compaction_status.return_value = "Last batch processed 7 posts."
    memory.get_channel_recap.return_value = [
        SimpleNamespace(
            open=True,
            text="The key is still at the ticket office.",
            time=datetime.now(timezone.utc).isoformat(),
            sources=(("9", "8"),),
        )
    ]
    rows = [
        {"message_id": str(i), "author": "Ash", "content": "Trip " + str(i)}
        for i in range(10, 55)
    ]
    rows[6]["content"] = "123" * 1550
    rows.extend(
        [
            {"is_tool": True, "tool_name": "shell", "tool_result": "Success"},
            {"message_id": "789", "content": "request duplicated by gateway"},
        ]
    )
    memory.get_channel_memory = AsyncMock(return_value=rows)
    bot = _bot(
        memory,
        {
            "memory_history_messages": 40,
            "memory_context_tokens": 49_152,
            "long_term_memory_enabled": True,
            "tools_enabled": True,
            "native_tool_calls": True,
        },
    )
    bot._compatible_tool_names = DameCurieBot._compatible_tool_names.__get__(bot)
    bot._native_tools_enabled = DameCurieBot._native_tools_enabled.__get__(bot)
    bot.tools = {"context_status": ContextStatusTool(bot)}
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    schemas = DameCurieBot._build_openai_tools(bot, message=msg)
    messages = asyncio.run(
        DameCurieBot._build_messages(bot, msg, "Where did we leave it?")
    )
    memory.compaction_status.assert_called_once_with("22", "123")
    history = next(
        m["content"] for m in messages if isinstance(m["content"], Transcript)
    )
    report = next(
        m["content"] for m in messages if m["content"].startswith("Local context.")
    )
    assert "Fact watcher is off" in report
    assert "Posts 40/45 (1 shortened), tool notes 1/1" in report
    transcript = history.removesuffix(history.recap)
    assert f"{token_count(transcript)}/49152 transcript tokens" in report
    assert f"Recap 1/1 eligible points, {token_count(history.recap)} tokens" in report
    assert "32 points and 4096 prompt tokens" in report
    assert "1 long-term note" in report and "Last batch processed 7" in report
    assert all("request duplicated" not in m["content"] for m in messages)
    assert history.index("</previous_conversation>") < history.index("<channel_recap>")
    assert "[open]" in history
    size = sum(map(message_tokens, messages)) + schema_tokens(schemas)
    bot._control["prompt_context_tokens"] = size + 64
    schemas[0]["function"]["description"] += "123" * (64 + token_count(history.recap) + 1)
    final = DameCurieBot._apply_prompt_budget(bot, messages, schemas)
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider(
        "https://provider.invalid/v1", "model", extra_body=settings
    )
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    asyncio.run(provider.generate_response(final, tools=schemas))
    payload = json.loads(json.dumps(provider._session.payloads[0]))
    assert payload == {
        "model": "model",
        "tools": schemas,
        "messages": final,
        **settings,
    }
    assert [s["function"]["name"] for s in schemas] == ["context_status"]
    assert "channel_id" not in schemas[0]["function"]["parameters"]["properties"]
    text = "\n".join(m["content"] for m in payload["messages"])
    assert "give it alone, even if it repeats an earlier answer" in text
    assert "If they are tired or frustrated, keep it plain" in text
    assert "Posts 40/45 (1 shortened), tool notes 0/1" in text
    assert "Recap 0/1 eligible points, 0 tokens" in text and "ticket office" not in text
    fitted_history = next(m["content"] for m in final if isinstance(m["content"], Transcript))
    assert f"{token_count(fitted_history)}/49152 transcript tokens" in text
    assert "32 points and 4096 prompt tokens" in text
    assert "Recap 1/1" in report and "ticket office" in history
    schema_size = schema_tokens(schemas)
    prompt_size = sum(map(message_tokens, final)) + schema_size
    assert prompt_size <= size + 64
    assert f"{prompt_size:06}/{size+64:06}" in text
    assert f"{schema_size:06} for tool schemas" in text
    tail = [
        {"role": "assistant", "content": "Checking"},
        {"role": "user", "content": "Some results"},
    ]
    with_tail = DameCurieBot._apply_prompt_budget(bot, final + tail, schemas)
    assert with_tail == final + tail
    assert f"{TOOL_TAIL_MAX_TOKENS:06} extra for tool rounds" in text


@pytest.mark.parametrize("over", [50, 260])
def test_lost_lookup_is_reported_as_missing_after_more_tools(over: int) -> None:
    """Do not cut an earlier note into two unrelated halves or count it as present."""
    fact = "BEGIN_NOTE" + "middle " * 310 + "END_NOTE"
    bot = _bot(_Memory(ltm=[{"content": fact}]), {"long_term_memory_enabled": True})
    messages = asyncio.run(
        DameCurieBot._build_messages(bot, _message(), "Any old notes?")
    )
    schema = [{"description": "123" * 500}]
    budget = sum(map(message_tokens, messages)) + schema_tokens(schema) - over
    bot._control["prompt_context_tokens"] = budget
    assert fact in "\n".join(m["content"] for m in messages)
    final = DameCurieBot._apply_prompt_budget(bot, messages, schema)
    text = "\n".join(m["content"] for m in final)
    assert "BEGIN_NOTE" not in text and "END_NOTE" not in text
    assert "Lookups trimmed: none" in text
    assert "1 long-term note" not in text
    fitted = sum(map(message_tokens, final)) + schema_tokens(schema)
    assert fitted <= budget
    assert "Harness budget in tokens" in text
    assert f"{fitted:06}/{budget:06}" in text


@pytest.mark.parametrize(
    "setting, value, reason",
    [
        ("long_term_memory_enabled", False, "Long-term recall is off"),
        ("long_term_memory_max_items", 0, "long-term note limit is zero"),
        ("memory_history_messages", 0, "history limit is zero"),
        ("short_turn_skip_enabled", True, "short turn skips"),
    ],
)
def test_context_reports_inactive_tiers(setting: str, value: int, reason: str) -> None:
    """Skip the room query on turns that cannot use a recap."""
    memory = _Memory()
    bot = _bot(
        memory,
        {"long_term_memory_enabled": True, "short_turn_max_tokens": 50, setting: value},
    )
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    messages = asyncio.run(DameCurieBot._build_messages(bot, msg, "Hi"))
    assert any(reason in m["content"] for m in messages)
    assert all("32 points and 4096 prompt tokens" not in m["content"] for m in messages)
    memory.compaction_status.assert_not_called()


def test_room_query_failure_names_the_cause_and_keeps_other_notes() -> None:
    """The report still tells the truth when the receipts cannot be read."""
    memory = _Memory(ltm=[{"content": "The ferry seats twenty."}])
    memory.compaction_status.side_effect = sqlite3.DatabaseError("bad ledger")
    bot = _bot(memory, {"long_term_memory_enabled": True})
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    result = asyncio.run(
        DameCurieBot._build_messages(bot, msg, "Where did we leave it?")
    )
    text = "\n".join(m["content"] for m in result)
    assert "The ferry seats twenty." in text
    assert "compaction status could not be read (DatabaseError: bad ledger)" in text


@pytest.mark.parametrize("ping, cap", [(True, 2560), (False, 160)])
def test_reply_labels_a_partial_parent(ping: bool, cap: int) -> None:
    """An incomplete quoted parent must not promise a full message."""
    import test_reply_parent as replies

    bot = replies._bot()
    msg, _ = replies._self_reply(bot, ping=ping, parent_content="123" * (cap + 20))
    lines = bot._reply_parent_context_lines(msg)
    text = "\n".join(lines)
    assert f"first {cap} of {cap + 20} tokens" in text
    assert "in full" not in text and lines[0].endswith("123" * cap)


def test_reply_labels_a_partial_ancestor() -> None:
    """Each step in the reply chain states how much it includes."""
    import test_reply_parent as replies

    bot = replies._bot()
    author = SimpleNamespace(id=99, display_name="Al")
    parent = replies._parent(author=author, id=5)
    grand = replies._parent(author=author, id=2, content="123" * 3021)
    parent.reference = SimpleNamespace(resolved=grand, message_id=2)
    msg, _ = replies._self_reply(bot, parent=parent)
    text = "\n".join(bot._reply_parent_context_lines(msg))
    assert "first 1024 of 3021 tokens" in text


def test_status_tool_uses_this_room_and_current_source_eligibility(
    tmp_path: Path,
) -> None:
    """A model-supplied scope cannot select another room or restore a hidden point."""
    from memory_tools import ContextStatusTool

    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    asyncio.run(populate(manager, "11", 201))
    manager._ltm_summarizer_fn = AsyncMock(
        side_effect=[
            json.dumps({"recap": [NOTE], "facts": []}),
            json.dumps(
                {
                    "recap": [{**NOTE, "summary": "Private other-channel sentinel"}],
                    "facts": [],
                }
            ),
        ]
    )
    asyncio.run(manager.summarize_recent_to_ltm())
    msg = _message()
    msg.guild = SimpleNamespace(id=20)
    msg.channel.id = 10
    tool = ContextStatusTool(_bot(manager, {"long_term_memory_enabled": True}))
    read = asyncio.run(tool.execute(msg, channel_id="11", guild_id="33"))
    assert "Oregano" in read and "IDs 101" in read and "sentinel" not in read
    assert "3 retained posts" in read and "wrote 1 recap" in read
    assert "every 30 seconds" in read and "90 seconds of silence" in read
    assert "40 eligible posts" in read and "10 minutes of waiting" in read
    manager._summary_input_allowed = lambda guild, room, author, mid: mid != "101"
    denied = asyncio.run(tool.execute(msg))
    assert "Oregano" not in denied and "IDs 101" not in denied
    assert "0 eligible recap" in denied
    asyncio.run(manager.clear_channel_memory("10"))
    after = asyncio.run(tool.execute(msg))
    assert "0 retained posts" in after and "Last committed" not in after
    assert "3 retained posts" in manager.compaction_status("20", "11")
    manager._db.close()


@pytest.mark.parametrize("dm", [True, False])
def test_admin_context_status_reports_only_aggregate_vector_cache_use(
    tmp_path: Path, dm: bool
) -> None:
    """Report exact process totals on demand without revealing the rows or taking a new measurement."""
    from memory_tools import ContextStatusTool

    memory = RAGMemoryManager(str(tmp_path))
    bot = _bot(memory, {"long_term_memory_enabled": True})
    tool = ContextStatusTool(bot)
    msg = _message()
    if not dm:
        msg.guild = SimpleNamespace(id=20)
    memory._db.execute(
        "INSERT INTO vectors (id,kind,content,timestamp,created_at) VALUES ('private-id','ltm','hidden fact','',1)"
    )
    cache = memory._recall_rows
    for _ in range(2):
        cache.read(memory._db, "kind='ltm'", [], memory.embed_dim)
    assert "Vector cache" not in asyncio.run(tool.execute(msg, is_admin=True))
    bot._is_admin = lambda uid: uid == msg.author.id
    report = asyncio.run(tool.execute(msg))
    assert "Vector cache in RAM" in report and "1/32768 rows" in report
    assert f"{cache.size} bytes" in report and "/256 MiB" in report
    assert "Row hits=1, misses=1" in report
    assert "evictions=0" in report and "rows bypassed=0" in report
    assert "private-id" not in report and "hidden fact" not in report
    assert asyncio.run(tool.execute(msg)) == report
    memory._db.close()


def test_cache_report_reuses_the_existing_cleanup_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The operator can read usage after startup and on the next sweep without generating a chat turn."""
    memory = RAGMemoryManager(str(tmp_path))
    bot = _bot(memory)
    bot._conversation_summary_loop = AsyncMock()
    bot._track_task = Mock()
    bot._prune_idle_channel_state = AsyncMock()
    bot._catch_up_embeddings = AsyncMock()
    pause = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr(asyncio, "sleep", pause)
    with caplog.at_level("INFO"), pytest.raises(asyncio.CancelledError):
        asyncio.run(DameCurieBot._memory_cleanup_loop(bot))
    assert caplog.text.count("Vector cache in RAM") == 2
    assert all(call.args == (600,) for call in pause.await_args_list)
    bot._catch_up_embeddings.assert_awaited_once()
    memory._db.close()


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({}, "Direct messages"),
        ({"long_term_memory_enabled": False}, "disabled"),
        ({"long_term_memory_max_items": 0}, "limit is zero"),
        ({"memory_history_messages": 0}, "limit is zero"),
    ],
)
def test_status_tool_respects_room_limits(overrides: dict, reason: str) -> None:
    """No database query when the room cannot use a recap."""
    from memory_tools import ContextStatusTool

    memory = Mock()
    msg = _message()
    if overrides:
        msg.guild = SimpleNamespace(id=20)
    tool = ContextStatusTool(
        _bot(memory, {"long_term_memory_enabled": True, **overrides})
    )
    assert reason in asyncio.run(tool.execute(msg))
    memory.compaction_status.assert_not_called()
    memory.get_channel_recap.assert_not_called()


def test_receipts_persist_when_no_notes_are_needed(tmp_path: Path) -> None:
    """Zero notes can mean a successful pass. Label earlier runs whose times are unknown."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    manager._ltm_summarizer_fn = AsyncMock(return_value=EMPTY)
    asyncio.run(manager.summarize_recent_to_ltm())
    manager._db.close()
    manager = RAGMemoryManager(str(tmp_path))
    status = manager.compaction_status("20", "10")
    assert "processed 3 posts, added 0 global facts and wrote 0 recap points" in status
    stamp = status.split("Last committed batch at ")[1].split(" processed")[0]
    assert datetime.fromisoformat(stamp).utcoffset() is not None
    manager._db.execute("DELETE FROM summary_last_batch")
    assert "Earlier batches have no recorded run time" in manager.compaction_status(
        "20", "10"
    )
    manager._db.close()


@pytest.mark.parametrize(
    "section,quote,reason",
    [
        ("facts", "Oregano", "matched uncited line 1"),
        ("recap", "oregano", "absent from all new text fields"),
        ("recap", "I", "at least 6 characters"),
    ],
)
def test_bad_quote_survives_restart_until_verified_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    quote: str,
    reason: str,
) -> None:
    """A rejected batch gets no receipts. The next eligible pass can verify it without losing evidence."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    bad = {"recap": [], "facts": []}
    bad[section] = [NOTE, {**NOTE, "sources": [2], "quote": quote}]
    callback = AsyncMock(side_effect=[json.dumps(bad), EMPTY, EMPTY])
    manager._ltm_summarizer_fn = callback
    errors = []
    asyncio.run(manager.summarize_recent_to_ltm(on_error=errors.append))
    assert len(errors) == 1 and reason in str(errors[0].__cause__)
    assert not manager.get_channel_recap("20", "10")
    assert not manager.get_long_term_memory()
    manager._db.close()
    manager = RAGMemoryManager(str(tmp_path))
    manager._ltm_summarizer_fn = callback
    status = manager.compaction_status("20", "10")
    assert (
        f"{section} note 2" in status and reason in status and "Oregano" not in status
    )
    assert "0 retained posts" in status and "Retry eligible" in status
    assert "failed" not in manager.compaction_status("20", "11")
    asyncio.run(manager.summarize_recent_to_ltm(on_error=errors.append))
    assert callback.await_count == 1
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    monkeypatch.setattr("rag_memory._utcnow", lambda: future)
    asyncio.run(manager.summarize_recent_to_ltm(min_posts=40, on_error=errors.append))
    status = manager.compaction_status("20", "10")
    sizes = [c.args[0].count('"message_id":') for c in callback.await_args_list]
    assert sizes == [3, 2, 1] and len(errors) == 1
    assert "3 retained posts" in status and "Retry eligible" not in status
    manager._db.close()


def test_repeated_bad_quote_cannot_starve_the_next_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad citation stays visible and unreceipted. Isolate that post on later scheduled passes."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    errors = []
    sizes = []

    async def extract(transcript: str, max_facts: int) -> str:
        """Only one message reliably causes a quote error."""
        sizes.append(transcript.count('"message_id":'))
        if '"message_id":"101"' in transcript:
            return json.dumps({"facts": [{**NOTE, "quote": "thyme!!"}], "recap": []})
        return EMPTY

    manager._ltm_summarizer_fn = extract
    now = datetime.now(timezone.utc)
    for h in range(4):
        current = now + timedelta(hours=h * 2)
        monkeypatch.setattr("rag_memory._utcnow", lambda current=current: current)
        asyncio.run(manager.summarize_recent_to_ltm(on_error=errors.append))
    assert sizes == [3, 2, 1, 2, 1]
    assert len(errors) == 4
    received = [
        row[0]
        for row in manager._db.execute(
            "SELECT message_id FROM summary_inputs ORDER BY message_id"
        )
    ]
    assert received == ["102", "103"]
    assert "Retry eligible" in manager.compaction_status("20", "10")
    manager._db.close()


def test_manual_window_cannot_erase_an_earlier_failure(tmp_path: Path) -> None:
    """Processing an unrelated hour cannot acknowledge an older failed submission."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    past = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
    manager._db.execute("UPDATE vectors SET timestamp=?", (past,))
    errors = []
    manager._ltm_summarizer_fn = AsyncMock(
        side_effect=[RuntimeError("busy server"), EMPTY, EMPTY]
    )
    asyncio.run(manager.summarize_recent_to_ltm(on_error=errors.append))
    assert len(errors) == 1
    asyncio.run(populate(manager, start=501))
    asyncio.run(manager.summarize_recent_to_ltm(hours=1))
    row = manager._db.execute("SELECT retry_at FROM summary_failures").fetchone()
    assert row and "busy server" in manager.compaction_status("20", "10")
    asyncio.run(manager.summarize_recent_to_ltm(hours=5))
    assert (
        manager._db.execute("SELECT retry_at FROM summary_failures").fetchone() is None
    )
    manager._db.close()


def test_non_evidence_failure_keeps_the_normal_batch_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unavailable provider has no reason to split a valid request."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    callback = AsyncMock(side_effect=[TimeoutError("provider timed out"), EMPTY])
    manager._ltm_summarizer_fn = callback
    errors = []
    asyncio.run(manager.summarize_recent_to_ltm(on_error=errors.append))
    assert "provider timed out" in manager.compaction_status("20", "10")
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    monkeypatch.setattr("rag_memory._utcnow", lambda: future)
    asyncio.run(manager.summarize_recent_to_ltm(on_error=errors.append))
    assert (
        callback.await_count == 2
        and callback.await_args_list[0] == callback.await_args_list[1]
    )
    assert "Retry eligible" not in manager.compaction_status("20", "10")
    manager._db.close()


@pytest.mark.parametrize("kind", ["mismatch", "single", "provider"])
def test_only_a_smaller_retry_is_eligible_at_the_next_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """An identical request still waits an hour after a failed provider call or singleton."""
    now = datetime.now(timezone.utc)
    monkeypatch.setattr("rag_memory._utcnow", lambda: now)
    memory = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(memory))
    if kind == "single":
        memory._db.execute("DELETE FROM vectors WHERE id!='101'")
    bad = json.dumps({"facts": [{**NOTE, "quote": "bad quote"}], "recap": []})
    response = TimeoutError("provider busy") if kind == "provider" else bad
    fn = AsyncMock(side_effect=[response, EMPTY, EMPTY])
    memory._ltm_summarizer_fn = fn
    errors = []
    asyncio.run(memory.summarize_recent_to_ltm(on_error=errors.append))
    assert len(errors) == 1 and fn.await_count == 1
    now += timedelta(minutes=9, seconds=59)
    asyncio.run(memory.summarize_recent_to_ltm(min_posts=40, on_error=errors.append))
    assert fn.await_count == 1
    now += timedelta(seconds=1)
    asyncio.run(memory.summarize_recent_to_ltm(min_posts=40, on_error=errors.append))
    assert fn.await_count == (3 if kind == "mismatch" else 1)
    if kind != "mismatch":
        now += timedelta(minutes=50)
        asyncio.run(
            memory.summarize_recent_to_ltm(min_posts=40, on_error=errors.append)
        )
        assert fn.await_count == 2
    assert "Retry eligible" not in memory.compaction_status("20", "10")
    memory._db.close()


@pytest.mark.parametrize("change", ["pruned", "aged", "edited"])
def test_missing_original_is_reported_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """A missing source cannot turn into a false receipt even if the room goes silent."""
    manager = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(manager))
    callback = AsyncMock(side_effect=[TimeoutError("busy"), EMPTY])
    manager._ltm_summarizer_fn = callback
    errors = []
    asyncio.run(manager.summarize_recent_to_ltm(on_error=errors.append))
    assert len(errors) == 1
    if change == "pruned":
        manager._db.execute("DELETE FROM vectors WHERE id='101'")
    elif change == "edited":
        manager._db.execute("UPDATE vectors SET content='Revised' WHERE id='101'")
    future = datetime.now(timezone.utc) + timedelta(
        hours=170 if change == "aged" else 2
    )
    monkeypatch.setattr("rag_memory._utcnow", lambda: future)
    asyncio.run(manager.summarize_recent_to_ltm(on_error=errors.append))
    manager._db.close()
    manager = RAGMemoryManager(str(tmp_path))
    status = manager.compaction_status("20", "10")
    if change == "edited":
        assert "Compaction gap" not in status and "1 edited" in status
    else:
        assert f"Compaction gap: {3 if change == 'aged' else 1} original" in status
    assert "Retry eligible" not in status and "busy" not in status
    assert "Compaction gap" not in manager.compaction_status("21", "10")
    asyncio.run(populate(manager, start=501))
    manager._ltm_summarizer_fn = AsyncMock(return_value=EMPTY)
    asyncio.run(manager.summarize_recent_to_ltm(on_error=errors.append))
    status = manager.compaction_status("20", "10")
    assert "Compaction gap" not in status and "1 edited" not in status
    asyncio.run(manager.clear_channel_memory("10"))
    assert "Compaction gap" not in manager.compaction_status("20", "10")
    manager._db.close()


@pytest.mark.parametrize("change", ["edited", "pruned", "retained"])
def test_second_failure_keeps_the_first_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """A later rejection must not erase the first batch's lost or unverified source versions."""
    now = datetime.now(timezone.utc)
    monkeypatch.setattr("rag_memory._utcnow", lambda: now)
    memory = RAGMemoryManager(str(tmp_path))
    asyncio.run(populate(memory))
    bad = json.dumps({"facts": [{**NOTE, "quote": "bad quote"}], "recap": []})
    errors = []
    memory._ltm_summarizer_fn = AsyncMock(side_effect=[bad, TimeoutError("busy")])
    asyncio.run(memory.summarize_recent_to_ltm(on_error=errors.append))
    if change == "pruned":
        memory._db.execute("DELETE FROM vectors WHERE id='103'")
    elif change == "edited":
        memory._db.execute("UPDATE vectors SET content='Revised' WHERE id='103'")
    now += timedelta(minutes=11)
    asyncio.run(memory.summarize_recent_to_ltm(on_error=errors.append))
    assert len(errors) == 2 and "busy" in memory.compaction_status("20", "10")
    memory._db.close()
    memory = RAGMemoryManager(str(tmp_path))
    memory._ltm_summarizer_fn = AsyncMock(return_value=EMPTY)
    now += timedelta(minutes=61)
    asyncio.run(memory.summarize_recent_to_ltm(on_error=errors.append))
    status = memory.compaction_status("20", "10")
    assert ("Compaction gap: 1 original" in status) is (change == "pruned")
    assert ("1 edited" in status) is (change == "edited")
    assert "Retry eligible" not in status and "busy" not in status
    memory._db.close()


@pytest.mark.parametrize("target", [180, 260, 440])
def test_budget_remains_exact_when_ordinary_context_is_clipped(target: int) -> None:
    """A tight request can drop the rest of the details without exposing placeholder totals."""
    from context_budget import TurnDetails

    bot = _bot(_Memory())
    messages = [
        {"role": "system", "content": "core"},
        {
            "role": "system",
            "content": TurnDetails.render(["123" * 800, "234" * 400], (0, 0, 0, 0)),
        },
        {"role": "user", "content": "hello"},
    ]
    tools = [{"description": ""}]
    tools[0]["description"] = "D" * 200
    length = schema_tokens(tools)
    budget = length + target + token_count("core") + token_count("hello")
    bot._control["prompt_context_tokens"] = budget
    final = DameCurieBot._apply_prompt_budget(bot, messages, tools)
    total = sum(map(message_tokens, final)) + length
    assert total <= budget
    assert "Harness budget in tokens" in final[1]["content"]
    assert f"{total:06}/{budget:06}" in final[1]["content"]
    assert f"{length:06} for tool schemas" in final[1]["content"]


def test_embedding_failure_cannot_impersonate_a_zero_note_limit() -> None:
    """Compaction has independent receipts, even if the vector service cannot start."""
    memory = _Memory()
    memory.rag_search = AsyncMock()
    memory.embeddings_enabled = Mock(side_effect=RuntimeError("index closed"))
    bot = _bot(
        memory, {"long_term_memory_enabled": True, "long_term_memory_max_items": 5}
    )
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    result = asyncio.run(
        DameCurieBot._build_messages(bot, msg, "What happened yesterday?")
    )
    text = "\n".join(m["content"] for m in result)
    assert "index closed" in text and "long-term note limit is zero" not in text
    assert "No compaction receipts here." in text


def test_context_separates_duplicate_deliveries_from_lost_tool_results() -> None:
    """A Discord delivery is already on screen. Its duplicate record costs no tool slot in the report."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(
        return_value=[
            {
                "message_id": "807",
                "author_id": "1",
                "author": "Curie",
                "content": "Found the red kite.",
            },
            {
                "is_tool": True,
                "tool_name": "send_message",
                "tool_message_ids": ["807"],
                "tool_result": "Tool send_message: __MESSAGE_SENT__\nFound the red kite.",
            },
        ]
    )
    bot = _bot(memory)
    prompt = asyncio.run(DameCurieBot._build_messages(bot, _message(), "The red one?"))
    text = "\n".join(m["content"] for m in prompt)
    assert "Duplicate deliveries omitted: 1." in text and "tool notes 0/0" in text
    assert text.count("Found the red kite.") == 1


def test_only_available_message_search_is_recommended() -> None:
    """The notes tool also works when Discord search is disabled."""
    from tool_prompts import tool_system_prompt

    for enabled in (False, True):
        names = ["search_notes"] + (["search_messages"] if enabled else [])
        prompt = tool_system_prompt(names, {}, native=True)
        assert ("Use search_messages for live Discord" in prompt) is enabled
        assert "search_transcript" not in prompt
        assert "Quote only the speaker's own words" in prompt


def test_tool_round_eviction_cannot_claim_a_lookup_was_lost() -> None:
    """The report distinguishes overflow in the active tool conversation from dropped background notes."""
    bot = _bot(
        _Memory(ltm=[{"content": "Rook has the key."}]),
        {"long_term_memory_enabled": True},
    )
    base = asyncio.run(DameCurieBot._build_messages(bot, _message(), "Any old notes?"))
    tail = [
        {"role": "assistant", "content": "first call"},
        {"role": "user", "content": "=== TOOL RESULTS ===\n" + "123" * 34000},
        {"role": "assistant", "content": "second call"},
        {"role": "user", "content": "=== TOOL RESULTS ===\ndone"},
    ]
    result = DameCurieBot._apply_prompt_budget(bot, base + tail)
    text = "\n".join(m["content"] for m in result)
    assert "Prompt budget removed 1 older tool round" in text
    assert "Rook has the key." in text and "Lookups selected" in text
    assert result[-2:] == tail[-2:] and "first call" not in text


def test_tool_reports_the_active_request_without_sharing_counts_with_a_job(
    tmp_path: Path,
) -> None:
    """The model can inspect live costs without rewriting the cacheable prompt."""
    from jobs import JOB_TURN
    from memory_tools import ContextStatusTool
    from turn_budget import ForegroundTurn, reset_foreground_turn, set_foreground_turn

    memory = RAGMemoryManager(str(tmp_path))
    bot = _bot(memory, {"long_term_memory_enabled": True})
    msg = _message()
    msg.guild = SimpleNamespace(id=20)
    reader = ContextStatusTool(bot)
    token = set_foreground_turn(ForegroundTurn.from_controls({}))
    try:
        base = [
            {"role": "system", "content": "core"},
            {"role": "user", "content": "hello"},
        ]
        tail = [
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "result"},
        ]
        tools = [{"type": "function"}]
        n = schema_tokens(tools)
        assert DameCurieBot._apply_prompt_budget(bot, base + tail, tools) == base + tail
        report = asyncio.run(reader.execute(msg))
        total = sum(map(message_tokens, base + tail)) + n
        assert f"Last fitted request: {total} text tokens" in report
        assert f"{n} for tool schemas and {sum(map(message_tokens, tail))} for earlier tool rounds" in report
        assert "32 points and 4096 prompt tokens" in report
        background = JOB_TURN.set(True)
        try:
            DameCurieBot._apply_prompt_budget(bot, base)
            assert "Last fitted request" not in asyncio.run(reader.execute(msg))
        finally:
            JOB_TURN.reset(background)
        assert asyncio.run(reader.execute(msg)) == report
    finally:
        reset_foreground_turn(token)
    assert "Last fitted request" not in asyncio.run(reader.execute(msg))
    memory._db.close()


@pytest.mark.parametrize("expand", [True, False])
def test_channel_recap_can_follow_a_source_out_of_the_prompt(expand: bool) -> None:
    """Check local and final schema pressure at the provider boundary."""
    memory = _Memory()
    line = "Oregano needs a spare sail."
    memory.get_channel_recap.return_value = [
        SimpleNamespace(
            open=True,
            text=line,
            time=datetime.now().astimezone().isoformat(),
            sources=(("12", "8"),),
        )
    ]
    rows = [
        {"message_id": str(i), "author": "Ash", "content": f"entry {i} " + "x" * 122}
        for i in range(10, 50)
    ]
    memory.get_channel_memory = AsyncMock(return_value=rows)
    bot = _bot(
        memory,
        {
            "memory_history_messages": 40,
            "long_term_memory_enabled": True,
            "memory_context_tokens": 30000,
        },
    )
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "What happened next?"))
    history = next(m["content"] for m in result if isinstance(m["content"], Transcript))
    assert "entry 12 " in history and line not in history
    block_size = token_count(history) - token_count(Transcript.render(list(history.rows[5:]), 5))
    if expand:
        tools = [
            {"type": "function", "function": {"name": "lookup", "description": ""}}
        ]
        size = schema_tokens(tools) + sum(map(message_tokens, result))
        bot._control["prompt_context_tokens"] = size + 12
        tools[0]["function"]["description"] = "123" * block_size
        final = DameCurieBot._apply_prompt_budget(bot, result, tools)
    else:
        tools = []
        bot._control["memory_context_tokens"] = token_count(history) - block_size + 12
        final = asyncio.run(
            DameCurieBot._build_messages(bot, msg, "What happened next?")
        )
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model")
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    asyncio.run(provider.generate_response(final, tools=tools))
    (payload,) = provider._session.payloads
    output = "\n".join(m["content"] for m in payload["messages"])
    assert "entry 12 " not in output
    assert line in output and "Recap 1/1" in output
    assert ("Posts 30/40" if expand else "Posts 35/40") in output
    assert "entry 40 " in output and "entry 49 " in output
    assert "What happened next?" in output
    assert len(history.rows) == 40 and line not in history


def test_recap_trade_rechecks_the_posts_it_just_removed() -> None:
    """Reclaim a second point when the first one moves the transcript boundary."""
    rows = [(False, f"line {i:02} " + "123" * 92) for i in range(20)]
    history = Transcript.render(rows, 10)
    latest = RecapLine("decision", "The sail is orange.", 21)
    middle = RecapLine("boat", "The boat is green.", 11)
    plan = RecapPlan((latest, middle, latest), 500, 30)
    fitted = plan.apply(history, token_count(history))
    assert len(fitted.rows) == 10
    assert fitted.included == ("decision", "boat")
    assert fitted.count("The sail is orange.") == 1
    assert token_count(fitted) <= token_count(history)


@pytest.mark.parametrize("dm", [True, False])
def test_watcher_activity_is_separate_from_compaction(dm: bool) -> None:
    """The report describes only this queue, even with no room recaps."""
    from memory_tools import ContextStatusTool

    memory = _Memory()
    bot = _bot(memory, {"cross_context_enabled": True, "long_term_memory_enabled": False})
    bot._deferred_context = {"123": {"8": object(), "9": object()}, "98": {"4": object()}}
    message = _message()
    if not dm:
        message.guild = SimpleNamespace(id=22)
    tool = ContextStatusTool(bot)
    prompt = asyncio.run(DameCurieBot._build_messages(bot, message, "How are notes saved?"))
    report = next(m["content"] for m in prompt if m["content"].startswith("Local context."))
    status = asyncio.run(tool.execute(message, channel_id="98"))
    for text in (report, status):
        assert "Fact watcher" in text and "2 pending here" in text
        assert "1 pending" not in text and "3 pending" not in text
    assert "auxiliary profile" in status and "may skip" in status
    assert ("Direct messages" if dm else "disabled") in status
    bot._control["cross_context_extract_enabled"] = False
    assert "Fact watcher is off" in asyncio.run(tool.execute(message))


@pytest.mark.parametrize("limit", [98_304, 1_000_000, 1_048_576])
def test_meter_counts_its_own_final_digits(limit: int) -> None:
    """A seven-digit allowance costs an extra token in a small request."""
    from context_budget import TurnDetails

    bot = _bot(_Memory())
    bot._control["prompt_context_tokens"] = limit
    messages = [
        {"role": "system", "content": "core"},
        {"role": "system", "content": TurnDetails.render(["status"], (0, 0, 0, 0))},
        {"role": "user", "content": "hello"},
    ]
    fitted = DameCurieBot._apply_prompt_budget(bot, messages)
    count = sum(map(message_tokens, fitted))
    assert f"{count:06}/{limit:06}" in fitted[1]["content"]
    assert DameCurieBot._apply_prompt_budget(bot, fitted) == fitted


def test_recap_can_stand_alone_when_no_post_fits() -> None:
    """An empty transcript must not hide both an open point and the same durable fact."""
    line = "Return the boat keys tomorrow."
    memory = _Memory(ltm=[{"content": line}])
    memory.get_channel_recap.return_value = [
        SimpleNamespace(open=True, text=line, time=datetime.now(timezone.utc).isoformat(), sources=(("9", "8"),))
    ]
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "9", "author": "Ash", "content": "The original message."}
    ])
    bot = _bot(memory, {"memory_history_messages": 40, "memory_context_tokens": 1, "long_term_memory_enabled": True})
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    messages = asyncio.run(DameCurieBot._build_messages(bot, msg, "Any plans?"))
    text = "\n".join(m["content"] for m in messages)
    assert text.count(line) == 1
    assert "Recap 1/1" in text and "[open]" in text
    assert "The original message." not in text
    assert "Posts 0/1" in text
    assert "0/1 transcript tokens" in text


def test_room_reports_limits_without_an_eligible_recap() -> None:
    """She can check all five ceilings without spending a tool round on context_status."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "17", "author": "Ash", "content": "Ready?"}
    ])
    memory.get_channel_recap.return_value = []
    bot = _bot(memory, {"memory_context_tokens": 2705, "long_term_memory_enabled": True})
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    messages = asyncio.run(DameCurieBot._build_messages(bot, msg, "Any plans?"))
    text = "\n".join(m["content"] for m in messages)
    assert "/098304 base" in text and "032768 extra for tool rounds" in text
    assert "/2705 transcript tokens" in text
    assert "Recap 0/0 eligible points, 0 tokens" in text
    assert "32 points and 4096 prompt tokens" in text


@pytest.mark.parametrize("over", [0, 50])
def test_meter_fits_a_full_million_token_request(over: int) -> None:
    """The actual meter must fit even when the estimate was exactly full before rendering it."""
    from context_budget import TurnDetails

    limit = 1_000_000
    bot = _bot(_Memory(), {"prompt_context_tokens": limit})
    messages = [
        {"role": "system", "content": "core"},
        {"role": "system", "content": TurnDetails.render(["status " * 120], (0, 0, 0, 0))},
        {"role": "user", "content": "hello"},
    ]
    content = sum(map(message_tokens, messages))
    tools = [{"description": ""}]
    tools[0]["description"] = "123" * (limit + over - content - schema_tokens(tools))
    assert content + schema_tokens(tools) == limit + over
    fitted = DameCurieBot._apply_prompt_budget(bot, messages, tools)
    count = sum(map(message_tokens, fitted)) + schema_tokens(tools)
    assert count <= limit and f"{count:06}/{limit:06}" in fitted[1]["content"]
    assert fitted[0] == messages[0] and fitted[-1] == messages[-1]
    assert DameCurieBot._apply_prompt_budget(bot, fitted, tools) == fitted


def test_recap_that_enters_after_trimming_can_expand_the_usage_line() -> None:
    """Showing a four-digit recap count can cost another token. Make room for it."""
    from context_budget import ContextSnapshot

    rows = [(False, "123" * 1700), (False, "456" * 1100 + "fresh")]
    history = Transcript.render(rows, 1)
    points = tuple(RecapLine(str(i), "123" * 216, 2) for i in range(5))
    plan = RecapPlan(points, 1200, 2)
    full = plan.apply(history, 4000)
    goal = plan.apply(Transcript.render(rows[-1:], 1), 2400)
    assert not full.recap and token_count(goal.recap) > 1000
    report = ContextSnapshot(2, 0, (), len(points), "complete", 4000)
    messages = [
        {"role": "system", "content": "core"},
        {"role": "user", "content": full},
        {"role": "system", "content": report.report(full, None)},
        {"role": "system", "content": "extra " * 60},
        {"role": "user", "content": "question"},
    ]
    budget = sum(map(message_tokens, messages)) - token_count(full) + token_count(goal)
    assert token_count(report.report(goal, None)) > token_count(messages[2]["content"])
    bot = _bot(_Memory(), {"prompt_context_tokens": budget})
    fitted = DameCurieBot._apply_prompt_budget(bot, messages)
    assert sum(map(message_tokens, fitted)) <= budget
    assert "fresh" in fitted[1]["content"] and fitted[1]["content"].included
    assert f"{token_count(fitted[1]['content'].recap)} tokens" in fitted[2]["content"]


def test_recap_spends_old_tool_rows_before_chat() -> None:
    """Past tool output can fund a point without removing the oldest chat block."""
    rows = [(False, f"line {i:02} " + "123" * 65) for i in range(15)]
    rows.insert(10, (True, "tool " * 300))
    rows.insert(13, (True, "recent result"))
    history = Transcript.render(rows, 5)
    plan = RecapPlan((RecapLine("one", "123" * 180, 16),), 512, 20)
    fitted = plan.apply(history, token_count(history))
    assert fitted.included == ("one",)
    assert fitted.rows == tuple(rows[:10] + rows[11:])
    assert token_count(fitted) <= token_count(history)


def test_recap_does_not_measure_a_spare_chat_block_when_there_is_room(monkeypatch: pytest.MonkeyPatch) -> None:
    """A full recap allowance never needs a second transcript with the oldest block removed."""
    import context_budget

    rows = [(False, f"line {i} " + "456" * 180) for i in range(20)]
    history = Transcript.render(rows, 5)
    plan = RecapPlan((RecapLine("one", "unresolved", 21),), 512, 25)
    counter = Mock(wraps=token_count)
    monkeypatch.setattr(context_budget, "token_count", counter)
    fitted = plan.apply(history, token_count(history) + 512)
    assert fitted.rows == history.rows and fitted.included == ("one",)
    assert Transcript.render(rows[5:], 5) not in [call.args[0] for call in counter.call_args_list]


def test_unused_recap_allocation_can_hold_another_saved_fact(monkeypatch: pytest.MonkeyPatch) -> None:
    """A room without a recap need not leave its whole allocation unused."""
    from context_budget import allocate

    memory = _Memory(ltm=[{"content": "First " + "123" * 70}, {"content": "Second " + "456" * 70}])
    memory.get_channel_memory = AsyncMock(return_value=[{"message_id": "17", "author": "Ash", "content": "Ready?"}])
    memory.get_channel_recap.return_value = []
    bot = _bot(memory, {"long_term_memory_enabled": True, "entity_memory_enabled": False})
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    bot._control["memory_history_messages"] = 0
    assert DameCurieBot._context_budget_plan(bot, msg, "Update?", []).budget_for("recap") == 0
    bot._control["memory_history_messages"] = 40
    plan = allocate(3000, disabled={"entity", "facts", "web"})
    plan.tiers["ltm"].budget = 110
    plan.tiers["recap"].budget = 200
    monkeypatch.setattr(DameCurieBot, "_context_budget_plan", Mock(return_value=plan))
    messages = asyncio.run(DameCurieBot._build_messages(bot, msg, "Update?"))
    text = "\n".join(m["content"] for m in messages)
    assert "First 123" in text and "Second 456" in text
    assert 110 < plan.tiers["ltm"].used <= 310
