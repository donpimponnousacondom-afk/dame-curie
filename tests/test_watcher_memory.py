"""Preserve attribution and make unsuccessful extractions visible to the bot."""

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import DameCurieBot
from error_reporting import FailureNotices
from message_pipeline import ReplyQueue
from providers import OpenAICompatibleProvider
from rag_memory import RAGMemoryManager
from test_generation_policy import _watcher_message, shared_bot as shared_bot
from test_providers import FakeResponse, FakeSequenceSession
from watch_policy import ExtractionScore


@pytest.fixture()
def watcher(shared_bot: DameCurieBot) -> DameCurieBot:
    """Bound the test to one speaker and one extraction."""
    bot = shared_bot
    bot.memory = SimpleNamespace(
        add_shared_context=AsyncMock(return_value="saved"),
        add_entity_fact=AsyncMock(return_value=("entity", True)),
        graph=Mock(),
    )
    bot._failure_notices = FailureNotices()
    return bot


@pytest.fixture()
def room(watcher: DameCurieBot) -> DameCurieBot:
    """Include the real reply queue and watcher admission path."""
    watcher._replying_channels = set()
    watcher._reply_queue = ReplyQueue()
    watcher._deferred_context = {}
    watcher._context_tasks = {}
    watcher._control["cross_context_extract_threshold"] = 0.0
    return watcher


def _post(mid: int, channel: int = 8) -> SimpleNamespace:
    """Keep the text constant so only Discord IDs distinguish the posts."""
    message = _watcher_message()
    message.id = mid
    message.channel.id = channel
    return message


@pytest.mark.parametrize("event", ["edit", "delete", "raw"])
def test_watcher_covers_changes_during_inbound_processing(room: DameCurieBot, event: str) -> None:
    """The first await for a reply parent must not let an old fact escape."""
    from test_message_updates import _message

    original = _message(11, "I chose Oregano for my boat.")
    newer = _message(11, "I chose Parsley for my boat.")
    room._connection = SimpleNamespace(user=SimpleNamespace(id=1))
    room._load_control = Mock()
    room._control.update(store_memory=event != "delete", process_images=False)
    room.add_message_to_memory = AsyncMock()
    room.rem_log = None
    room.command_prefix = "!"
    room._cooldowns = {}
    room._stop_until = {}
    room._active_requests = {}
    room._active_request_user = {}
    room._get_channel_lock = Mock(return_value=asyncio.Lock())
    room._channel_lock_timeout = Mock(return_value=1)
    room._recent_users = {}
    room._extract_context_media = AsyncMock(return_value=[])
    room.get_channel = Mock(return_value=original.channel)
    original.channel.fetch_message = AsyncMock(return_value=newer)

    async def resolve(message: SimpleNamespace) -> None:
        """Simulate an edit or delete before the initial history write can finish."""
        if event == "edit":
            await room._refresh_edited_message(newer)
        elif event == "delete":
            await room.on_raw_message_delete(SimpleNamespace(channel_id=22, message_id=11))
        else:
            await room.on_raw_message_edit(SimpleNamespace(
                channel_id=22, message_id=11, cached_message=None, data={"content": newer.content}
            ))
        assert not room._context_tasks

    async def run() -> None:
        """Let the background worker start only after the foreground has made its decision."""
        room._ensure_reply_chain_resolved = resolve
        await room._on_message_impl(original)
        await asyncio.gather(*room._context_tasks)

    asyncio.run(run())
    if event == "delete":
        room.ai_provider.generate_response.assert_not_awaited()
    else:
        room.ai_provider.generate_response.assert_awaited_once()
        user = room.ai_provider.generate_response.await_args.args[0][-1]["content"]
        assert newer.content in user and original.content not in user
        room.add_message_to_memory.assert_awaited_once()
        assert newer.content in room.add_message_to_memory.await_args.args[1]["content"]
    original.channel.fetch_message.assert_not_awaited()
    assert not room._deferred_context


def test_foreground_slot_delay_keeps_the_waiting_post(room: DameCurieBot) -> None:
    """A foreground reply can start while a check waits for capacity."""
    async def acquire(timeout: float, *, key: str) -> None:
        """Exhaust the slot timeout without sending a model request."""
        room._replying_channels.add("8")
        raise TimeoutError

    async def run() -> None:
        """Only the wait for capacity repeats, after the room goes idle."""
        room._acquire_ai_slot.side_effect = acquire
        room._maybe_schedule_context_extraction(_post(11))
        await asyncio.gather(*room._context_tasks)
        assert list(room._deferred_context["8"]) == ["11"]
        room._acquire_ai_slot.side_effect = None
        room._replying_channels.clear()
        room._flush_deferred_context_extraction("8")
        await asyncio.gather(*room._context_tasks)

    asyncio.run(run())
    _, report = room._failure_notices.pending("8")
    assert report and "message 11" in report and "slot" in report
    room.ai_provider.generate_response.assert_awaited_once()
    room._release_ai_slot.assert_awaited_once()
    assert not room._deferred_context


def test_waiting_room_gets_a_turn_before_a_busy_room_drains(
    room: DameCurieBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A steady stream in the first room cannot own the last worker."""
    monkeypatch.setattr("bot._MAX_CONTEXT_WORKERS", 1)
    room._extract_shared_context_fact = AsyncMock(return_value=True)

    async def run() -> None:
        """Serve the oldest post in one room, then yield to the other room."""
        for mid, channel in ((11, 8), (12, 8), (13, 9)):
            room._maybe_schedule_context_extraction(_post(mid, channel))
        for _ in range(3):
            await asyncio.gather(*room._context_tasks)
            # Even a completed task schedules its done callback for the next turn.
            await asyncio.sleep(0)

    asyncio.run(run())
    assert [call.args[0].id for call in room._extract_shared_context_fact.await_args_list] == [11, 13, 12]
    assert not room._deferred_context


def test_busy_room_keeps_each_admitted_post_and_its_score(room: DameCurieBot) -> None:
    """A later extraction must not change the admission decision for an earlier post."""
    room._control["cross_context_extract_threshold"] = 0.25
    room._extraction_score = Mock(
        side_effect=[ExtractionScore(value=v) for v in (0.25, 0.2, 0.5, 0.4)]
    )
    room._extract_shared_context_fact = AsyncMock(return_value=True)

    async def run() -> None:
        """Repeat an event and a flush while another turn holds this room."""
        room._replying_channels.add("8")
        for mid in (11, 12, 13, 11, 14):
            room._maybe_schedule_context_extraction(_post(mid))
        assert not room._context_tasks and room._extraction_score.call_count == 4
        room._replying_channels.clear()
        room._flush_deferred_context_extraction("8")
        room._flush_deferred_context_extraction("8")
        assert len(room._context_tasks) == 1
        await asyncio.gather(*room._context_tasks)

    asyncio.run(run())
    assert room._extraction_score.call_count == 4
    assert [
        (call.args[0].id, call.kwargs["score"])
        for call in room._extract_shared_context_fact.await_args_list
    ] == [(11, 0.25), (13, 0.5), (14, 0.4)]
    assert not room._context_tasks and not room._deferred_context


def test_new_reply_during_slot_wait_defers_the_same_post(room: DameCurieBot) -> None:
    """Releasing the model slot must let the foreground reply run first."""
    waiting, release, answered = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def acquire(timeout: float, *, key: str) -> None:
        """Block this watcher at the background admission boundary."""
        assert timeout == 120 and key == "extract:8"
        waiting.set()
        await release.wait()

    async def reply(message: SimpleNamespace, content: str) -> None:
        """Keep the reply active until the test cancels it."""
        await asyncio.Event().wait()

    async def generate(messages: list[dict], *, timeout: float) -> str:
        """Signal that the deferred request reached the provider."""
        answered.set()
        return '{"should_store":false}'

    async def run() -> None:
        """Submit a reply before the first slot opens, then cancel that reply."""
        room._acquire_ai_slot.side_effect = acquire
        room.ai_provider.generate_response.side_effect = generate
        room._reply_queue = ReplyQueue(on_idle=room._flush_deferred_context_extraction)
        room._reply_queue.bind(reply)
        room._maybe_schedule_context_extraction(_post(11))
        await asyncio.wait_for(waiting.wait(), timeout=1)
        room._maybe_schedule_context_extraction(_post(11))
        room._reply_queue.submit("8", _post(12), "reply", directed=True)
        release.set()
        await asyncio.gather(*room._context_tasks)
        room.ai_provider.generate_response.assert_not_awaited()
        room._release_ai_slot.assert_awaited_once()
        assert room._reply_queue.cancel_channel("8")
        await asyncio.wait_for(answered.wait(), timeout=1)
        await asyncio.gather(*room._context_tasks)

    asyncio.run(run())
    room.ai_provider.generate_response.assert_awaited_once()
    assert room._release_ai_slot.await_count == 2
    assert not room._context_tasks and not room._deferred_context


def test_slow_room_does_not_block_another_room_or_drop_a_waiter(
    room: DameCurieBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two independent workers can run. Finishing one must wake the third room."""
    monkeypatch.setattr("bot._MAX_CONTEXT_WORKERS", 2)
    started, release, other_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen = []

    async def extract(message: SimpleNamespace, score: float) -> bool:
        """Hold the first post while new work arrives in three rooms."""
        seen.append(message.id)
        if message.id == 11:
            started.set()
            await release.wait()
        if message.id == 14:
            other_done.set()
        return True

    async def run() -> None:
        """Let the other two rooms finish before releasing the first one."""
        room._extract_shared_context_fact = extract
        room._maybe_schedule_context_extraction(_post(11))
        await asyncio.wait_for(started.wait(), timeout=1)
        (first,) = room._context_tasks
        room._maybe_schedule_context_extraction(_post(12))
        room._maybe_schedule_context_extraction(_post(13, 9))
        room._maybe_schedule_context_extraction(_post(14, 10))
        assert len(room._context_tasks) == 2
        await asyncio.wait_for(other_done.wait(), timeout=1)
        assert seen == [11, 13, 14]
        release.set()
        await first

    asyncio.run(run())
    assert seen == [11, 13, 14, 12]
    assert not room._context_tasks and not room._deferred_context


def test_one_room_cannot_take_all_the_waiting_slots(
    room: DameCurieBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reserve one first post for another worker even when chat blocks both rooms."""
    monkeypatch.setattr("bot._MAX_PENDING_EXTRACTIONS", 3)
    monkeypatch.setattr("bot._MAX_CONTEXT_WORKERS", 2)
    room._replying_channels.update({"8", "9"})
    for mid in (11, 12, 13):
        room._maybe_schedule_context_extraction(_post(mid))
    room._maybe_schedule_context_extraction(_post(14, 9))
    assert list(room._deferred_context["9"]) == ["14"]
    assert list(room._deferred_context["8"]) == ["11", "12"]
    assert "message 13" in room._failure_notices.pending("8")[1]
    assert room._failure_notices.pending("9") == (0, None)


def test_failed_worker_names_the_affected_message(room: DameCurieBot) -> None:
    """An unexpected crash on the second post must name that post."""
    room._extract_shared_context_fact = AsyncMock(side_effect=[True, KeyError("missing field")])

    async def run() -> None:
        """Observe the uncaught error after the callback records its cause."""
        room._maybe_schedule_context_extraction(_post(11))
        room._maybe_schedule_context_extraction(_post(12))
        with pytest.raises(KeyError, match="missing field"):
            await asyncio.gather(*room._context_tasks)

    asyncio.run(run())
    _, report = room._failure_notices.pending("8")
    assert report and "message 12" in report and "missing field" in report
    assert not room._deferred_context


def test_overflow_reports_the_exact_post_to_its_room(
    room: DameCurieBot, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Reject overflow visibly and keep all admitted messages."""
    monkeypatch.setattr("bot._MAX_PENDING_EXTRACTIONS", 2)
    monkeypatch.setattr("bot._MAX_CONTEXT_WORKERS", 1)
    room._replying_channels.add("8")
    for mid in (11, 12, 11, 13):
        room._maybe_schedule_context_extraction(_post(mid))
    assert list(room._deferred_context["8"]) == ["11", "12"]
    _, report = room._failure_notices.pending("8")
    assert report and "message 13" in report and "queue is full" in report
    assert "message 13" in caplog.text and "queue is full" in caplog.text
    assert room._failure_notices.pending("9") == (0, None)


@pytest.mark.parametrize(
    "change",
    [
        {"cross_context_enabled": False},
        {"cross_context_extract_enabled": False},
        {"bot_enabled": False},
        {"blocked_channels": ["8"]},
        {"ignore_users": ["7"]},
    ],
)
def test_deferred_posts_obey_current_controls(room: DameCurieBot, change: dict) -> None:
    """A control change can revoke an admission while the foreground runs."""

    async def run() -> None:
        """Close the room or disable the watcher between admission and flush."""
        room._replying_channels.add("8")
        room._maybe_schedule_context_extraction(_post(11))
        room._control.update(change)
        room._replying_channels.clear()
        room._flush_deferred_context_extraction("8")
        await asyncio.gather(*room._context_tasks)

    asyncio.run(run())
    room._acquire_ai_slot.assert_not_awaited()
    assert not room._deferred_context


def test_failed_post_does_not_consume_the_next_one(room: DameCurieBot) -> None:
    """Keep the original provider failure visible when the next extraction succeeds."""
    room.ai_provider.generate_response.side_effect = [
        "invalid JSON",
        '{"should_store":true,"summary":"Uses Python."}',
    ]

    async def run() -> None:
        """Release both posts behind the same foreground turn."""
        room._replying_channels.add("8")
        for mid in (11, 12):
            room._maybe_schedule_context_extraction(_post(mid))
        room._replying_channels.clear()
        room._flush_deferred_context_extraction("8")
        await asyncio.gather(*room._context_tasks)

    asyncio.run(run())
    _, report = room._failure_notices.pending("8")
    assert report and "JSONDecodeError" in report and "message 11" in report
    room.memory.add_shared_context.assert_awaited_once()
    assert room.memory.add_shared_context.await_args.args[0]["source_message_id"] == "12"
    assert room._release_ai_slot.await_count == 2


def test_only_the_current_post_reaches_the_watcher(room: DameCurieBot) -> None:
    """A queued post can change or disappear before its first provider call."""
    room._control["store_memory"] = False
    room._extract_context_media = AsyncMock(return_value=[])
    room._dispatch_plugin_event = Mock()
    edited = _post(11)
    edited.content = "I prefer Python on Mondays."

    async def run() -> None:
        """Update one post and remove the rest through Discord's delete events."""
        room._replying_channels.add("8")
        for mid in (11, 12, 13, 14, 15):
            room._maybe_schedule_context_extraction(_post(mid))
        assert await room._refresh_edited_message(edited)
        await room.on_message_delete(_post(12))
        await room.on_raw_message_delete(SimpleNamespace(channel_id=8, message_id=13))
        await room.on_raw_bulk_message_delete(
            SimpleNamespace(channel_id=8, message_ids={14, 15})
        )
        room._replying_channels.clear()
        room._flush_deferred_context_extraction("8")
        await asyncio.gather(*room._context_tasks)

    asyncio.run(run())
    room.ai_provider.generate_response.assert_awaited_once()
    _, request = room.ai_provider.generate_response.await_args.args[0]
    assert edited.content in request["content"]
    assert not room._deferred_context


def test_edit_during_extraction_commits_only_the_revised_fact(room: DameCurieBot) -> None:
    """An old answer must not replace the message that arrived during the request."""
    room._control["store_memory"] = False
    room._extract_context_media = AsyncMock(return_value=[])
    newer = _post(11)
    newer.content = "I prefer Python on Mondays."

    async def generate(messages: list[dict], *, timeout: float) -> str:
        """Supply a stale answer and a valid one for the same Discord ID."""
        if newer.content not in messages[1]["content"]:
            assert await room._refresh_edited_message(newer)
            return '{"should_store":true,"summary":"Old preference."}'
        return '{"should_store":true,"summary":"Python on Mondays."}'

    async def run() -> None:
        """Keep the original provider call in progress until Discord reports the edit."""
        room.ai_provider.generate_response.side_effect = generate
        room._maybe_schedule_context_extraction(_post(11))
        await asyncio.gather(*room._context_tasks)

    asyncio.run(run())
    assert room.ai_provider.generate_response.await_count == 2
    room.memory.add_shared_context.assert_awaited_once()
    assert room.memory.add_shared_context.await_args.args[0]["content"] == "Python on Mondays."
    assert not room._deferred_context


def test_delete_during_a_request_prevents_a_stale_write(room: DameCurieBot) -> None:
    """Discord can remove the source before its fact reaches storage."""

    async def generate(messages: list[dict], *, timeout: float) -> str:
        """Delete the post after the request starts and before its answer arrives."""
        await room.on_raw_message_delete(SimpleNamespace(channel_id=8, message_id=11))
        return '{"should_store":true,"summary":"Deleted preference."}'

    async def run() -> None:
        """Run the actual watcher through the mocked provider."""
        room.ai_provider.generate_response.side_effect = generate
        room._maybe_schedule_context_extraction(_post(11))
        await asyncio.gather(*room._context_tasks)

    asyncio.run(run())
    room.ai_provider.generate_response.assert_awaited_once()
    room.memory.add_shared_context.assert_not_awaited()
    assert not room._deferred_context


@pytest.mark.parametrize("already_waiting", [False, True])
def test_shutdown_never_restarts_a_waiting_worker(
    room: DameCurieBot, already_waiting: bool
) -> None:
    """Cancel workers both before their first step and during slot acquisition."""
    waiting = asyncio.Event()

    async def acquire(timeout: float, *, key: str) -> None:
        """Block this worker until shutdown cancels it."""
        waiting.set()
        await asyncio.Event().wait()

    async def run() -> None:
        """Keep two admitted posts behind the active request."""
        room._acquire_ai_slot.side_effect = acquire
        for mid in (11, 12, 13):
            room._maybe_schedule_context_extraction(_post(mid))
        (worker,) = room._context_tasks
        if already_waiting:
            await asyncio.wait_for(waiting.wait(), timeout=1)
        await room._close_context_extractions()
        assert worker.cancelled()

    asyncio.run(run())
    room.ai_provider.generate_response.assert_not_awaited()
    room._release_ai_slot.assert_not_awaited()
    assert not room._context_tasks and not room._deferred_context


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ("I cannot decide", "JSONDecodeError"),
        (
            'Here is the fact: {"should_store":true,"summary":"Hidden"}',
            "JSONDecodeError",
        ),
        ('{"should_store":"false","summary":"A made-up fact"}', "boolean should_store"),
        ('{"summary":"no decision"}', "boolean should_store"),
        ('{"should_store":true}', "without a text summary"),
        ('{"should_store":true,"summary":"a","expires_in_hours":"later"}', "float"),
    ],
)
def test_bad_extraction_is_a_visible_failure(
    watcher: DameCurieBot, reply: str, error: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Invalid watcher data cannot masquerade as an intentional skip or write."""
    watcher.ai_provider.generate_response.return_value = reply
    asyncio.run(watcher._extract_shared_context_fact(_watcher_message()))
    watcher.memory.add_shared_context.assert_not_awaited()
    watcher.memory.add_entity_fact.assert_not_awaited()
    _, report = watcher._failure_notices.pending("8")
    assert report and error in report and error in caplog.text
    assert watcher._failure_notices.pending("9") == (0, None)


def test_real_decision_and_origin_at_http_boundary(watcher: DameCurieBot) -> None:
    """Use the verified Discord identity instead of an ID supplied in the model answer."""
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider(
        "https://provider.invalid/v1", "model", extra_body=settings
    )
    provider.available = True
    response = FakeResponse()
    decision = json.dumps(
        {
            "should_store": True,
            "summary": "Prefers Python.",
            "source_message_id": "wrong",
        }
    )
    response.json = AsyncMock(
        return_value={
            "choices": [{"message": {"role": "assistant", "content": decision}}]
        }
    )
    session = FakeSequenceSession([response])
    provider._session = session
    watcher.ai_provider = provider
    message = _watcher_message()
    message.id = 21
    message.created_at = datetime.now(timezone.utc)
    asyncio.run(watcher._extract_shared_context_fact(message))
    (payload,) = session.payloads
    system, post = payload["messages"]
    assert payload == {"model": "model", **settings, "messages": [system, post]}
    assert "explicitly said" in system["content"] and message.content in post["content"]
    watcher.memory.add_shared_context.assert_awaited_once()
    (entry,) = watcher.memory.add_shared_context.await_args.args
    assert (
        entry["source_message_id"] == "21"
        and entry["source_timestamp"] == message.created_at.isoformat()
    )
    assert entry["scope"] == "user:7" and entry["visibility"] == "private"
    assert watcher._failure_notices.pending("8") == (0, None)


@pytest.mark.parametrize("stage", ["mirror", "graph"])
def test_watcher_identifies_the_successful_write_on_failure(
    watcher: DameCurieBot, stage: str
) -> None:
    """Stop at a failed mirror. A failed graph write cannot look successful either."""
    watcher.ai_provider.generate_response.return_value = json.dumps(
        {
            "should_store": True,
            "summary": "Prefers Python.",
            "triples": [{"s": "root", "rel": "PREFERS", "o": "Python"}],
        }
    )
    if stage == "mirror":
        watcher.memory.add_entity_fact.side_effect = OSError("could not write mirror")
    else:
        watcher.memory.graph.ingest_triples.side_effect = RuntimeError(
            "could not write graph"
        )
    asyncio.run(watcher._extract_shared_context_fact(_watcher_message()))
    watcher.memory.add_shared_context.assert_awaited_once()
    _, report = watcher._failure_notices.pending("8")
    assert (
        report
        and "shared fact was saved" in report
        and f"could not write {stage}" in report
    )
    if stage == "mirror":
        watcher.memory.graph.ingest_triples.assert_not_called()


def test_preserve_shared_authors_links_and_scopes_across_restart(
    tmp_path: Path,
) -> None:
    """A message link, a speaker and a scope can each change the meaning of a note."""
    memory = RAGMemoryManager(str(tmp_path))
    first = {
        "scope": "user:1",
        "content": "Site https://example.invalid/a",
        "source_user_id": "1",
        "visibility": "private",
    }
    cid = asyncio.run(memory.add_shared_context(first))
    old = hashlib.sha256(b"Site").hexdigest()
    memory._db.execute("UPDATE vectors SET content_hash=? WHERE id=?", (old, cid))
    for changes in (
        {"scope": "user:2", "source_user_id": "2"},
        {"content": "Site https://example.invalid/b"},
        {"scope": "guild:3"},
        {"source_user_id": "2"},
        {"visibility": "admin_only"},
        {"source_kind": "admin"},
    ):
        asyncio.run(memory.add_shared_context({**first, **changes}))
    again = asyncio.run(memory.add_shared_context({**first, "source_message_id": "32"}))
    assert again == cid
    memory._db.close()
    memory = RAGMemoryManager(str(tmp_path))
    notes = asyncio.run(memory.list_shared_context())
    assert len(notes) == 7
    assert (
        next(item["source_message_id"] for item in notes if item["id"] == cid) == "32"
    )
    memory._db.close()


def test_edit_all_metadata_once_and_refresh_the_hash(tmp_path: Path) -> None:
    """The edited row keeps each field and no longer owns its old content hash."""
    memory = RAGMemoryManager(str(tmp_path))
    original = {
        "content": "Likes blue",
        "source_message_id": "42",
        "source_timestamp": "2026-03-01T10:00:00Z",
    }
    changed = {
        "content": "Likes silver",
        "scope": "user:13",
        "visibility": "private",
        "tags": ["choice"],
        "expires_at": "2030-01-01",
    }
    cid = asyncio.run(memory.add_shared_context(original))
    assert asyncio.run(memory.update_shared_context(cid, changed))
    assert asyncio.run(memory.add_shared_context(original)) != cid
    notes = asyncio.run(memory.list_shared_context())
    assert len(notes) == 2
    edited = next(item for item in notes if item["id"] == cid)
    assert changed.items() <= edited.items()
    assert "source_message_id" not in edited and "source_timestamp" not in edited
    assert asyncio.run(memory.add_shared_context(changed)) == cid
    memory._db.close()


@pytest.mark.parametrize("kind", ["ltm", "entity"])
def test_embedding_cleanup_cannot_define_fact_identity(
    tmp_path: Path, kind: str
) -> None:
    """A repeat must find an older entry. Different links and mentions keep distinct IDs."""
    memory = RAGMemoryManager(str(tmp_path))

    async def write(text: str) -> tuple[str, bool]:
        """Run the same sequence against both durable stores."""
        if kind == "ltm":
            return await memory.add_long_term_memory_dedup(text)
        return await memory.add_entity_fact("7", text)

    first = "Website https://example.invalid/a"
    cid, created = asyncio.run(write(first))
    assert created
    prefix = "entity:7\x00" if kind == "entity" else ""
    old = hashlib.sha256((prefix + "Website").encode()).hexdigest()
    memory._db.execute("UPDATE vectors SET content_hash=? WHERE id=?", (old, cid))
    ids = {cid}
    for topic in (
        "Website",
        "Website https://example.invalid/b",
        "Website <@123>",
        "Website <@321>",
        "Website 🌱",
    ):
        mid, created = asyncio.run(write(topic))
        assert created and mid not in ids
        ids.add(mid)
        assert asyncio.run(write(topic)) == (mid, False)
    assert asyncio.run(write(first)) == (cid, False)
    memory._db.close()


@pytest.mark.parametrize("admin", [True, False])
def test_profile_honours_the_same_saved_settings_as_shared_recall(
    tmp_path: Path, admin: bool
) -> None:
    """An old profile copy must respect the original note's visibility and expiry."""
    from test_prompt_tiers import _bot, _message

    memory = RAGMemoryManager(str(tmp_path))
    bot = _bot(memory, {"cross_context_enabled": False})
    bot._is_admin = lambda uid: admin
    for name, extra in (
        ("visible choice", {}),
        ("private choice", {"source_user_id": "11", "visibility": "private"}),
        ("admin choice", {"visibility": "admin_only"}),
        ("expired choice", {"expires_at": "2000-01-01T10:00:00Z"}),
    ):
        asyncio.run(
            memory.add_shared_context({"content": name, "scope": "user:456", **extra})
        )
    shared = asyncio.run(
        memory.get_relevant_shared_context(user_id="456", is_admin=admin)
    )
    _, profile = asyncio.run(
        DameCurieBot._entity_profile_for(bot, _message(), "", 1200)
    )
    expected = (
        {"visible choice", "private choice", "admin choice"}
        if admin
        else {"visible choice"}
    )
    assert (
        {row["content"] for row in shared}
        == {row["content"] for row in profile}
        == expected
    )
    memory._db.close()


@pytest.mark.parametrize("expires", [False, True])
def test_repeating_a_fact_preserves_tags_and_expiry(
    tmp_path: Path, expires: bool
) -> None:
    """A watcher default must not erase a saved expiry or make an expiring fact permanent in a profile."""
    memory = RAGMemoryManager(str(tmp_path))
    row = {"scope": "user:1", "source_user_id": "1", "content": "Uses a bike"}
    cid = asyncio.run(memory.add_shared_context(row))
    fields = {"tags": ["travel"], "expires_at": "2030-01-01"}
    assert asyncio.run(memory.update_shared_context(cid, fields))
    entry = {**row, "source_message_id": "23"}
    if expires:
        entry.update(tags=[], expires_at="")
    assert asyncio.run(memory.add_shared_context(entry)) == cid
    (saved,) = asyncio.run(memory.list_shared_context())
    assert fields.items() <= saved.items()
    assert saved["source_message_id"] == "23" and entry["expires_at"] == "2030-01-01"
    memory._db.close()


@pytest.mark.parametrize("command", ["private", "global"])
def test_context_edit_conflict_is_reported_without_losing_either_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """A conflicting visibility request gets a direct answer. Neither row changes."""
    memory = RAGMemoryManager(str(tmp_path))
    one = {
        "scope": "global",
        "source_user_id": "1",
        "content": "Uses a bike",
        "visibility": "shared",
    }
    shared = asyncio.run(memory.add_shared_context(one))
    private = asyncio.run(memory.add_shared_context({**one, "visibility": "private"}))
    before = asyncio.run(memory.list_shared_context())
    bot = SimpleNamespace(memory=memory, _is_admin=lambda _id: True)
    msg = SimpleNamespace(
        channel=SimpleNamespace(id=1),
        guild=SimpleNamespace(id=2),
        author=SimpleNamespace(id=1),
    )
    output = AsyncMock()
    monkeypatch.setattr("bot.send_harness", output)
    target = shared if command == "private" else private
    asyncio.run(DameCurieBot._handle_context_command(bot, msg, f"{command} {target}"))
    assert (
        "already exists" in output.await_args.args[2]
        and "unchanged" in output.await_args.args[2]
    )
    assert asyncio.run(memory.list_shared_context()) == before
    memory._db.close()


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("query", ["", "language"])
def test_profile_mirrors_follow_the_original_note(
    tmp_path: Path, watcher: DameCurieBot, legacy: bool, query: str
) -> None:
    """A semantic match and a high importance score cannot restore an obsolete copy."""
    memory = watcher.memory = RAGMemoryManager(str(tmp_path))
    text = "Prefers Python."
    if legacy:
        asyncio.run(memory.add_shared_context({
            "scope": "user:7", "content": text, "source_user_id": "7", "source_kind": "guild",
        }))
        asyncio.run(memory.add_entity_fact("7", text, source="extract", author="root"))
    else:
        message = _watcher_message()
        message.author.display_name = ""
        watcher.ai_provider.generate_response.return_value = json.dumps(
            {"should_store": True, "summary": text}
        )
        asyncio.run(watcher._extract_shared_context_fact(message))
    (note,) = asyncio.run(memory.list_shared_context())
    cid = note["id"]
    (mirror,) = asyncio.run(memory.get_entity_facts("7", include_shared_context=False))
    memory.rag_search = AsyncMock(return_value=[{**mirror, "similarity": 0.9}])
    profile = partial(memory.get_entity_facts, "7", query=query)
    for fields, admin_sees in (
        ({"visibility": "admin_only"}, True),
        ({"visibility": "private", "expires_at": "2000-01-01"}, False),
        ({"expires_at": "", "scope": "channel:8"}, False),
    ):
        assert asyncio.run(memory.update_shared_context(cid, fields))
        assert asyncio.run(profile()) == []
        assert asyncio.run(profile(include_shared_context=False)) == []
        assert bool(asyncio.run(profile(is_admin=True))) == admin_sees
    edit = {"scope": "user:7", "content": "Prefers Lua."}
    assert asyncio.run(memory.update_shared_context(cid, edit))
    (current,) = asyncio.run(profile())
    assert current["content"] == edit["content"]
    assert asyncio.run(memory.update_shared_context(cid, {"content": text}))
    assert asyncio.run(memory.remove_shared_context(cid))
    assert asyncio.run(profile()) == []
    assert memory.entity_stats()["facts"] == 1
    memory._db.close()


def test_profile_checks_mirrors_beyond_the_first_shared_page(tmp_path: Path) -> None:
    """Keep relevance from the matching embedding and read the save details from the visible original."""
    memory = RAGMemoryManager(str(tmp_path))
    note = {
        "scope": "dm:7", "content": "Builds boats.", "importance": 1,
        "source_timestamp": "2026-10-12T10:00:00Z", "source_message_id": "23",
    }
    asyncio.run(memory.add_shared_context(note))
    asyncio.run(memory.add_shared_context({
        **note, "visibility": "private", "source_user_id": "8", "importance": 10,
    }))
    for index in range(5):
        asyncio.run(memory.add_shared_context({"scope": "user:7", "content": f"Topic {index}"}))
    fid, _ = asyncio.run(memory.add_entity_fact("7", note["content"], author="root"))
    hit = {"id": fid, "content": note["content"], "similarity": 0.95}
    memory.rag_search = AsyncMock(return_value=[hit])
    (fact,) = asyncio.run(memory.get_entity_facts("7", query="boats", top_k=1))
    assert hit.items() <= fact.items()
    assert fact["importance"] == 1 and fact["source_timestamp"] == note["source_timestamp"]
    memory._db.close()


def test_profile_duplicate_leaves_the_shared_slot_for_a_correction(tmp_path: Path) -> None:
    """Show the source date once and distinguish the administrator's room note."""
    from test_prompt_tiers import _bot, _prompt

    memory = RAGMemoryManager(str(tmp_path))
    old = "The Cobalt sail is blue."
    current = "The sail is now green."
    asyncio.run(memory.add_shared_context({
        "scope": "user:456", "content": old, "importance": 9, "source_kind": "guild",
        "source_timestamp": "2026-10-12T10:00:00Z", "source_message_id": "23",
    }))
    asyncio.run(memory.add_entity_fact("456", old, source="extract", author="alice"))
    asyncio.run(memory.add_shared_context({
        "scope": "channel:123", "content": current, "source_kind": "admin",
    }))
    bot = _bot(memory, {"cross_context_enabled": True, "cross_context_max_items": 1})
    prompt = _prompt(bot, "What happened with Cobalt?")
    assert prompt.count(old) == 1 and prompt.count(current) == 1
    assert "[automatic summary] [post " in next(line for line in prompt.splitlines() if old in line)
    assert "[this channel] [admin note]" in next(line for line in prompt.splitlines() if current in line)
    assert "Prefer later corrections" in prompt
    memory._db.close()
