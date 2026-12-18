import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import DameCurieBot
from bot_tools import JoinServerTool
from captcha_solver import CaptchaSolveError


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

    bot = SimpleNamespace(
        config=SimpleNamespace(
            CAPTCHA_SOLVER_SERVICE="capsolver", CAPTCHA_SOLVER_API_KEY="set"
        ),
        _is_admin=lambda _uid: True,
        fetch_invite=AsyncMock(return_value=FakeInvite()),
        get_guild=lambda _gid: None,
    )
    message = SimpleNamespace(author=SimpleNamespace(id=1))

    result = asyncio.run(
        JoinServerTool(bot).execute(message, invite="https://discord.gg/target")
    )

    assert "CAPTCHA REQUIRED to join Target" in result
    assert (
        "Auto-solver failed: CaptchaSolveError: solver timed out after 120 s" in result
    )
