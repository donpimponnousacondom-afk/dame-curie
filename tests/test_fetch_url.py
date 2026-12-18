"""fetch_url: HTTP(S) URL validation, redirect walking, usable page text.

Current contract: `_is_safe_url` accepts any HTTP(S) URL with a hostname,
including private/local hosts, and refuses other schemes or a missing host.
This is not an SSRF isolation boundary.
"""

import asyncio
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_tools import FetchUrlTool, _fetch_public_url
from context_tokens import token_count, token_prefix
from tool_schemas import TOOL_PARAMETERS


class _Content:
    def __init__(self, data: bytes):
        self._data = data

    async def iter_chunked(self, _n):
        yield self._data


class FakeResp:
    def __init__(self, status, *, headers=None, body=b""):
        self.status = status
        self.headers = headers or {}
        self.content = _Content(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class FakeSession:
    def __init__(self, by_url: dict[str, FakeResp]):
        self.by_url = by_url
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        resp = self.by_url.get(url)
        if resp is None:
            return FakeResp(404)
        return resp


def _run(coro):
    return asyncio.run(coro)


def test_fetch_url_rejects_invalid_scheme_before_network(monkeypatch):
    session = AsyncMock(side_effect=AssertionError("session must not be acquired"))
    monkeypatch.setattr("bot_tools._get_shared_session", session)
    tool = FetchUrlTool(SimpleNamespace())
    msg = SimpleNamespace(id=1, channel=SimpleNamespace(id=2))
    result = _run(tool.execute(msg, url="file:///etc/passwd"))
    assert result == "Error: URL must use HTTP(S) and include a hostname"
    session.assert_not_awaited()


@pytest.mark.parametrize("limit", [0, -1, 4097, None, False, True, 8.0, "64"])
def test_fetch_url_refuses_invalid_token_limits_before_network(monkeypatch: pytest.MonkeyPatch, limit: object) -> None:
    """Only integer limits in the schema's range can start a request."""
    fetch = AsyncMock()
    monkeypatch.setattr("bot_tools._fetch_public_url", fetch)
    tool = FetchUrlTool(SimpleNamespace())
    result = _run(tool.execute(SimpleNamespace(), url="https://example.test/page", max_content_tokens=limit))
    assert result == "Error: max_content_tokens must be an integer from 1 to 4096"
    fetch.assert_not_awaited()


def test_fetch_url_rejects_legacy_limit_before_media_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """An old tool call must explain the unit change even when both parameters are present."""
    image = AsyncMock()
    monkeypatch.setattr("bot_tools.SeeImageTool.execute", image)
    tool = FetchUrlTool(SimpleNamespace())
    result = _run(tool.execute(SimpleNamespace(), url="https://example.test/p.png", max_length=50, max_content_tokens=64))
    assert result.startswith("Error: max_length") and "max_content_tokens" in result
    image.assert_not_awaited()
    properties = TOOL_PARAMETERS["fetch_url"]["properties"]
    assert "max_length" not in properties
    assert properties["max_content_tokens"]["type"] == "integer"
    assert "max_content_tokens" in tool.get_description() and "max_length" not in tool.get_description()


@pytest.mark.parametrize(
    ("content_type", "template", "first"),
    [
        ("text/plain", "Words %s", "Words "),
        ("text/html", "<html><p>Words %s</p></html>", "Words "),
        ("application/json", '{"words":"%s"}', '{\n  "words": "'),
        ("image/svg+xml", "<svg><text>%s</text></svg>", "<svg><text>"),
    ],
)
def test_fetch_url_limits_decoded_text_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, content_type: str, template: str, first: str
) -> None:
    """Keep the omission notice inside the limit for every text format, including SVG."""
    url = "https://example.test/page"
    body = (template % ("夜🌌" * 400)).encode()
    fetch = AsyncMock(return_value=(url, content_type, body))
    monkeypatch.setattr("bot_tools._fetch_public_url", fetch)
    threads = []

    def observe_prefix(text: str, limit: int, marker: str) -> str:
        """Check which thread actually runs the tokenizer."""
        threads.append(get_ident())
        return token_prefix(text, limit, marker)

    monkeypatch.setattr("bot_tools.token_prefix", observe_prefix)
    result = _run(FetchUrlTool(SimpleNamespace()).execute(SimpleNamespace(), url=url, max_content_tokens=64))
    fetch.assert_awaited_once_with(url, max_bytes=1024 * 1024)
    assert threads and get_ident() not in threads
    assert result.startswith(first) and result.endswith("\n... (truncated)")
    assert "�" not in result and token_count(result) <= 64


def test_fetch_url_default_ceiling_and_one_token_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default preserves compact text beyond the old character cap and bounds dense pages."""
    url = "https://example.test/page"
    plain = "word " * 3200 + "end"
    assert len(plain) > 15_000 and token_count(plain) < 4096
    long_page = (url, "text/plain", b"status=42\n" * 3000)
    fetch = AsyncMock(side_effect=[(url, "text/plain", plain.encode()), long_page, long_page, long_page])
    monkeypatch.setattr("bot_tools._fetch_public_url", fetch)
    tool = FetchUrlTool(SimpleNamespace())
    msg = SimpleNamespace()
    assert _run(tool.execute(msg, url=url)) == plain
    default = _run(tool.execute(msg, url=url))
    assert default == _run(tool.execute(msg, url=url, max_content_tokens=4096))
    assert default.endswith("\n... (truncated)") and 4090 <= token_count(default) <= 4096
    tiny = _run(tool.execute(msg, url=url, max_content_tokens=1))
    assert tiny == "…" and token_count(tiny) == 1


def test_fetch_public_url_refuses_invalid_redirect_hop(monkeypatch):
    session = FakeSession(
        {
            "https://ex.com/jump": FakeResp(
                302, headers={"Location": "file:///etc/passwd"}
            ),
        }
    )

    async def _session():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", _session)
    try:
        _run(_fetch_public_url("https://ex.com/jump", max_bytes=1024))
        raise AssertionError("expected invalid-redirect refusal")
    except ValueError as e:
        assert "HTTP(S)" in str(e)
    assert [call[0] for call in session.calls] == ["https://ex.com/jump"]
