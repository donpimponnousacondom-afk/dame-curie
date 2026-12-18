"""Global per-user entity memory.

The premise: a Discord user id is already global - the same person in two
servers and a DM is one id - but nothing in the store used that. Channel
memory is per-channel, LTM is unattributed, and shared-context facts are
scoped strings. So the bot could learn your name in one server and meet you
as a stranger in the next. These tests pin the properties that make that
false, and the write-time dedup that keeps a re-asserted fact from being
reported as a failure.
"""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

from rag_memory import MAX_ENTITY_ALIASES, RAGMemoryManager


def _run(coro):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_identity_accumulates_across_guilds_and_dms(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.observe_user("111", "alice", guild_id="g1")
        await mgr.observe_user("111", "alice", guild_id="g2")
        await mgr.observe_user("111", "Al", is_dm=True)

        entity = mgr.get_user_entity("111")
        assert entity["guild_ids"] == ["g1", "g2"]
        assert entity["dm_seen"] is True
        assert entity["message_count"] == 3
        # Newest name first: the current alias is what identifies them now,
        # the older ones are what make them recognisable.
        assert entity["display_names"] == ["Al", "alice"]

    _run(run())


def test_alias_list_is_bounded(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        for i in range(MAX_ENTITY_ALIASES + 5):
            await mgr.observe_user("111", f"name{i}")
        names = mgr.get_user_entity("111")["display_names"]
        assert len(names) == MAX_ENTITY_ALIASES
        assert names[0] == f"name{MAX_ENTITY_ALIASES + 4}"

    _run(run())


def test_observing_an_unknown_user_is_a_no_op(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.observe_user("", "nobody")
        assert mgr.list_user_entities() == []
        assert mgr.get_user_entity("") is None
        assert mgr.get_user_entity("nope") is None

    _run(run())


def test_the_same_fact_twice_is_a_dedup_not_a_second_row(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        first, created_first = await mgr.add_entity_fact("111", "works night shifts")
        second, created_second = await mgr.add_entity_fact(
            "111", "works night shifts", importance=9
        )
        assert created_first is True
        assert created_second is False
        assert first == second
        facts = await mgr.get_entity_facts("111")
        assert len(facts) == 1
        # A re-assertion raises the fact's importance rather than being lost.
        assert facts[0]["importance"] == 9

    _run(run())


def test_existing_user_scoped_shared_context_is_folded_in(tmp_path):
    # Upgrading should not start every profile from empty: `user:<id>` and
    # `dm:<id>` shared-context rows are the same tier under an older name.
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.add_shared_context(
            {"content": "prefers tabs", "scope": "user:111", "importance": 7}
        )
        await mgr.add_shared_context(
            {"content": "asked in a DM", "scope": "dm:111", "importance": 6}
        )
        await mgr.add_shared_context(
            {"content": "someone else's", "scope": "user:222", "importance": 9}
        )
        contents = [f["content"] for f in await mgr.get_entity_facts("111")]
        assert "prefers tabs" in contents
        assert "asked in a DM" in contents
        assert "someone else's" not in contents

        excluded = await mgr.get_entity_facts("111", include_shared_context=False)
        assert excluded == []

    _run(run())


def test_profile_preserves_important_facts_and_skips_duplicate_or_large_rows(tmp_path: Path) -> None:
    """Repeated copies and large matches cannot crowd out the identity fact."""
    async def run() -> None:
        """Check size and item limits against a profile with more semantic hits than slots."""
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.add_entity_fact("111", "prefers Ada", importance=10)
        mgr.rag_search = AsyncMock(return_value=[
            {"id": str(i), "content": body, "similarity": 0.8, "importance": 4}
            for i, body in enumerate(["boat " * 120, "likes tea", "likes tea", "likes cake", "likes art"])
        ])
        facts = await mgr.get_entity_facts("111", query="lunch", budget=40, top_k=3)
        assert {fact["content"] for fact in facts} == {"prefers Ada", "likes tea", "likes cake"}
        wide = await mgr.get_entity_facts("111", query="lunch", budget=2000, top_k=3)
        assert "prefers Ada" in {fact["content"] for fact in wide}

    asyncio.run(run())


def test_zero_budget_skips_profile_search_and_blank_facts_never_fill_a_slot(tmp_path: Path) -> None:
    """Skip the lookup when no text can fit. Ignore blank facts when it runs."""
    manager = RAGMemoryManager(str(tmp_path))
    manager.rag_search = AsyncMock(return_value=[
        {"id": "empty", "content": "  ", "similarity": 1.0, "importance": 1},
    ])
    assert asyncio.run(manager.get_entity_facts("111", query="lunch", budget=0)) == []
    manager.rag_search.assert_not_awaited()
    assert asyncio.run(manager.get_entity_facts("111", query="lunch", budget=5)) == []
    manager.rag_search.assert_awaited_once()
    manager._db.close()


def test_the_budget_trims_from_the_tail(tmp_path: Path) -> None:
    """The first whole fact fits the token limit even when its text has more characters."""
    from context_tokens import token_count

    async def run() -> None:
        """Check the exact boundary before and after the second fact fits."""
        mgr = RAGMemoryManager(str(tmp_path))
        first, second = "Prefers walking home.", "Needs an umbrella."
        await mgr.add_entity_fact("111", first, importance=10)
        await mgr.add_entity_fact("111", second, importance=5)
        total = token_count(first) + token_count(second)
        kept = await mgr.get_entity_facts("111", budget=total - 1)
        assert [f["content"] for f in kept] == [first]
        profile = await mgr.get_user_profile("111", budget=total)
        assert [f["content"] for f in profile["facts"]] == [first, second]
        assert await mgr.get_entity_facts("111", budget=0) == []
        mgr._db.close()

    _run(run())


def test_a_fact_creates_the_person(tmp_path):
    # A fact can arrive before the person has ever spoken (an admin note, an
    # extraction from someone else's message). They must still show up.
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.add_entity_fact("333", "runs the server")
        assert [e["user_id"] for e in mgr.list_user_entities()] == ["333"]
        assert mgr.get_user_entity("333")["fact_count"] == 1
        assert mgr.entity_stats() == {"users": 1, "facts": 1, "facts_embedded": 0}

    _run(run())


def test_empty_writes_are_refused(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        assert await mgr.add_entity_fact("", "something") == ("", False)
        assert await mgr.add_entity_fact("111", "   ") == ("", False)
        assert await mgr.get_entity_facts("") == []

    _run(run())


def test_facts_can_be_removed(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        fid, _ = await mgr.add_entity_fact("111", "temporary")
        assert await mgr.remove_entity_fact(fid) is True
        assert await mgr.remove_entity_fact(fid) is False
        assert await mgr.get_entity_facts("111") == []

    _run(run())


def test_profile_bundles_identity_and_facts(tmp_path):
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        await mgr.observe_user("111", "alice", guild_id="g1")
        await mgr.add_entity_fact("111", "likes fish")
        profile = await mgr.get_user_profile("111")
        assert profile["display_names"] == ["alice"]
        assert [f["content"] for f in profile["facts"]] == ["likes fish"]

    _run(run())


# ─── write-time dedup for plain LTM ─────────────────────────────────────


def test_repeating_an_ltm_line_is_a_dedup_not_an_error(tmp_path):
    # The unique index always refused the duplicate; it refused it by raising,
    # which apply_ltm_batch counted as an error - and models retry failures.
    async def run():
        mgr = RAGMemoryManager(str(tmp_path))
        first, created_first = await mgr.add_long_term_memory_dedup("the sky is blue")
        second, created_second = await mgr.add_long_term_memory_dedup("the sky is blue")
        assert created_first is True
        assert created_second is False
        assert first == second
        assert len(mgr.get_long_term_memory()) == 1

        result = await mgr.apply_ltm_batch(
            [
                {"kind": "add", "content": "a brand new fact"},
                {"kind": "add", "content": "a brand new fact"},
            ]
        )
        assert result["added"] == 1
        assert result["deduped"] == 1
        assert result["errors"] == 0

    _run(run())
