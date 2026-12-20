"""An assistant's own output must not become independent evidence on the next turn."""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import DameCurieBot
from memory_tools import SearchNotesTool
from rag_memory import RAGMemoryManager
from test_conversation_memory import NOTE, RESPONSE, populate
from test_prompt_tiers import _bot, _message


@pytest.fixture
def journal(tmp_path: Path) -> Iterator[RAGMemoryManager]:
    """Use a real SQLite archive and distinct accounts for two participating bots."""
    manager = RAGMemoryManager(str(tmp_path))
    manager._summary_self_id = "1"
    yield manager
    manager._db.close()


@pytest.mark.parametrize(
    ("lines", "question", "quote"),
    [
        ([2], "Can you read another channel?", "only reach this room"),
        ([1, 2], "Can you read another channel?", "only reach this room"),
        ([1, 2], "Can your search only reach this room?", "only reach this room"),
        ([1, 2], "Can you read another channel?", "read another channel"),
    ],
)
def test_previous_answer_is_held_even_if_the_question_is_cited(
    journal: RAGMemoryManager, lines: list[int], question: str, quote: str
) -> None:
    """One unsupported claim cannot block a verified fact or a temporary recap."""
    for mid, author, text in (
        ("101", "31", question),
        ("102", "1", "My search tools only reach this room."),
        ("103", "31", "I chose Oregano for my boat."),
        ("104", "7", "My teammates call me Caterpillar."),
    ):
        asyncio.run(
            journal.add_to_channel_memory(
                "10",
                {
                    "message_id": mid,
                    "author_id": author,
                    "content": text,
                    "guild_id": "20",
                    "author_is_bot": author != "31",
                    "reply_to_message_id": "101" if mid != "101" else "",
                },
            )
        )
    suspect = {
        "summary": "Search only reaches this room.",
        "sources": lines,
        "quote": quote,
    }
    recap = {**suspect, "summary": "Curie said her search only reaches this room."}
    other = {
        "summary": "Another bot calls herself Caterpillar.",
        "sources": [4],
        "quote": "call me Caterpillar",
    }
    journal._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps(
            {
                "facts": [suspect, {**NOTE, "sources": [3]}, other],
                "recap": [recap],
            }
        )
    )
    assert asyncio.run(journal.summarize_recent_to_ltm()) == 2
    assert journal.find_global_notes("Oregano") and journal.find_global_notes(
        "Caterpillar"
    )
    assert not journal.find_global_notes("Search")
    assert journal.get_channel_recap("20", "10")[0].text == recap["summary"]
    assert "own replies" in journal.compaction_status("20", "10")
    assert "receipts for 4" in journal.compaction_status("20", "10")
    assert "own replies" not in journal.compaction_status("20", "11")
    assert asyncio.run(journal.summarize_recent_to_ltm()) == 0
    journal._ltm_summarizer_fn.assert_awaited_once()


@pytest.mark.parametrize("action", ["replace", "retire"])
def test_a_pending_batch_cannot_restore_an_old_version(
    journal: RAGMemoryManager,
    action: str,
) -> None:
    """An earlier post arrives at the model before a manual change and commits afterwards."""
    asyncio.run(populate(journal))
    old = asyncio.run(journal.add_long_term_memory(NOTE["summary"]))

    async def summarize(transcript: str, max_facts: int) -> str:
        """Change the target while the summarizer runs."""
        journal.manage_global_note(
            action,
            note_id=old,
            content="Hazel owns Clover." if action == "replace" else "",
            actor="31",
            message_id="401",
        )
        return RESPONSE

    journal._ltm_summarizer_fn = summarize
    assert asyncio.run(journal.summarize_recent_to_ltm()) == 0
    assert not journal.find_global_notes("Oregano")
    assert bool(journal.find_global_notes("Clover")) == (action == "replace")
    assert "retired wording" in journal.compaction_status("20", "10")
    assert "receipts for 3" in journal.compaction_status("20", "10")
    assert asyncio.run(journal.summarize_recent_to_ltm()) == 0


def test_preexisting_self_claim_is_labelled_in_search_and_chat(
    journal: RAGMemoryManager,
) -> None:
    """Keep earlier claims available while distinguishing a claim from confirmation."""
    old = asyncio.run(journal.add_long_term_memory(NOTE["summary"]))
    journal._db.execute(
        "UPDATE vectors SET metadata=? WHERE id=?",
        (json.dumps({"source": "auto_summary", "source_author_ids": ["1", "1"]}), old),
    )
    bot = _bot(
        journal, {"long_term_memory_enabled": True, "short_turn_skip_enabled": False}
    )
    bot.config = SimpleNamespace(RAG_WEB_STORE_ENABLED=False)
    prompt = asyncio.run(
        DameCurieBot._build_messages(bot, _message(), "What was Hazel's boat called?")
    )
    text = " ".join(m["content"] for m in prompt)
    assert "your earlier reply only" in text and "Oregano" in text
    result = asyncio.run(SearchNotesTool(bot).execute(_message(), query="Oregano"))
    assert "your earlier reply only" in result and "Oregano" in result


def test_tool_history_labels_snapshots_without_editing_current_results() -> None:
    """A later correction can make a previous search result stale."""
    from context_budget import Transcript

    for tool in (
        "search_notes",
        "search_messages",
        "search_transcript",
        "manage_note",
        "save_lesson",
        "list_channels",
        "context_status",
    ):
        record = {"tool_name": tool, "tool_result": f"Tool {tool}: prior wording"}
        note = Transcript.tool_note(record, set())
        assert tool in note and "past" in note and "prior wording" not in note
        assert record["tool_result"] == f"Tool {tool}: prior wording"
        failure = {"tool_name": tool, "tool_result": f"Tool {tool}: Error: database locked"}
        assert "Error: database locked" in Transcript.tool_note(failure, set())
        legacy = {"tool_name": tool, "content": "prior wording"}
        assert "prior wording" not in Transcript.tool_note(legacy, set())


def test_a_later_unrelated_reply_cannot_revive_retired_evidence(
    journal: RAGMemoryManager,
) -> None:
    """Compare the retirement against the matching quote, not the newest cited chatter."""
    asyncio.run(populate(journal))
    old = asyncio.run(journal.add_long_term_memory(NOTE["summary"]))
    journal.manage_global_note(
        "retire", note_id=old, content="", actor="31", message_id="204"
    )
    asyncio.run(
        journal.add_to_channel_memory(
            "10",
            {
                "guild_id": "20",
                "message_id": "205",
                "author_id": "31",
                "content": "Another cup of tea?",
            },
        )
    )
    journal._ltm_summarizer_fn = AsyncMock(
        return_value=json.dumps(
            {
                "facts": [{**NOTE, "sources": [1, 4]}],
                "recap": [],
            }
        )
    )
    assert asyncio.run(journal.summarize_recent_to_ltm()) == 0
    assert not journal.find_global_notes("Oregano")
    assert "retired wording" in journal.compaction_status("20", "10")
    asyncio.run(populate(journal, start=310))
    journal._ltm_summarizer_fn = AsyncMock(return_value=RESPONSE)
    assert asyncio.run(journal.summarize_recent_to_ltm()) == 1
    assert journal.find_global_notes("Oregano")[0]["id"] != old


def test_summary_needs_the_bot_identity_before_generation() -> None:
    """An early request cannot omit the evidence rules for her own replies."""
    from conversation_memory import summary_prompt

    with pytest.raises(RuntimeError, match="Discord identity"):
        summary_prompt("speech", 1, "")
