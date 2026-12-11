import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from bot_tools import UsageTool
from tool_schemas import RESULT_TOOL_NAMES, build_openai_tools


@pytest.fixture
def usage_tool(monkeypatch):
    provider = SimpleNamespace(
        base_url="https://openrouter.ai/api/v1",
        api_key="synthetic-loaded-primary-key",
    )
    bot = SimpleNamespace(
        ai_provider=provider,
        config=SimpleNamespace(
            OPENAI_BASE_URL="https://api.deepseek.com/v1",
            OPENAI_API_KEY="synthetic-stale-config-key",
        ),
    )
    data = {
        "usage": 25.5,
        "usage_daily": 0.000031,
        "usage_weekly": 3.75,
        "usage_monthly": 9.25,
        "byok_usage": 17.38,
        "byok_usage_daily": 0.1,
        "byok_usage_weekly": 0.8,
        "byok_usage_monthly": 5.2,
        "limit": 100,
        "limit_remaining": 74.5,
        "limit_reset": "monthly",
        "include_byok_in_limit": False,
        "label": "PRIVATE-LABEL",
        "hash": "PRIVATE-HASH",
        "creator_user_id": "PRIVATE-USER-ID",
        "workspace_id": "PRIVATE-WORKSPACE-ID",
        "key": "PRIVATE-RESPONSE-KEY",
        "rate_limit": {"note": "PRIVATE-RATE-LIMIT-NOTE"},
    }
    response = MagicMock(status=200)
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=None)
    response.text = AsyncMock(return_value=json.dumps({"data": data}))
    session = MagicMock()
    session.get.return_value = response
    get_session = AsyncMock(return_value=session)
    monkeypatch.setattr("bot_tools._get_shared_session", get_session)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-stale-env-key")
    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "synthetic-unrelated-compat-key")
    monkeypatch.setenv("DAME_CURIE_USAGE_URL", "https://untrusted.example.invalid/usage")
    return UsageTool(bot), session, response, get_session, data


# Key stripping was removed on 2026-10-03: a whitespace-only key is a literal configured
# key, and test_uses_fixed_origin_loaded_key_and_no_redirects pins that literal value.
@pytest.mark.parametrize("key", [""])
def test_missing_loaded_key_never_borrows_environment_or_config(usage_tool, key):
    tool, session, _, get_session, _ = usage_tool
    tool.bot.ai_provider.api_key = key

    result = asyncio.run(tool.execute(SimpleNamespace()))

    assert "no API key" in result
    get_session.assert_not_awaited()
    session.get.assert_not_called()


def test_missing_loaded_provider_does_not_fall_back_to_config(usage_tool):
    tool, session, _, get_session, _ = usage_tool
    del tool.bot.ai_provider
    tool.bot.config.OPENAI_BASE_URL = "https://openrouter.ai/api/v1"

    result = asyncio.run(tool.execute(SimpleNamespace()))

    assert "only a loaded HTTPS OpenRouter primary is supported" in result
    get_session.assert_not_awaited()
    session.get.assert_not_called()


@pytest.mark.parametrize("status", [301, 302, 307, 308, 401, 402, 403, 429, 500])
def test_http_errors_and_redirects_never_read_or_expose_response_body(usage_tool, status, caplog):
    tool, session, response, _, _ = usage_tool
    response.status = status
    response.text.return_value = "PRIVATE-ERROR-BODY synthetic-loaded-primary-key"
    response.headers = {"Location": "https://untrusted.example.invalid/PRIVATE-REDIRECT"}

    result = asyncio.run(tool.execute(SimpleNamespace()))

    assert result == f"Error: OpenRouter key usage returned HTTP {status}; no usage data available."
    assert "PRIVATE-" not in result + caplog.text
    assert "synthetic-" not in result + caplog.text
    response.text.assert_not_awaited()
    session.get.assert_called_once()
    assert session.get.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    "body",
    [
        "<html>PRIVATE-HTML-BODY</html>",
        "PRIVATE-INVALID-JSON",
        "null",
        "[]",
        '"PRIVATE-STRING"',
        '{"data": null, "label": "PRIVATE-LABEL"}',
        '{"data": [], "label": "PRIVATE-LABEL"}',
        '{"error": "PRIVATE-ERROR"}',
    ],
)
def test_malformed_responses_never_echo_raw_data(usage_tool, body, caplog):
    tool, session, response, _, _ = usage_tool
    response.text.return_value = body

    result = asyncio.run(tool.execute(SimpleNamespace()))

    assert result.startswith("Error: OpenRouter key usage")
    assert "no usage data available" in result
    assert "PRIVATE-" not in result + caplog.text
    session.get.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        asyncio.TimeoutError("PRIVATE-TIMEOUT"),
        aiohttp.ClientConnectionError("PRIVATE-TRANSPORT synthetic-loaded-primary-key"),
        RuntimeError("PRIVATE-FAILURE synthetic-loaded-primary-key"),
    ],
)
def test_transport_failures_are_sanitized_without_retry(usage_tool, error, caplog):
    tool, session, _, _, _ = usage_tool
    session.get.side_effect = error

    result = asyncio.run(tool.execute(SimpleNamespace()))

    assert result.startswith("Error: OpenRouter key usage")
    assert "no usage data available" in result
    assert "PRIVATE-" not in result + caplog.text
    assert "synthetic-" not in result + caplog.text
    session.get.assert_called_once()


def test_session_failure_is_sanitized(usage_tool):
    tool, session, _, get_session, _ = usage_tool
    get_session.side_effect = RuntimeError("PRIVATE-SESSION-ERROR")

    result = asyncio.run(tool.execute(SimpleNamespace()))

    assert "no usage data available" in result
    assert "PRIVATE-" not in result
    session.get.assert_not_called()


@pytest.mark.parametrize("reset", ["daily", "weekly", "monthly", None])
@pytest.mark.parametrize("include_byok", [True, False])
def test_nullable_cap_and_reset_are_not_workspace_credit_balance(usage_tool, reset, include_byok):
    tool, _, response, _, data = usage_tool
    data.update(limit=None, limit_remaining=None, limit_reset=reset, include_byok_in_limit=include_byok)
    response.text.return_value = json.dumps({"data": data})

    result = asyncio.run(tool.execute(SimpleNamespace()))

    assert "Key spending cap: no key cap" in result
    assert "Key remaining cap: no key cap" in result
    assert f"Key cap reset: {'none' if reset is None else reset}" in result
    assert f"External BYOK counts toward key cap: {'yes' if include_byok else 'no'}" in result
    assert "not an account/workspace balance or a guarantee requests can run" in result


def test_missing_fields_are_unknown_not_zero_unlimited_or_no_reset(usage_tool):
    tool, _, response, _, _ = usage_tool
    response.text.return_value = '{"data": {}}'

    result = asyncio.run(tool.execute(SimpleNamespace()))

    assert result.count(": unknown") == 12
    assert "$0" not in result
    assert "no key cap" not in result
    assert "Key cap reset: none" not in result
    assert "Rate-limited: none" not in result


def test_schema_preserves_name_and_explains_per_key_scope(usage_tool):
    tool, _, _, _, _ = usage_tool

    schema = build_openai_tools({"usage": tool})[0]["function"]

    assert schema["name"] == "usage"
    assert "usage" in RESULT_TOOL_NAMES
    assert schema["description"].endswith("[returns output]")
    assert "current UTC day/week/month" in schema["description"]
    assert "Not account/workspace balance, token counts or cache ratios" in schema["description"]
    assert "not necessarily this bot alone" in schema["description"]
    assert set(schema["parameters"]["properties"]) == {"explanation"}
    assert "z3ki" not in schema["description"]
