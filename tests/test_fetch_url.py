"""fetch_url: HTTP(S) URL validation, redirect walking, usable page text.

Current contract: `_is_safe_url` accepts any HTTP(S) URL with a hostname,
including private/local hosts, and refuses other schemes or a missing host.
This is not an SSRF isolation boundary.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot_tools import FetchUrlTool, _fetch_public_url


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
