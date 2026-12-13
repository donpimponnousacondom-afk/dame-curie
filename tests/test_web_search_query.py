import asyncio
from types import SimpleNamespace

from bot import DameCurieBot
from bot_tools import (
    FetchUrlTool,
    WebSearchTool,
)
from tool_schemas import build_openai_tools


def test_extract_search_query_strips_lookup_prefix():
    q = DameCurieBot._extract_search_query("look this up: mat dickie")
    assert "look this up" not in q.lower()
    assert "mat dickie" in q.lower()


def test_needs_up_to_date_skips_banter():
    for line in ("lol", "lmao", "wyd", "gm", "yeah", "how's it going"):
        assert DameCurieBot._needs_up_to_date_info(line) is False, line


def test_needs_up_to_date_explicit_lookup():
    assert DameCurieBot._needs_up_to_date_info("look this up") is True
    assert DameCurieBot._needs_up_to_date_info("search for ollama cloud pricing") is True
    assert DameCurieBot._needs_up_to_date_info("google that") is True
    assert DameCurieBot._needs_up_to_date_info("can you find out who that is") is True


def test_needs_up_to_date_current_events():
    assert DameCurieBot._needs_up_to_date_info("who won last night") is True
    assert DameCurieBot._needs_up_to_date_info("what's the weather in nyc") is True
    assert DameCurieBot._needs_up_to_date_info("what's the latest grok model") is True
    assert DameCurieBot._needs_up_to_date_info("new model drop today") is True


def test_needs_up_to_date_same_sentence_ai_recency_still_fires():
    assert DameCurieBot._needs_up_to_date_info("is there a new deepseek model out?") is True
    assert DameCurieBot._needs_up_to_date_info("any recent mistral benchmarks?") is True


def test_web_search_description_encourages_lookup():
    desc = WebSearchTool(SimpleNamespace()).get_description().lower()
    assert "don't search" not in desc
    assert "only if" not in desc
    assert "casual conversation" not in desc
    assert "unsure" in desc or "guess" in desc
    stamped = build_openai_tools({"web_search": WebSearchTool(SimpleNamespace())})[0][
        "function"
    ]["description"].lower()
    assert "returns output" in stamped
    assert "don't search" not in stamped


def test_fetch_url_description_is_for_reading_pages():
    desc = FetchUrlTool(SimpleNamespace()).get_description().lower()
    assert "only if" not in desc
    assert "page" in desc
    assert "web_search" in desc


def _search_bot():
    return SimpleNamespace(
        config=SimpleNamespace(RAG_WEB_STORE_ENABLED=False),
        memory=None,
    )


def test_web_search_formats_url_keyed_hits(monkeypatch):
    class FakeDDGS:
        def __init__(self, *a, **k):
            pass

        def text(self, query, **k):
            return [
                {
                    "title": "Example",
                    "url": "https://ex.com/page",
                    "excerpt": "A" * 80,
                }
            ]

    monkeypatch.setattr("bot_tools._DDGS", FakeDDGS)
    monkeypatch.setattr("bot_tools._DDGS_AVAILABLE", True)
    tool = WebSearchTool(_search_bot())
    result = asyncio.run(tool.execute(SimpleNamespace(guild=None), query="mat dickie"))
    assert not result.lower().startswith("error")
    assert "https://ex.com/page" in result
    assert "Example" in result
    assert "A" * 80 in result


def test_web_search_empty_ddgs_exception_is_not_an_error(monkeypatch):
    class FakeDDGS:
        def __init__(self, *a, **k):
            pass

        def text(self, query, **k):
            raise RuntimeError("No results found.")

    monkeypatch.setattr("bot_tools._DDGS", FakeDDGS)
    monkeypatch.setattr("bot_tools._DDGS_AVAILABLE", True)
    tool = WebSearchTool(_search_bot())
    result = asyncio.run(tool.execute(SimpleNamespace(guild=None), query="xyzzy"))
    assert result.startswith("No results found")
    assert not result.lower().startswith("error")


def test_web_search_timeout_names_its_type(monkeypatch):
    class FakeDDGS:
        def __init__(self, *a, **k):
            pass

        def text(self, query, **k):
            raise TimeoutError()

    monkeypatch.setattr("bot_tools._DDGS", FakeDDGS)
    monkeypatch.setattr("bot_tools._DDGS_AVAILABLE", True)
    tool = WebSearchTool(_search_bot())
    result = asyncio.run(tool.execute(SimpleNamespace(guild=None), query="xyzzy"))
    assert result == "Error searching: TimeoutError (no message)"
