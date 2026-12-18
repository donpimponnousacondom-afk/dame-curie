import asyncio
import base64
import json
import runpy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import config as config_module
from bot import DameCurieBot

ROOT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)


@pytest.fixture
def identity_env(monkeypatch, tmp_path):
    monkeypatch.setenv("DAME_CURIE_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("DISCORD_TOKEN", "synthetic-token")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://chat.example.invalid/v1")
    monkeypatch.setenv("OPENAI_MODEL", "synthetic-chat-model")
    monkeypatch.setenv("DISCORD_CLIENT_PLATFORM", "Linux")
    monkeypatch.setenv("DISCORD_CLIENT_CHROME_VERSION", "152")


def _validate():
    runpy.run_path(config_module.__file__)["Config"].validate()


def test_config_accepts_chrome_152_on_linux(identity_env):
    _validate()


@pytest.mark.parametrize(
    "name,value",
    [
        ("DISCORD_CLIENT_PLATFORM", None),
        ("DISCORD_CLIENT_PLATFORM", ""),
        ("DISCORD_CLIENT_PLATFORM", "linux"),
        ("DISCORD_CLIENT_PLATFORM", "Android"),
        ("DISCORD_CLIENT_CHROME_VERSION", None),
        ("DISCORD_CLIENT_CHROME_VERSION", ""),
        ("DISCORD_CLIENT_CHROME_VERSION", "152.0.0.0"),
        ("DISCORD_CLIENT_CHROME_VERSION", "160"),
    ],
)
def test_config_stops_startup_without_a_valid_identity(
    identity_env, monkeypatch, name, value
):
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=name):
        _validate()


def _api_response(os_name="Linux", browser="Chrome"):
    return {
        "properties": {
            "os": os_name,
            "browser": browser,
            "device": "",
            "browser_user_agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
            ),
            "browser_version": "159.0.0.0",
            "os_version": "",
            "client_build_number": 697750,
        },
        "extra_gateway_properties": {"is_fast_connect": False},
        "encoded": "synthetic-encoded-for-chrome-159",
    }


def _bot(platform="Linux", version="152"):
    return SimpleNamespace(
        config=SimpleNamespace(
            DISCORD_CLIENT_PLATFORM=platform, DISCORD_CLIENT_CHROME_VERSION=version
        ),
        http=SimpleNamespace(proxy=None, proxy_auth=None),
    )


def test_identity_is_chrome_152_on_linux(monkeypatch):
    fetch = AsyncMock(return_value=_api_response())
    monkeypatch.setattr(discord.HeadersContext, "fetch_api_properties", fetch)

    headers = asyncio.run(DameCurieBot.headers_context(_bot()))

    assert fetch.await_args.kwargs["browser"] == "chrome"
    assert fetch.await_args.kwargs["platform"] == "linux"
    assert headers.user_agent == ROOT_USER_AGENT
    assert headers.impersonate == "chrome152"
    assert headers.client_hints["Sec-CH-UA-Platform"] == '"Linux"'
    assert '"Google Chrome";v="152"' in headers.client_hints["Sec-CH-UA"]
    sent = json.loads(base64.b64decode(headers.encoded_super_properties))
    assert sent["browser_user_agent"] == ROOT_USER_AGENT
    assert sent["browser_version"] == "152.0.0.0"
    assert sent["os"] == "Linux"
    assert sent["client_build_number"] == 697750
    assert headers.gateway_properties["browser_user_agent"] == ROOT_USER_AGENT
    assert headers.gateway_properties["is_fast_connect"] is False


def test_library_session_uses_the_configured_identity(monkeypatch):
    fetch = AsyncMock(return_value=_api_response())
    monkeypatch.setattr(discord.HeadersContext, "fetch_api_properties", fetch)
    bot = _bot()
    bot.headers_context = DameCurieBot.headers_context.__get__(bot)

    async def start():
        bot.http = discord.http.HTTPClient(loop=asyncio.get_running_loop(), client=bot)
        await bot.http.startup()
        await bot.http.close()

    asyncio.run(start())

    assert bot.http.user_agent == ROOT_USER_AGENT
    assert bot.http.headers.impersonate == "chrome152"


def test_identity_stops_when_the_info_api_returns_another_platform(monkeypatch):
    fetch = AsyncMock(return_value=_api_response(os_name="Windows"))
    monkeypatch.setattr(discord.HeadersContext, "fetch_api_properties", fetch)

    with pytest.raises(
        RuntimeError, match="Windows Chrome properties for Linux Chrome"
    ):
        asyncio.run(DameCurieBot.headers_context(_bot()))


def test_info_api_failure_stops_the_login(monkeypatch):
    fetch = AsyncMock(
        side_effect=discord.HTTPException(
            SimpleNamespace(status=503, reason="down"), "down"
        )
    )
    monkeypatch.setattr(discord.HeadersContext, "fetch_api_properties", fetch)

    with pytest.raises(discord.HTTPException):
        asyncio.run(DameCurieBot.headers_context(_bot()))
