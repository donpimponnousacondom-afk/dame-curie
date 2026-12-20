"""The prompt's memory tiers: the entity block, and the per-tier budget.

Two things are pinned here. First, that what the bot knows about a person
reaches the prompt at all, phrased so the model treats it as background about
*them* rather than as something they just said. Second, that every lookup tier
is bounded in tokens - the reason for the budget is that the transcript is
assembled last, in the middle of the message list where the whole-prompt trim
cannot reach it, so an unbounded lookup tier is paid for by the running
conversation.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import DameCurieBot, ToolCircuitBreaker
from context_tokens import token_count
from error_reporting import FailureNotices


class PromptRows:
    """Expose the complete rows of an in-memory fixture through the prompt snapshot contract."""

    @asynccontextmanager
    async def prompt_snapshot(
        self, channel_id: str, gaps: list[str]
    ) -> AsyncIterator[tuple[list[dict], Callable[[list[dict]], None]]]:
        """Test rows arrive with all fields, so no additional read is necessary."""
        yield await self.get_channel_memory(channel_id), Mock()


class _Memory(PromptRows):
    embedding_backend = "synthetic"

    def __init__(self, entity=None, facts=(), ltm=()):
        self.entity = entity
        self.facts = list(facts)
        self.ltm = list(ltm)
        self.get_channel_recap = Mock(return_value=[])
        self.compaction_status = Mock(return_value="No compaction receipts here.")
        self.profile_calls = []

    async def get_channel_memory(self, channel_id):
        return []

    def get_server_prompt(self, server_id):
        return None

    def get_long_term_memory(self, *, limit: int) -> list[dict]:
        """Return the same recent slice as the database."""
        return self.ltm[-limit:] if limit else []

    async def get_user_profile(self, user_id, query="", top_k=8, budget=None, is_admin=False):
        self.profile_calls.append(
            {"user_id": user_id, "query": query, "top_k": top_k, "budget": budget}
        )
        facts = self.facts
        if budget is not None:
            kept, used = [], 0
            for fact in facts:
                cost = token_count(fact["content"])
                if kept and used + cost > budget:
                    break
                kept.append(fact)
                used += cost
            facts = kept
        out = dict(self.entity or {"user_id": user_id})
        out["facts"] = facts
        return out


def _bot(memory, control=None):
    base = {
        "base_personality": "test",
        "cross_context_enabled": False,
        "emoji_context_enabled": False,
        "long_term_memory_enabled": False,
        "entity_memory_enabled": True,
        "memory_context_tokens": 30000,
        "memory_history_messages": 20,
        "music_context_enabled": False,
        "tools_enabled": False,
    }
    base.update(control or {})
    bot = SimpleNamespace(
        _is_admin=lambda uid: False,
        _tool_breaker=ToolCircuitBreaker(failure_threshold=999, recovery_seconds=0),
        _failure_notices=FailureNotices(),
        _control=base,
        _drugged_until={},
        ai_provider=SimpleNamespace(model="synthetic-model"),
        _guild_emojis={},
        _recent_users={},
        _conversation_watch={},
        _deferred_context={},
        _tool_system_prompt=lambda *args, **kwargs: "",
        bot_name="Curie",
        memory=memory,
        user=SimpleNamespace(display_name="Curie", id=1),
    )
    for name in (
        "_reply_parent",
        "_replying_to_own_message",
        "_render_reply_parent",
        "_author_is_self",
        "_iter_resolved_reply_chain",
        "_reply_parent_context_lines",
        "_directly_addressed",
        "_conversation_watch_active",
        "_is_short_live_turn",
    ):
        setattr(bot, name, getattr(DameCurieBot, name).__get__(bot))
    return bot


def _message():
    return SimpleNamespace(
        author=SimpleNamespace(bot=False, display_name="alice", id=456),
        channel=SimpleNamespace(id=123),
        guild=None,
        id=789,
        mentions=[],
        reference=None,
    )


# With the short-turn gate on (short_turn_skip_enabled), a turn under
# short_turn_max_tokens that does not address the bot skips the lookup tiers.
# The tests below use a long turn, so they hold with the gate on or off.
LONG_TURN = (
    "hey curie, do you remember what we agreed about the deploy schedule "
    "for the staging cluster last week? I want to double-check before friday."
)


def _prompt(bot, text=LONG_TURN):
    messages = asyncio.run(DameCurieBot._build_messages(bot, _message(), text))
    return "\n".join(str(m.get("content") or "") for m in messages)


def test_what_the_bot_knows_about_a_person_reaches_the_prompt():
    memory = _Memory(
        entity={
            "user_id": "456",
            "display_names": ["alice", "BongoCat"],
            "guild_ids": ["g1", "g2"],
            "dm_seen": True,
        },
        facts=[{"content": "works night shifts", "importance": 8}],
    )
    prompt = _prompt(_bot(memory))

    assert "About this person" in prompt
    # Phrased as global on purpose: the model is told elsewhere that the
    # transcript is this-channel-only, and without this line it treats
    # everything outside the transcript the same way.
    assert "carries across servers and DMs" in prompt
    assert "works night shifts" in prompt
    # The name on the current message is noise; the *other* names are what
    # make someone recognisable across servers.
    assert "also seen as: BongoCat" in prompt
    assert "also seen as: alice" not in prompt
    assert "2 server(s) and DMs" in prompt


def test_recall_uses_one_snapshot_and_finds_the_older_reply() -> None:
    """Keep the live turn and recent window out of older evidence. Retain the parent attribution."""
    memory = _Memory(entity={"user_id": "456"})
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "first", "author": "alice", "author_id": "456", "content": "The two options are teak and pine."},
        {"message_id": "second", "author": "Curie", "author_id": "1", "content": "Both would work."},
        {"message_id": "789", "author": "alice", "author_id": "456", "content": "already stored live question"},
    ])
    old = {
        "id": "older", "kind": "message", "author": "bob", "author_id": "321",
        "channel_id": "123", "content": "The second one won.", "similarity": 0.94,
        "timestamp": "2026-11-01T10:00:00+00:00",
        "reply_to_author": "alice", "reply_to_author_id": "456",
        "reply_to_message_id": "first", "reply_to_content": "Obsolete: spruce or pine?",
    }
    memory.rag_search = AsyncMock(side_effect=[[], [old]])
    bot = _bot(memory, {"long_term_memory_enabled": True})
    bot.config = SimpleNamespace()
    prompt = _prompt(bot, "And the second one?")
    memory.get_channel_memory.assert_awaited_once_with("123")
    lookup = memory.rag_search.await_args_list[1]
    assert "And the second one?" in lookup.args[0] and "teak and pine" in lookup.args[0]
    assert "already stored live question" not in lookup.args[0]
    assert lookup.kwargs["exclude_ids"] == {"first", "second", "789"}
    assert "The second one won." in prompt and 'replying to="alice(456)"' in prompt
    assert "Obsolete" not in prompt
    assert "94% match" not in prompt


def test_recall_includes_a_correction_evicted_by_the_transcript_limit() -> None:
    """Only chat that survives the cap can count as evidence already in the prompt."""
    memory = _Memory()
    correction = {
        "message_id": "update", "author": "alice", "author_id": "456",
        "content": "The pickup moved to Friday.", "timestamp": "2026-11-01T10:00:00+00:00",
    }
    memory.get_channel_memory = AsyncMock(return_value=[
        correction, {"message_id": "last", "author": "bob", "author_id": "222", "content": "123" * 1400},
    ])

    async def lookup(
        query: str, *, kinds: list[str], exclude_ids: set[str] | None = None, **kwargs: object,
    ) -> list[dict]:
        """Return the matching correction only if this search permits it."""
        if "message" not in kinds or (exclude_ids and "update" in exclude_ids):
            return []
        return [{**correction, "id": "update", "similarity": 0.96}]

    memory.rag_search = AsyncMock(side_effect=lookup)
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_context_tokens": 1000})
    bot.config = SimpleNamespace()
    prompt = _prompt(bot, "What day is pickup?")
    assert memory.rag_search.await_args_list[-1].kwargs["exclude_ids"] == {"last", "789"}
    assert prompt.count("The pickup moved to Friday.") == 1
    assert "bob(222)" in prompt and "prompt budget trimmed" in prompt


def test_recall_excludes_only_the_visible_rows_in_a_small_prompt() -> None:
    """The entire prompt can fill up before the transcript reaches its own cap."""
    memory = _Memory()
    rows = [
        {"message_id": str(i), "author": "bob", "author_id": "222", "content": f"entry {i:02} " + "123" * 2300}
        for i in range(20)
    ]
    memory.get_channel_memory = AsyncMock(return_value=rows)
    memory.rag_search = AsyncMock(return_value=[])
    bot = _bot(memory, {
        "long_term_memory_enabled": True, "prompt_context_tokens": 8192, "memory_context_tokens": 96000,
    })
    bot.config = SimpleNamespace()
    prompt = _prompt(bot, "What happened?")
    visible = {str(i) for i in range(20) if f"entry {i:02} " in prompt}
    assert 0 < len(visible) < len(rows)
    assert memory.rag_search.await_args_list[-1].kwargs["exclude_ids"] == visible | {"789"}


def test_reply_in_chat_uses_the_current_parent_after_an_edit() -> None:
    """An old quote must not contradict a correction that we can see now."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "first", "author": "alice", "author_id": "456", "content": "Red."},
        {"message_id": "next", "author": "bob", "content": "Agreed.", "reply_to_author": "alice",
         "reply_to_message_id": "first", "reply_to_content": "Blue."},
    ])
    prompt = _prompt(_bot(memory), "Which colour?")
    assert 'replying to="alice"' in prompt and "Red." in prompt
    assert "Blue." not in prompt


def test_two_authors_with_the_same_name_use_the_mentioned_discord_id() -> None:
    """A recent post by the mentioned account can answer a follow-up without repeating the name."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "71", "author": "Hazel", "author_id": "321", "author_is_bot": True,
         "content": "I run the ferry quiz.", "timestamp": "2026-11-02T10:00:00+00:00"},
        {"message_id": "72", "author": "Hazel", "author_id": "322",
         "content": "I drive the tram.", "timestamp": "2026-11-02T10:01:00+00:00"},
        {"message_id": "73", "author": "bob", "author_id": "222", "content": "good morning"},
    ])
    memory.rag_search = AsyncMock(return_value=[])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1})
    bot.config = SimpleNamespace()
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    msg.mentions = [SimpleNamespace(id=321, bot=True, display_name="Hazel", name="hazel")]
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "You remember her?"))
    prompt = "\n".join(str(m["content"]) for m in result)
    assert "Hazel(321) [bot]" in prompt and "I run the ferry quiz." in prompt
    assert "I drive the tram" not in prompt
    assert {call["user_id"] for call in memory.profile_calls} == {"456"}

    bot._control["memory_history_messages"] = 20
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "You remember her?"))
    assert sum(str(m["content"]).count("I run the ferry quiz.") for m in result) == 1


@pytest.mark.parametrize("name", ["hazel", "HAZEL?", "1546111222333444555", "<@1546111222333444555>"])
def test_recall_restores_the_exchange_after_154_other_messages(name: str) -> None:
    """A stored author and the reply links identify a discussion even when no post contains the name."""
    subject = "1546111222333444555"
    authors = {"456": "alice", "1": "Curie", subject: "Hazel"}
    discussion = [
        ("456", "Who had the brass key?"),
        ("1", "I thought it was the owl."),
        (subject, "I gave it to the fox."),
        ("1", "Was that the one for the shed?"),
        (subject, "No, the boat house."),
    ]
    rows = []
    for i, (uid, text) in enumerate(discussion):
        row = {"message_id": str(100 + i), "author_id": uid, "author": authors[uid],
               "author_is_bot": uid != "456", "content": text}
        if i:
            row.update(reply_to_message_id=str(99 + i), reply_to_author_id=discussion[i-1][0],
                       reply_to_content="obsolete quotation")
        rows.append(row)
    rows.extend({"message_id": str(105+i), "author_id": "567", "author": "sam",
                 "content": f"other discussion {i}"} for i in range(154))
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=rows)
    memory.rag_search = AsyncMock(return_value=[])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 40})
    bot.config = SimpleNamespace()
    msg = _message()
    msg.guild = SimpleNamespace(id=22)
    msg.mentions = [bot.user]
    if name.startswith("<"):
        msg.mentions.append(SimpleNamespace(id=int(subject), display_name="Hazel"))
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, f"What did {name} say half an hour ago?"))
    prompt = "\n".join(str(m["content"]) for m in result)
    assert all(prompt.count(text) == 1 for _, text in discussion)
    assert prompt.index("Who had the brass key?") < prompt.index("No, the boat house.")
    assert "obsolete quotation" not in prompt
    assert prompt.count("other discussion ") in range(40, 45)
    assert f"Hazel({subject}) [bot]" in prompt
    assert {call["user_id"] for call in memory.profile_calls} == {"456"}


def test_two_mentioned_accounts_keep_their_own_parents_despite_repeated_semantic_hits() -> None:
    """The exchange bridges the transcript boundary without replaying visible text or stale quotes."""
    rows = [
        {"message_id": "85", "author_id": "456", "content": "Which cake?"},
        {"message_id": "86", "author_id": "456", "content": "What time?"},
        {"message_id": "87", "author_id": "321", "author": "Hazel", "content": "Blueberry!",
         "reply_to_message_id": "85", "reply_to_author_id": "456"},
        {"message_id": "88", "author_id": "323", "author": "Basil", "content": "At six.",
         "reply_to_message_id": "86", "reply_to_author_id": "456"},
    ]
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=rows)
    memory.rag_search = AsyncMock(side_effect=[[], [{**row, "id": row["message_id"], "similarity": 0.9}
                                                    for row in rows[:2]]])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1})
    bot.config = SimpleNamespace()
    msg = _message()
    msg.mentions = [SimpleNamespace(id=321, display_name="Hazel"), SimpleNamespace(id=323, display_name="Basil")]
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "What were we discussing?"))
    prompt = "\n".join(str(m["content"]) for m in result)
    assert all(prompt.count(row["content"]) == 1 for row in rows)
    assert prompt.index("Which cake?") < prompt.index("Blueberry!")


def test_typed_names_use_full_names_and_discard_ambiguous_matches() -> None:
    """Names contribute retrieval evidence. A substring or an ambiguous nickname does not identify a speaker."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "51", "author": "Ash", "author_id": "201", "content": "the blue badge"},
        {"message_id": "52", "author": "ASH", "author_id": "202", "content": "the green badge"},
        {"message_id": "53", "author": "Luna", "author_id": "203", "content": "the orange badge"},
        {"message_id": "54", "author": "Møøn Fox", "author_id": "204", "content": "the white badge"},
        {"message_id": "55", "author": "sam", "author_id": "205", "content": "chat in progress"},
    ])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1})
    prompt = _prompt(bot, "Did Ash say anything about the lunar eclipse or MØØN Fox?")
    assert "the white badge" in prompt
    assert "the blue badge" not in prompt and "the green badge" not in prompt
    assert "the orange badge" not in prompt


def test_reply_links_never_follow_tool_records_or_the_wrong_author() -> None:
    """Use only the original chat rows by ID. Tool results and stale embedded quotes are unreliable evidence."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "61", "is_tool": True, "content": "long shell output"},
        {"message_id": "62", "author": "sam", "author_id": "123", "content": "unrelated text"},
        {"message_id": "63", "author": "Hazel", "author_id": "321", "content": "the brass key",
         "reply_to_message_id": "61", "reply_to_content": "stale quote"},
        {"message_id": "64", "author": "Basil", "author_id": "322", "content": "the blue key",
         "reply_to_message_id": "62", "reply_to_author_id": "777", "reply_to_author": "Eve"},
        {"message_id": "65", "author": "alice", "author_id": "456", "content": "recent line"},
    ])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1, "tool_history_messages": 0})
    prompt = _prompt(bot, "What did Hazel and Basil say?")
    assert "the brass key" in prompt and "the blue key" in prompt
    assert "long shell output" not in prompt and "unrelated text" not in prompt and "stale quote" not in prompt
    assert "Eve(777)" not in prompt


@pytest.mark.parametrize("target,first,second", [
    ("1546111222333444555", "May", "June"),
    ("Red Fox", "Red", "Fox"),
])
def test_an_exact_reference_beats_newer_partial_matches(target: str, first: str, second: str) -> None:
    """Prefer a typed ID and recognize an entire display name before any of its parts."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "51", "author": "Red Fox", "author_id": "1546111222333444555", "content": "first post"},
        {"message_id": "52", "author": first, "author_id": "202", "content": "other post"},
        {"message_id": "53", "author": second, "author_id": "203", "content": "third post"},
        {"message_id": "54", "author": "sam", "author_id": "205", "content": "chat in progress"},
    ])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1})
    prompt = _prompt(bot, f"Did {target} speak in May or June?")
    assert "first post" in prompt
    assert "other post" not in prompt and "third post" not in prompt


@pytest.mark.parametrize("history", [1, 2])
def test_live_reply_excludes_older_copies_but_retains_the_original_question(history: int) -> None:
    """A resolved reply can link to an earlier post absent from Discord's live reference."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "71", "author_id": "456", "author": "alice", "content": "What colour?"},
        {"message_id": "72", "author_id": "321", "author": "Hazel", "content": "Original orange",
         "reply_to_message_id": "71", "reply_to_author_id": "456"},
        {"message_id": "73", "author_id": "222", "author": "sam", "content": "A later topic"},
    ])
    memory.rag_search = AsyncMock(return_value=[])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": history})
    bot.config = SimpleNamespace()
    msg = _message()
    parent = SimpleNamespace(id=72, author=SimpleNamespace(id=321, display_name="Hazel"), content="Corrected green")
    msg.reference = SimpleNamespace(message_id=72, resolved=parent)
    bot._render_reply_parent = lambda message, ref: ref.content
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "What did Hazel say?"))
    prompt = "\n".join(str(m["content"]) for m in result)
    assert prompt.count("Corrected green") == 1 and "Original orange" not in prompt
    assert prompt.count("What colour?") == 1
    assert "72" in memory.rag_search.await_args_list[-1].kwargs["exclude_ids"]


def test_reply_labels_use_the_actual_parent_link_for_each_exchange() -> None:
    """Two questions by one person must still have distinct answer links."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "91", "author": "Sam", "author_id": "123", "content": "What time?"},
        {"message_id": "92", "author": "Sam", "author_id": "123", "content": "Where?"},
        {"message_id": "93", "author": "Hazel", "author_id": "321", "content": "Noon.",
         "reply_to_message_id": "91", "reply_to_author_id": "123", "reply_to_author": "Sam"},
        {"message_id": "94", "author": "Basil", "author_id": "322", "content": "The lake.",
         "reply_to_message_id": "92", "reply_to_author_id": "123", "reply_to_author": "Sam"},
        {"message_id": "95", "author": "Jo", "author_id": "203", "content": "A different topic"},
    ])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1})
    prompt = _prompt(bot, "What did Hazel and Basil say?")
    assert "post 93, reply to 91" in prompt and "post 94, reply to 92" in prompt


def test_tight_exchange_budget_keeps_the_requested_speaker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the beginning of the reply ahead of a short parent with a small lookup budget."""
    from context_budget import allocate

    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "71", "author_id": "456", "content": "Old question"},
        {"message_id": "72", "author_id": "321", "author": "Hazel", "content": "The answer is green. " + "123" * 200,
         "reply_to_message_id": "71", "timestamp": "2026-10-12T09:30:00+00:00"},
        {"message_id": "73", "author_id": "222", "content": "new topic"},
    ])
    plan = allocate(3000, disabled={"web", "entity", "facts"}, caps={"ltm": 96})
    monkeypatch.setattr(DameCurieBot, "_context_budget_plan", lambda *args: plan)
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1, "entity_memory_enabled": False})
    prompt = _prompt(bot, "What did Hazel say?")
    assert "Hazel(321)" in prompt and "The answer is green." in prompt and " local" in prompt
    assert "Old question" not in prompt and plan.tiers["ltm"].used <= 96


@pytest.mark.parametrize("mention", [False, True])
def test_a_matching_name_leaves_space_for_the_actual_topic(mention: bool) -> None:
    """A name that is also a common word must not occupy the whole recall budget."""
    memory = _Memory()
    rows = [
        {"message_id": str(i), "author_id": "321", "author": "Sky", "content": f"old post {i} " + "123" * 210,
         "reply_to_message_id": str(i - 1)} for i in range(50, 55)
    ]
    memory.get_channel_memory = AsyncMock(return_value=[
        *rows, {"message_id": "60", "author_id": "456", "content": "unrelated chat"},
    ])
    memory.rag_search = AsyncMock(side_effect=[[], [
        {"id": str(i), "author_id": "277", "author": "Lee", "content": f"our telescope plans {i}", "similarity": 0.9}
        for i in range(11, 14)
    ]])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1})
    bot.config = SimpleNamespace()
    msg = _message()
    if mention:
        msg.mentions = [SimpleNamespace(id=321, display_name="Sky")]
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "The sky is clear tonight, any plans?"))
    prompt = "\n".join(str(m["content"]) for m in result)
    assert prompt.count("our telescope plans") == 3
    assert "old post 54" in prompt and prompt.count("old post ") <= 2


@pytest.mark.parametrize("topics", [0, 3, 10])
def test_short_linked_posts_share_the_ten_post_limit(topics: int) -> None:
    """Keep the freshest connected replies and leave room for independent matches."""
    memory = _Memory()
    rows = [
        {"message_id": str(i), "author_id": "321", "author": "Fern", "content": f"linked line {i}",
         "reply_to_message_id": str(i - 1)} for i in range(50, 62)
    ]
    memory.get_channel_memory = AsyncMock(return_value=[
        *rows, {"message_id": "62", "author_id": "456", "content": "next conversation"},
    ])
    memory.rag_search = AsyncMock(side_effect=[[], [
        {"id": str(i), "author_id": "222", "content": f"earlier subject {i}", "similarity": 0.9}
        for i in range(topics)
    ]])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1})
    bot.config = SimpleNamespace()
    prompt = _prompt(bot, "What did Fern say?")
    assert prompt.count("earlier subject ") == min(8, topics)
    assert prompt.count("linked line ") == 10 - min(8, topics)
    assert "linked line 61" in prompt and "linked line 51" not in prompt


def test_an_exchange_with_both_speakers_keeps_all_five_realistic_lengths() -> None:
    """Keep the original question even when an unrelated earlier vector returns several topic matches."""
    lens = (114, 553, 156, 281, 165)
    speakers = ("456", "1", "321", "1", "321")
    rows = [
        {"message_id": str(1555000000000000000 + i), "author_id": uid,
         "author": {"456": "alice", "321": "Moss Lantern", "1": "Curie"}[uid],
         "content": f"discussion {i} " + "x" * (lens[i] - 13), "timestamp": "2026-10-12T09:30:00+00:00",
         "reply_to_message_id": str(1555000000000000000 + i - 1)}
        for i, uid in enumerate(speakers)
    ]
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        *rows, {"message_id": "1556000000000000000", "author_id": "222", "content": "recent chat"},
    ])
    memory.rag_search = AsyncMock(side_effect=[[], [
        {"id": str(i), "author_id": "277", "author": "Lee", "content": f"other topic {i}", "similarity": 0.9}
        for i in range(11, 14)
    ]])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1})
    bot.config = SimpleNamespace()
    prompt = _prompt(bot, "Did you forget Moss Lantern? We talked half an hour ago.")
    assert all(prompt.count(f"discussion {i} ") == 1 for i in range(5))
    assert "other topic 11" in prompt


def test_an_author_name_can_have_decorative_symbols() -> None:
    """Match the words of a name even if a member decorates the name with emoji."""
    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "71", "author": "✨Hazel✨", "author_id": "321", "content": "the lapis badge"},
        {"message_id": "72", "author": "sam", "author_id": "222", "content": "good morning"},
    ])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1})
    assert "the lapis badge" in _prompt(bot, "What did Hazel say?")


def test_no_gap_inside_a_shortened_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    """An old short line must not replace the longer correction between it and the latest post."""
    from context_budget import allocate

    memory = _Memory()
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "71", "author_id": "456", "content": "Old question"},
        {"message_id": "72", "author_id": "222", "content": "Correction " + "123" * 200, "reply_to_message_id": "71"},
        {"message_id": "73", "author_id": "321", "author": "Hazel", "content": "I agree.", "reply_to_message_id": "72"},
        {"message_id": "74", "author_id": "222", "content": "a new topic"},
    ])
    plan = allocate(3000, disabled={"web", "entity", "facts"}, caps={"ltm": 96})
    monkeypatch.setattr(DameCurieBot, "_context_budget_plan", lambda *args: plan)
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1, "entity_memory_enabled": False})
    prompt = _prompt(bot, "What did Hazel say?")
    assert "I agree." in prompt and "Old question" not in prompt
    assert plan.tiers["ltm"].used <= 96


def test_mention_recall_preserves_recent_facts_with_embeddings_off() -> None:
    """A Discord ID does not need a vector. It shares the existing lookup budget."""
    memory = _Memory(ltm=[{"content": "The last ferry leaves at six."}])
    memory.get_channel_memory = AsyncMock(return_value=[
        {"message_id": "71", "author": "Hazel", "author_id": "321", "content": "I run the ferry quiz."},
        {"message_id": "72", "author": "bob", "author_id": "222", "content": "good morning"},
    ])
    bot = _bot(memory, {"long_term_memory_enabled": True, "memory_history_messages": 1})
    msg = _message()
    msg.mentions = [SimpleNamespace(id=321, bot=True, display_name="Hazel")]
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "You remember her?"))
    prompt = "\n".join(str(m["content"]) for m in result)
    assert prompt.count("I run the ferry quiz.") == 1
    assert prompt.count("The last ferry leaves at six.") == 1
    bot._control["long_term_memory_enabled"] = False
    result = asyncio.run(DameCurieBot._build_messages(bot, msg, "You remember her?"))
    assert "I run the ferry quiz." not in str(result)


def test_shared_recall_includes_the_mentioned_accounts_other_names() -> None:
    """The name in an old note can differ from the current server nickname."""
    memory = _Memory()
    memory.get_relevant_shared_context = AsyncMock(return_value=[])
    bot = _bot(memory, {"cross_context_enabled": True})
    bot._is_admin = lambda uid: False
    msg = _message()
    msg.mentions = [SimpleNamespace(id=321, display_name="Haze", name="hazel77", global_name="Hazel Lake")]
    asyncio.run(DameCurieBot._build_messages(bot, msg, "Recognise her?"))
    assert memory.get_relevant_shared_context.await_args.kwargs["references"] == {
        "321", "haze", "hazel77", "hazel lake",
    }


def test_a_successful_empty_search_never_injects_unrelated_facts() -> None:
    """A topic with no matches should not cause a full read of long-term memory."""
    memory = _Memory(ltm=[{"content": "unrelated workshop schedule"}])
    memory.rag_search = AsyncMock(return_value=[])
    memory.get_long_term_memory = Mock(wraps=memory.get_long_term_memory)
    bot = _bot(memory, {"long_term_memory_enabled": True})
    bot.config = SimpleNamespace()
    prompt = _prompt(bot, "What's your favourite colour?")
    assert "unrelated workshop schedule" not in prompt
    memory.get_long_term_memory.assert_not_called()


def test_recall_prefers_a_direct_reply_and_avoids_another_speakers_topic() -> None:
    """Keep the live query independent of intervening speakers and tool records."""
    memory = _Memory(entity={"user_id": "456"})
    memory.get_channel_memory = AsyncMock(return_value=[
        {"author_id": "456", "content": "forgotten topic"},
        {"author_id": "222", "content": "foreign topic"},
        {"is_tool": True, "content": "raw command"},
    ])
    bot = _bot(memory)
    _prompt(bot, "What about that?")
    assert memory.profile_calls[-1]["query"] == "What about that?"
    bot._reply_parent = lambda message: SimpleNamespace(content="the cherry desk")
    _prompt(bot, "What about that?")
    assert memory.profile_calls[-1]["query"] == "What about that?\nthe cherry desk"


def test_passive_facts_are_short_unique_and_leave_space_for_older_chat() -> None:
    """Reserve room for a recent correction and avoid repeating profile facts."""
    fact = "keeps a blue notebook"
    memory = _Memory(entity={"user_id": "456"}, facts=[{"content": fact}])
    facts = [
        {"kind": "ltm", "content": body, "similarity": 0.9}
        for body in [fact] + [f"project {i} " + "x" * 800 for i in range(20)]
    ]
    reply = {"kind": "message", "author": "sam", "content": "The notebook is now red.",
             "timestamp": "2026-11-01T10:00:00+00:00", "similarity": 0.8}
    memory.rag_search = AsyncMock(side_effect=[facts, [reply], facts, [reply]])
    bot = _bot(memory, {"long_term_memory_enabled": True})
    bot.config = SimpleNamespace()
    prompt = _prompt(bot)
    assert prompt.count(fact) == 1
    assert 1 <= prompt.count("project ") <= 5
    assert "The notebook is now red." in prompt and "90% match" not in prompt
    bot._control["long_term_memory_max_items"] = 2
    assert _prompt(bot).count("project ") == 2


def test_current_tools_do_not_reserve_their_budget_twice() -> None:
    """Keep enough room for the speaker's profile before the first tool call."""
    memory = _Memory(entity={"user_id": "456"}, facts=[{"content": "prefers Ada"}])
    bot = _bot(memory, {"tools_enabled": True, "native_tool_calls": True, "prompt_context_tokens": 48000})
    bot.tools = {"send_message": SimpleNamespace(get_description=str)}
    bot._compatible_tool_names = DameCurieBot._compatible_tool_names.__get__(bot)
    bot._native_tools_enabled = DameCurieBot._native_tools_enabled.__get__(bot)
    prompt = _prompt(bot)
    assert "## Tool contract" in prompt
    assert "prefers Ada" in prompt and token_count(prompt) <= 48000


def test_warm_recall_ranks_the_live_topic_ahead_of_the_previous_one() -> None:
    """The warm vector still supplies candidates. The current text helps order them."""
    import time
    from collections import OrderedDict

    memory = _Memory()
    memory.cached_embedding = Mock(return_value=None)
    memory.embeddings_enabled = Mock(return_value=True)
    memory._embed_for_query = AsyncMock(return_value=object())
    old = [
        {"kind": "message", "content": f"previous conversation about sailboats {index}",
         "author": "bob", "timestamp": "2026-11-01T10:00:00+00:00", "score": 0.83, "similarity": 0.85}
        for index in range(8)
    ]
    new = {**old[0], "content": "Our ticket for Cobalt Quay.", "score": 0.72, "similarity": 0.76}
    memory.rag_search = AsyncMock(side_effect=[[], old + [new]])
    bot = _bot(memory, {"long_term_memory_enabled": True})
    bot.config = SimpleNamespace()
    bot._warm_query_vectors = OrderedDict({("123", "456"): (object(), time.monotonic())})
    prompt = _prompt(bot, "Cobalt Quay ticket?")
    assert prompt.index(new["content"]) < prompt.index(old[0]["content"])
    assert memory.rag_search.await_args_list[-1].kwargs["top_k"] >= 9


def test_the_tier_is_asked_about_the_current_message():
    memory = _Memory(entity={"user_id": "456"}, facts=[{"content": "a fact"}])
    _prompt(_bot(memory), "do I still have that deploy tomorrow")

    call = memory.profile_calls[0]
    assert call["user_id"] == "456"
    assert call["query"] == "do I still have that deploy tomorrow"
    # A character budget, not just an item count - that is the whole point.
    assert call["budget"] > 0


def test_nothing_known_renders_nothing():
    # An empty "About this person:" header invites the model to invent one.
    memory = _Memory(entity={"user_id": "456", "display_names": ["alice"]}, facts=[])
    assert "About this person" not in _prompt(_bot(memory))


# ─── the budget plan itself ──────────────────────────────────────────────


@pytest.mark.parametrize("in_server", [True, False])
def test_message_recall_spans_the_server_and_names_the_other_channel(in_server):
    """Root, 2 November 2026: recall searches every channel of the server; a DM stays alone."""

    class _RecallMemory(_Memory):
        def __init__(self):
            super().__init__(entity={"user_id": "456"})
            self.message_search = None

        async def rag_search(self, query, **kwargs):
            if "message" in (kwargs.get("kinds") or []):
                self.message_search = kwargs
                return [{
                    "author": "bob", "channel_id": "555", "content": "staging deploys on friday",
                    "timestamp": "2026-11-01T10:00:00+00:00", "similarity": 0.9,
                }]
            return []

        async def recall_web_results(self, query, **kwargs):
            return []

    memory = _RecallMemory()
    bot = _bot(memory, {"long_term_memory_enabled": True})
    bot.config = SimpleNamespace()
    message = _message()
    if in_server:
        message.guild = SimpleNamespace(id=9, emojis=[])
    prompt = "\n".join(
        str(m.get("content") or "")
        for m in asyncio.run(DameCurieBot._build_messages(bot, message, LONG_TURN))
    )

    search = memory.message_search
    # Root, 2 November 2026: recall reads bot messages (hers and other bots') again.
    assert search["kinds"] == ["message", "bot_output"]
    assert "source" not in search
    if in_server:
        assert (search["guild_id"], search["channel_id"], search["exact_guild"]) == ("9", "123", True)
    else:
        assert (search["guild_id"], search["channel_id"], search["exact_guild"]) == ("", "123", False)
    assert "- [bob in <#555>" in prompt


def test_a_warm_turn_builds_its_prompt_without_waiting_for_the_embedder():
    # Root, 1 November 2026: follow-up messages must not wait for the
    # embedder. The fake embedder never answers; a warm build still ends.
    import time
    from collections import OrderedDict

    import numpy as np

    import rag_memory

    warm_vector = np.ones(8, dtype=np.float32)

    class _SearchMemory(_Memory):
        def __init__(self):
            super().__init__(entity={"user_id": "456"})
            self.searches = []
            self.embedder_calls = 0

        def cached_embedding(self, text):
            return None

        def embeddings_enabled(self):
            return True

        def query_embedding_gap(self):
            return "test embedder never answers"

        async def _embed_for_query(self, text):
            override = rag_memory.QUERY_VECTOR_OVERRIDE.get()
            if override is not None and override[0] == text:
                return override[1]
            self.embedder_calls += 1
            await asyncio.Event().wait()

        async def get_user_profile(self, user_id, query="", top_k=8, budget=None, is_admin=False):
            self.searches.append(("entity", await self._embed_for_query(query)))
            return {"user_id": user_id, "facts": []}

        async def rag_search(self, query, **kwargs):
            self.searches.append((tuple(kwargs.get("kinds") or ()), await self._embed_for_query(query)))
            return []

        async def recall_web_results(self, query, **kwargs):
            self.searches.append(("web", await self._embed_for_query(query)))
            return []

    memory = _SearchMemory()
    bot = _bot(memory, {"long_term_memory_enabled": True})
    bot.config = SimpleNamespace()
    bot._warm_query_vectors = OrderedDict({("123", "456"): (warm_vector, time.monotonic())})

    async def run():
        messages = await asyncio.wait_for(
            DameCurieBot._build_messages(bot, _message(), LONG_TURN), timeout=5
        )
        # The reset ran in this task: the override is gone after the build.
        assert rag_memory.QUERY_VECTOR_OVERRIDE.get() is None
        # Let the background refresh start.
        await asyncio.sleep(0)
        return "\n".join(str(m.get("content") or "") for m in messages)

    prompt = asyncio.run(run())
    assert [name for name, _ in memory.searches] == ["entity", ("ltm",), ("message", "bot_output"), "web"]
    assert all(vector is warm_vector for _, vector in memory.searches)
    # Only the background refresh asked the embedder.
    assert memory.embedder_calls == 1
    assert "Memory recall in this prompt is ranked for an earlier message of this person" in prompt
    assert "Harness failures" not in prompt


class _FailingMemory(_Memory):
    """A memory store whose lookups fail in chosen places."""

    def __init__(self, fail):
        super().__init__(entity={"user_id": "456"})
        self.fail = set(fail)

    async def get_user_profile(self, user_id, query="", top_k=8, budget=None, is_admin=False):
        if "entity" in self.fail:
            raise RuntimeError("entity store locked")
        out = {"user_id": user_id, "facts": []}
        if "entity_recall" in self.fail:
            out["recall_errors"] = ["the relevance search for this person's facts failed (OSError: disk)"]
        return out

    async def rag_search(self, query, **kwargs):
        if "ltm" in self.fail:
            raise RuntimeError("vector table missing")
        return []

    async def recall_web_results(self, query, **kwargs):
        if "web" in self.fail:
            raise ValueError("bad web row")
        return []

    async def get_relevant_shared_context(self, **kwargs):
        if "shared" in self.fail:
            raise RuntimeError("shared store locked")
        return []

    @property
    def graph(self):
        if "graph" not in self.fail:
            return None

        class _Graph:
            def prompt_block(self, **kwargs):
                raise KeyError("node")

        return _Graph()


@pytest.mark.parametrize(
    ("fail", "line"),
    [
        ({"entity"}, "- the facts about this person could not be loaded (RuntimeError: entity store locked)"),
        ({"entity_recall"}, "- the relevance search for this person's facts failed (OSError: disk)"),
        ({"ltm"}, "- the long-term memory and older-message sections could not be built (RuntimeError: vector table missing)"),
        ({"shared"}, "- cross-context facts could not be loaded (RuntimeError: shared store locked)"),
        ({"graph"}, "- the knowledge graph block could not be built (KeyError: 'node')"),
        ({"inbox"}, "- the inbox notices could not be loaded (OSError: inbox file unreadable)"),
        ({"web"}, "- cached web results could not be loaded (ValueError: bad web row)"),
    ],
)
def test_prompt_build_failures_reach_the_model_with_their_cause(fail, line):
    # Root, 1 November 2026: the model sees harness failures, so it does
    # not guess why memory is missing and can tell root.
    bot = _bot(
        _FailingMemory(fail),
        {"long_term_memory_enabled": True, "cross_context_enabled": "shared" in fail},
    )
    bot.config = SimpleNamespace()
    bot._is_admin = lambda user_id: False
    if "inbox" in fail:

        class _Inbox:
            async def load_items(self):
                raise OSError("inbox file unreadable")

        bot.inbox = _Inbox()
        bot._append_inbox_dynamic = DameCurieBot._append_inbox_dynamic.__get__(bot)
    prompt = _prompt(bot)
    assert "Harness failures while this prompt was built" in prompt
    assert line in prompt


@pytest.mark.parametrize(
    ("when", "label", "gap"),
    [
        ("", "", None),
        ("2020-01-01T00:00:00+00:00", "d ago]", None),
        (
            "yesterday-ish",
            "",
            "a cached web result has an unreadable timestamp ('yesterday-ish', "
            "ValueError: not an ISO timestamp); its age label is missing",
        ),
    ],
)
def test_recall_age_label_reports_an_unreadable_timestamp(when, label, gap):
    from bot import _recall_age_label

    gaps = []
    result = _recall_age_label(when, "a cached web result", gaps)
    assert result.endswith(label)
    assert gaps == ([gap] if gap else [])


@pytest.mark.parametrize(
    ("control", "cause"),
    [
        ({"short_turn_max_tokens": "eighty"},
         "short_turn_max_tokens must be a positive integer; it is 'eighty'"),
        ({"short_turn_skip_enabled": "tru"},
         "short_turn_skip_enabled must be true or false; it is 'tru'"),
        ({"short_turn_skip_enabled": "x" * 500},
         "short_turn_skip_enabled must be true or false; it is '" + "x" * 39),
    ],
)
def test_a_bad_short_turn_setting_reaches_the_model_with_its_cause(control, cause):
    bot = _bot(_Memory(entity={"user_id": "456"}), control)
    prompt = _prompt(bot)
    assert f"- the short-turn gate is off for this turn (bot_control {cause})" in prompt
    assert "x" * 41 not in prompt


@pytest.mark.parametrize("cut_off", [None, 0.25])
def test_recall_cut_offs_come_from_configuration(monkeypatch, cut_off):
    """Each embedding model has its own score range, so bot.env sets the cut-offs."""
    from config import Config

    if cut_off is not None:
        for name in ("RAG_FACT_MIN_SIMILARITY", "RAG_MESSAGE_MIN_SIMILARITY", "RAG_WEB_MIN_SIMILARITY"):
            monkeypatch.setattr(Config, name, cut_off)

    class _ScoredMemory(_Memory):
        def __init__(self):
            super().__init__(entity={"user_id": "456"})
            self.web_kwargs = None

        async def rag_search(self, query, **kwargs):
            # Like RAGMemoryManager.rag_search: the default cut-off is the
            # fact cut-off that the module read at import (0.35).
            kind = (kwargs.get("kinds") or [""])[0]
            return [
                {
                    "kind": kind, "author": "bob", "channel_id": "123",
                    "content": f"{kind} row at {similarity}", "similarity": similarity,
                    "timestamp": "2026-11-01T10:00:00+00:00",
                }
                for similarity in (0.30, 0.50)
                if similarity >= kwargs.get("min_similarity", 0.35)
            ]

        async def recall_web_results(self, query, **kwargs):
            self.web_kwargs = kwargs
            return [
                {"content": f"web row at {similarity}", "similarity": similarity,
                 "query": "q", "url": "https://example.invalid", "title": "t"}
                for similarity in (0.30, 0.50)
            ]

    memory = _ScoredMemory()
    bot = _bot(memory, {"long_term_memory_enabled": True})
    bot.config = SimpleNamespace()
    prompt = "\n".join(
        str(m.get("content") or "")
        for m in asyncio.run(DameCurieBot._build_messages(bot, _message(), LONG_TURN))
    )
    low_rows_kept = cut_off is not None
    assert memory.web_kwargs["min_similarity"] == (0.25 if low_rows_kept else 0.40)
    for kind in ("ltm row", "message row", "web row"):
        assert f"{kind} at 0.5" in prompt
        assert (f"{kind} at 0.3" in prompt) is low_rows_kept


@pytest.mark.parametrize(
    ("row", "label"),
    [
        ({"author": "Red Queen", "author_id": "1545541390392369165", "author_is_bot": True},
         "you/Dame Curie(1545541390392369165)"),
        ({"author": "curie", "author_id": "1546469985340231800", "author_is_bot": True},
         "curie(1546469985340231800) [bot]"),
        ({"author": "SirRooT", "author_id": "1482143139828596916"}, "SirRooT(1482143139828596916)"),
        ({"author": "bob"}, "bob"),
    ],
)
def test_recalled_lines_name_their_author_by_id(row, label):
    """Root, 2 November 2026: a bot named "curie" was taken for her in recalled lines."""
    from bot import _recalled_author_label

    assert _recalled_author_label(row, "1545541390392369165") == label


def test_the_current_time_uses_the_container_time_zone(monkeypatch):
    # Root, 1 November 2026: the container time zone, never a hardcoded
    # one. The legacy line used a fixed UTC-4 "AST".
    import re
    import time

    monkeypatch.setenv("TZ", "Europe/Madrid")
    time.tzset()
    try:
        prompt = _prompt(_bot(_Memory()))
    finally:
        monkeypatch.undo()
        time.tzset()
    line = next(row for row in prompt.splitlines() if row.startswith("User: alice"))
    assert re.search(r"\| \w{3} \d{4}-\d{2}-\d{2} \d{2}:\d{2} (CET|CEST) \| Channel:", line), line
    assert " AST" not in line


def test_no_source_file_hardcodes_a_time_zone():
    # The container zone is the only clock (root, 1 November 2026).
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[1]
    pattern = re.compile(
        r"timezone\(\s*(?:datetime\.)?timedelta|ZoneInfo\(\s*['\"]|hours=-4\b"
    )
    offenders = [
        f"{path.relative_to(root)}:{number}"
        for path in root.rglob("*.py")
        if path.relative_to(root).parts[0] not in {"tests", "audit", ".git", ".venv"}
        for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(text)
    ]
    assert offenders == []
