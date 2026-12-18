import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import DameCurieBot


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
