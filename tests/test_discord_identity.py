import asyncio
import base64
import json
import runpy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import curl_cffi.requests
import discord
import pytest

import config as config_module
import doctor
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


def _api_response(os_name="Linux", browser="Chrome", build=697750, extra=None):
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
            "client_build_number": build,
        },
        "extra_gateway_properties": {"is_fast_connect": False}
        if extra is None
        else extra,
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
    sessions = []
    real_session = curl_cffi.requests.AsyncSession

    def recording_session(*args, **kwargs):
        sessions.append(kwargs)
        return real_session(*args, **kwargs)

    monkeypatch.setattr(curl_cffi.requests, "AsyncSession", recording_session)
    bot = _bot()
    bot.headers_context = DameCurieBot.headers_context.__get__(bot)

    async def start():
        bot.http = discord.http.HTTPClient(loop=asyncio.get_running_loop(), client=bot)
        try:
            await bot.http.startup()
        finally:
            await bot.http.close()

    asyncio.run(start())

    assert [kwargs["impersonate"] for kwargs in sessions] == ["chrome152"]
    assert bot.http.user_agent == ROOT_USER_AGENT


def test_macos_identity_uses_the_mac_os_x_properties(monkeypatch):
    response = _api_response(os_name="Mac OS X")
    fetch = AsyncMock(return_value=response)
    monkeypatch.setattr(discord.HeadersContext, "fetch_api_properties", fetch)

    headers = asyncio.run(DameCurieBot.headers_context(_bot(platform="macOS")))

    assert fetch.await_args.kwargs["platform"] == "mac"
    assert headers.impersonate == "chrome152_macos"
    assert headers.user_agent == (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
    )
    assert headers.client_hints["Sec-CH-UA-Platform"] == '"macOS"'


def test_identity_stops_when_the_info_api_returns_another_platform(monkeypatch):
    fetch = AsyncMock(return_value=_api_response(os_name="Windows"))
    monkeypatch.setattr(discord.HeadersContext, "fetch_api_properties", fetch)

    with pytest.raises(
        RuntimeError, match="Windows Chrome properties for Linux Chrome"
    ):
        asyncio.run(DameCurieBot.headers_context(_bot()))


def _info_api_error(status):
    return discord.HTTPException(
        SimpleNamespace(status=status, reason="refused"), "refused"
    )


def test_info_api_failure_stops_the_login(monkeypatch):
    fetch = AsyncMock(side_effect=_info_api_error(503))
    monkeypatch.setattr(discord.HeadersContext, "fetch_api_properties", fetch)

    with pytest.raises(
        RuntimeError, match="Info API for the Discord identity failed: HTTP 503"
    ) as raised:
        asyncio.run(DameCurieBot.headers_context(_bot()))

    assert isinstance(raised.value.__cause__, discord.HTTPException)


def test_info_api_401_is_not_reported_as_a_rejected_token(monkeypatch):
    fetch = AsyncMock(side_effect=_info_api_error(401))
    monkeypatch.setattr(discord.HeadersContext, "fetch_api_properties", fetch)
    bot = _bot()
    bot.headers_context = DameCurieBot.headers_context.__get__(bot)

    async def login():
        bot.http = discord.http.HTTPClient(loop=asyncio.get_running_loop(), client=bot)
        try:
            await bot.http.static_login("synthetic-token")
        finally:
            await bot.http.close()

    with pytest.raises(RuntimeError, match="HTTP 401"):
        asyncio.run(login())


@pytest.mark.parametrize("build", [None, "697750", 697750.0])
def test_identity_stops_without_a_build_number(monkeypatch, build):
    response = _api_response(build=build)
    if build is None:
        del response["properties"]["client_build_number"]
    monkeypatch.setattr(
        discord.HeadersContext, "fetch_api_properties", AsyncMock(return_value=response)
    )

    with pytest.raises(RuntimeError, match="no client build number"):
        asyncio.run(DameCurieBot.headers_context(_bot()))


@pytest.mark.parametrize(
    "key,value", [("os", "Windows"), ("browser_version", "160.0.0.0")]
)
def test_identity_stops_when_gateway_properties_override_it(monkeypatch, key, value):
    response = _api_response(extra={"is_fast_connect": False, key: value})
    monkeypatch.setattr(
        discord.HeadersContext, "fetch_api_properties", AsyncMock(return_value=response)
    )

    with pytest.raises(RuntimeError, match=f"override the identity: {key}"):
        asyncio.run(DameCurieBot.headers_context(_bot()))


@pytest.mark.parametrize("key", ["browser_version", "browser_user_agent"])
def test_gateway_properties_cannot_replace_the_configured_version(monkeypatch, key):
    response = _api_response(extra={key: "Chrome/160"})
    del response["properties"][key]
    monkeypatch.setattr(
        discord.HeadersContext, "fetch_api_properties", AsyncMock(return_value=response)
    )

    with pytest.raises(RuntimeError, match=f"override the identity: {key}"):
        asyncio.run(DameCurieBot.headers_context(_bot()))


def test_null_gateway_properties_are_none(monkeypatch):
    response = _api_response()
    response["extra_gateway_properties"] = None
    monkeypatch.setattr(
        discord.HeadersContext, "fetch_api_properties", AsyncMock(return_value=response)
    )

    headers = asyncio.run(DameCurieBot.headers_context(_bot()))

    assert headers.gateway_properties == headers.super_properties


def test_gateway_properties_that_are_not_an_object_stop_the_login(monkeypatch):
    response = _api_response(extra=["os"])
    monkeypatch.setattr(
        discord.HeadersContext, "fetch_api_properties", AsyncMock(return_value=response)
    )

    with pytest.raises(RuntimeError, match="not an object"):
        asyncio.run(DameCurieBot.headers_context(_bot()))


def test_info_api_timeout_names_the_info_api(monkeypatch):
    monkeypatch.setattr(
        discord.HeadersContext,
        "fetch_api_properties",
        AsyncMock(side_effect=TimeoutError()),
    )

    with pytest.raises(
        RuntimeError, match="Info API for the Discord identity failed: TimeoutError"
    ):
        asyncio.run(DameCurieBot.headers_context(_bot()))


@pytest.mark.parametrize(
    "platform,version,expected",
    [
        ("Linux", "152", None),
        ("Linux", "160", "chrome160"),
        ("linux", "152", "DISCORD_CLIENT_PLATFORM"),
        ("Linux", "", "DISCORD_CLIENT_CHROME_VERSION"),
    ],
)
def test_doctor_uses_the_startup_identity_check(
    monkeypatch, platform, version, expected
):
    monkeypatch.setattr(doctor, "problems", [])
    lines = []
    monkeypatch.setattr(
        doctor,
        "line",
        lambda status, label, detail="": lines.append((status, label, detail)),
    )
    cfg = SimpleNamespace(
        DISCORD_TOKEN="synthetic-token",
        DISCORD_CLIENT_PLATFORM=platform,
        DISCORD_CLIENT_CHROME_VERSION=version,
        OPENAI_BASE_URL="https://chat.example.invalid/v1",
        OPENAI_MODEL="synthetic-chat-model",
        DAME_CURIE_OWNER_IDS=[1],
    )

    doctor.check_required_settings(cfg)

    identity = next(entry for entry in lines if entry[1].startswith("Discord identity"))
    if expected is None:
        assert identity[0] == "ok"
        assert doctor.problems == []
    else:
        assert identity[0] == "bad"
        assert expected in identity[2]
        assert doctor.problems == [
            "set DISCORD_CLIENT_PLATFORM and DISCORD_CLIENT_CHROME_VERSION in .env"
        ]
