import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import DameCurieBot
from bot_tools import JoinServerTool
from captcha_solver import CaptchaSolveError
from error_reporting import register_secrets


class Challenge(Exception):
    service = "hcaptcha"
    sitekey = "site"
    rqdata = None
    should_serve_invisible = False


def _client_with_handler(solver):
    bot = SimpleNamespace(
        _auto_captcha_solver=solver,
        _captcha_summary=lambda exception: "challenge",
    )
    handler = DameCurieBot._handle_captcha.__get__(bot)
    return SimpleNamespace(captcha_handler=handler)


def test_library_passes_the_challenge_to_the_solver():
    solver = SimpleNamespace(solve=AsyncMock(return_value="captcha-key"))
    client = _client_with_handler(solver)

    key = asyncio.run(discord.Client.handle_captcha(client, Challenge()))

    assert key == "captcha-key"
    solver.solve.assert_awaited_once_with(
        service="hcaptcha", sitekey="site", rqdata=None, invisible=False
    )


def test_without_a_solver_the_library_gets_the_original_challenge():
    client = _client_with_handler(None)
    challenge = Challenge()

    with pytest.raises(Challenge) as raised:
        asyncio.run(discord.Client.handle_captcha(client, challenge))

    assert raised.value is challenge


def test_a_failed_solver_is_the_cause_of_the_raised_challenge():
    failure = CaptchaSolveError("solver timed out after 120 s")
    solver = SimpleNamespace(solve=AsyncMock(side_effect=failure))
    client = _client_with_handler(solver)
    challenge = Challenge()

    with pytest.raises(Challenge) as raised:
        asyncio.run(discord.Client.handle_captcha(client, challenge))

    assert raised.value is challenge
    assert raised.value.__cause__ is failure


def _join_bot(challenge):
    class FakeInvite:
        guild = SimpleNamespace(
            name="Target",
            id=42,
            features=[],
            verification_level=SimpleNamespace(name="none"),
        )
        approximate_member_count = 10

        async def accept(self):
            raise challenge

    return SimpleNamespace(
        config=SimpleNamespace(
            CAPTCHA_SOLVER_SERVICE="capsolver", CAPTCHA_SOLVER_API_KEY="set"
        ),
        _is_admin=lambda _uid: True,
        fetch_invite=AsyncMock(return_value=FakeInvite()),
        get_guild=lambda _gid: None,
    )


def test_join_server_names_the_solver_failure():
    challenge = discord.CaptchaRequired(
        SimpleNamespace(status=400, reason="Bad Request"),
        {
            "captcha_key": ["captcha-required"],
            "captcha_sitekey": "site",
            "captcha_service": "hcaptcha",
        },
    )
    challenge.__cause__ = CaptchaSolveError("solver timed out after 120 s")

    bot = _join_bot(challenge)
    message = SimpleNamespace(author=SimpleNamespace(id=1))

    result = asyncio.run(
        JoinServerTool(bot).execute(message, invite="https://discord.gg/target")
    )

    assert result.startswith("Error joining Target: CAPTCHA REQUIRED")
    assert (
        "Auto-solver failed: CaptchaSolveError: solver timed out after 120 s" in result
    )


def test_join_server_redacts_the_solver_key_in_the_failure():
    register_secrets(["synthetic-solver-key-0123456789"])
    challenge = discord.CaptchaRequired(
        SimpleNamespace(status=400, reason="Bad Request"),
        {"captcha_key": ["captcha-required"], "captcha_sitekey": "site"},
    )
    challenge.__cause__ = CaptchaSolveError(
        "2captcha: request failed: 302, message='Too many redirects', "
        "url='https://2captcha.com/in.php?key=synthetic-solver-key-0123456789'"
    )
    result = asyncio.run(
        JoinServerTool(_join_bot(challenge)).execute(
            SimpleNamespace(author=SimpleNamespace(id=1)),
            invite="https://discord.gg/target",
        )
    )

    assert "Auto-solver failed: CaptchaSolveError: 2captcha: request failed" in result
    assert "synthetic-solver-key-0123456789" not in result


def test_a_failed_solver_is_logged_without_its_key(caplog):
    register_secrets(["synthetic-solver-key-9876543210"])
    failure = CaptchaSolveError(
        "2captcha: request failed: 302, message='Too many redirects', "
        "url='https://2captcha.com/in.php?key=synthetic-solver-key-9876543210'"
    )
    client = _client_with_handler(SimpleNamespace(solve=AsyncMock(side_effect=failure)))

    with caplog.at_level(logging.ERROR), pytest.raises(Challenge):
        asyncio.run(discord.Client.handle_captcha(client, Challenge()))

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "auto captcha solve failed: CaptchaSolveError: 2captcha" in logged
    assert "synthetic-solver-key-9876543210" not in logged
