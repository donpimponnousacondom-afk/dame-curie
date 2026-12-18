"""Verify transcript reuse against a channel that prunes one old row per append."""

import asyncio
from types import SimpleNamespace

import pytest

from bot import DameCurieBot
from context_budget import Transcript
from test_prompt_cache import FakeMemory, _bot, _message


@pytest.mark.parametrize("guild_id", [None, 42])
def test_rolling_transcript_prefix(guild_id: int | None) -> None:
    """Measure how often the next transcript begins with all previous chat rows."""
    memory = FakeMemory()
    bot = _bot(memory)
    bot._control["memory_history_messages"] = 40
    msg = _message()
    if guild_id:
        msg.guild = SimpleNamespace(id=guild_id)
    prefixes = []
    for turn in range(11):
        memory.messages = [
            {"message_id": str(i), "author": "sam", "content": f"post {i}"}
            for i in range(1 + turn, 51 + turn)
        ]
        result = asyncio.run(DameCurieBot._build_messages(bot, msg, "live"))
        history = next(
            m["content"] for m in result if isinstance(m["content"], Transcript)
        )
        lines = history.splitlines()[1:-1]
        assert 40 <= len(lines) <= 44
        assert lines == [
            f"sam: post {i}" for i in range(51 + turn - len(lines), 51 + turn)
        ]
        prefixes.append("\n".join(lines).encode())
    reused = sum(
        later.startswith(earlier) for earlier, later in zip(prefixes, prefixes[1:])
    )
    assert 100 * reused / (len(prefixes) - 1) == 80


def test_edits_and_replies_use_the_current_snapshot() -> None:
    """An edit changes the first row. A quoted parent moves to the live input."""
    memory = FakeMemory(
        [
            {"message_id": str(i), "author": "sam", "content": f"post {i}"}
            for i in range(1, 51)
        ]
    )
    bot = _bot(memory)
    bot._control["memory_history_messages"] = 40
    msg = _message()
    asyncio.run(DameCurieBot._build_messages(bot, msg, "first"))
    memory.messages[10]["content"] = "edited version"
    memory.messages.pop(0)
    memory.messages.append({"message_id": "51", "content": "newest"})
    edited = asyncio.run(DameCurieBot._build_messages(bot, msg, "next"))
    history = next(m["content"] for m in edited if isinstance(m["content"], Transcript))
    assert history.splitlines()[1] == "sam: edited version"
    assert "post 11" not in history

    parent = SimpleNamespace(id=11, author=SimpleNamespace(id=12, display_name="sam"))
    msg.reference = SimpleNamespace(message_id=11, resolved=parent)
    bot._render_reply_parent = lambda message, ref: "quoted version"
    memory.messages.append({"message_id": "789", "content": "duplicate input"})
    reply = asyncio.run(DameCurieBot._build_messages(bot, msg, "reply"))
    text = "\n".join(m["content"] for m in reply)
    assert "edited version" not in text and "duplicate input" not in text
    assert text.count("quoted version") == 1
    assert "quoted version" in reply[-1]["content"]
    assert "newest" in text


def test_window_uses_only_eligible_indices_and_current_limits() -> None:
    """Check deletion, missing IDs, changed limits and disabled history."""
    from context_budget import ChatWindow

    window = ChatWindow()
    rows = [{"message_id": str(i)} for i in range(61)]
    indices = list(range(0, 61, 2))
    assert window.select("dm", rows, indices, 24, 3) == indices[6:]
    indices.remove(12)
    assert window.select("dm", rows, indices, 24, 3) == indices[-24:]
    assert window.select("dm", rows, indices, 8, 1) == indices[-8:]
    assert window.select("dm", rows, indices, 0, 1) == []
    assert window.select("dm", rows, [], 24, 3) == []
    assert window.select("dm", rows, indices, 40, 5) == indices
    anonymous = [{} for _ in rows]
    assert window.select("room", anonymous, indices, 24, 3) == indices[6:]
    assert window.select("room", anonymous, indices[:-1], 24, 3) == indices[3:-1]


def test_channels_share_no_anchors_and_evict_the_oldest() -> None:
    """Keep the per-bot ID table bounded even after many channels."""
    from context_budget import ChatWindow

    window = ChatWindow()
    rows = [{"message_id": str(i), "content": "private text"} for i in range(50)]
    indices = list(range(50))
    for channel in range(window.MAX_CHANNELS):
        window.select(str(channel), rows, indices, 40, 5)
    rows.pop(0)
    rows.append({"message_id": "50"})
    assert window.select("0", rows, indices, 40, 5) == indices[9:]
    assert window.select("new", rows, indices, 40, 5) == indices[10:]
    assert len(window._anchors) == window.MAX_CHANNELS
    assert ("1", 40, 5) not in window._anchors
    assert set(window._anchors.values()) == {"10", "11"}
    assert ChatWindow().select("0", rows, indices, 40, 5) == indices[10:]


def test_short_and_normal_turns_reuse_their_own_prefixes() -> None:
    """Alternating short and long history limits must not reset either window."""
    from context_budget import ChatWindow

    window = ChatWindow()
    rows = [{"message_id": str(i)} for i in range(303)]
    indices = list(range(303))
    assert window.select("room", rows, indices[:300], 200, 16) == indices[96:300]
    assert window.select("room", rows, indices[:301], 40, 5) == indices[260:301]
    assert window.select("room", rows, indices[:302], 200, 16) == indices[96:302]
    assert window.select("room", rows, indices, 40, 5) == indices[260:]
