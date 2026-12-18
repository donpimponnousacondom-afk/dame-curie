import asyncio
import json
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import bot_tools
from bot_tools import ParallelSearchTool
from tool_prompts import tool_system_prompt


def _search(monkeypatch, answer, **arguments):
    """Run the tool against a local server. Return its result and the requests."""
    requests = []

    async def handle(request):
        requests.append(
            (request.path, request.headers.get("x-api-key"), await request.json())
        )
        return await answer()

    async def run():
        app = web.Application()
        app.router.add_post("/v1/search", handle)
        async with TestServer(app) as server, aiohttp.ClientSession() as session:

            async def shared_session():
                return session

            monkeypatch.setattr(bot_tools, "_get_shared_session", shared_session)
            monkeypatch.setattr(
                ParallelSearchTool, "URL", str(server.make_url("/v1/search"))
            )
            tool = ParallelSearchTool(
                SimpleNamespace(
                    config=SimpleNamespace(PARALLEL_API_KEY="synthetic-key")
                )
            )
            return await tool.execute(None, **arguments)

    return asyncio.run(run()), requests


def _json_answer(payload):
    async def answer():
        return web.json_response(payload)

    return answer


def test_the_request_and_the_result(monkeypatch):
    result, requests = _search(
        monkeypatch,
        _json_answer(
            {
                "results": [
                    {
                        "url": "https://a.example",
                        "title": "A",
                        "publish_date": "2026-12-08",
                        "excerpts": ["one", "two"],
                    },
                    {
                        "url": "https://b.example",
                        "title": None,
                        "publish_date": None,
                        "excerpts": ["three"],
                    },
                ],
                "warnings": [{"type": "warning", "message": "a query was dropped"}],
            }
        ),
        objective="Find the newest release.",
        search_queries=["newest release", "release date"],
    )

    assert requests == [
        (
            "/v1/search",
            "synthetic-key",
            {
                "objective": "Find the newest release.",
                "search_queries": ["newest release", "release date"],
                "mode": "fast",
                "max_chars_total": 20_000,
            },
        )
    ]
    assert result == (
        "Warning from Parallel: a query was dropped\n\n"
        "1. A (published 2026-12-08)\nhttps://a.example\none\ntwo\n\n"
        "2. No title\nhttps://b.example\nthree"
    )


def test_an_empty_result_is_not_an_error(monkeypatch):
    result, _ = _search(
        monkeypatch, _json_answer({"results": []}), objective="x", search_queries=["x"]
    )

    assert result == "No results found."


@pytest.mark.parametrize("status", [401, 402, 422, 429, 500])
def test_an_http_error_names_the_status_and_the_cause(monkeypatch, status):
    async def answer():
        return web.json_response({"message": "the cause"}, status=status)

    result, requests = _search(monkeypatch, answer, objective="x", search_queries=["x"])

    assert (
        result
        == f"Error: Parallel returned status {status}: {json.dumps({'message': 'the cause'})}"
    )
    assert len(requests) == 1


def test_a_redirect_does_not_send_the_key_elsewhere(monkeypatch):
    async def answer():
        return web.Response(status=307, headers={"Location": "/v1/search"})

    result, requests = _search(monkeypatch, answer, objective="x", search_queries=["x"])

    assert result.startswith("Error: Parallel returned status 307")
    assert len(requests) == 1


def test_a_timeout_and_a_bad_body_are_named(monkeypatch):
    async def slow():
        await asyncio.sleep(5)

    async def not_json():
        return web.Response(text="<html>")

    monkeypatch.setattr(ParallelSearchTool, "TIMEOUT_S", 0.2)
    timeout, _ = _search(monkeypatch, slow, objective="x", search_queries=["x"])
    bad_body, _ = _search(monkeypatch, not_json, objective="x", search_queries=["x"])

    assert timeout.startswith("Error: Parallel search failed: TimeoutError")
    assert bad_body.startswith(
        "Error: Parallel search failed: JSONDecodeError: Expecting value"
    )


@pytest.mark.parametrize("background", [False, True])
def test_the_prompt_names_parallel_search_first(background: bool) -> None:
    """Prefer Parallel when both engines and the page reader are available."""
    prompt = tool_system_prompt(
        ["parallel_search", "web_search", "fetch_url"], {}, native=True, background=background
    )

    assert "call parallel_search first, then fetch_url" in prompt
    assert "web_search first" not in prompt


@pytest.mark.parametrize("names", [["web_search"], ["parallel_search"], ["fetch_url"], []])
@pytest.mark.parametrize("native", [True, False])
def test_search_guidance_uses_the_current_catalog(names: list[str], native: bool) -> None:
    """The model must not be sent to a missing search engine or page reader."""
    prompt = tool_system_prompt(names, dict.fromkeys(names, "tool"), native=native)
    for name in ("web_search", "parallel_search", "fetch_url"):
        if name not in names:
            assert name not in prompt
    for engine in ("web_search", "parallel_search"):
        if engine in names:
            assert f"call {engine}" in prompt
