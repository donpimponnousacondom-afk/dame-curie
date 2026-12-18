import asyncio
import logging
import traceback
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


def _captcha_required():
    return discord.CaptchaRequired(
        SimpleNamespace(status=400, reason="Bad Request"),
        {
            "captcha_key": ["captcha-required"],
            "captcha_sitekey": "site",
            "captcha_service": "hcaptcha",
        },
    )


def _challenge_after_solver_failure(failure):
    client = _client_with_handler(SimpleNamespace(solve=AsyncMock(side_effect=failure)))
    challenge = _captcha_required()
    with pytest.raises(discord.CaptchaRequired) as raised:
        asyncio.run(discord.Client.handle_captcha(client, challenge))
    assert raised.value is challenge
    return challenge


def _failure_with_key_in_url(key):
    failure = CaptchaSolveError(
        "2captcha: request failed: 302, message='Too many redirects', "
        f"url='https://2captcha.com/in.php?key={key}'"
    )
    failure.__cause__ = RuntimeError(
        f"redirect to https://2captcha.com/in.php?key={key}"
    )
    return failure


def test_a_failed_solver_is_the_redacted_cause_of_the_raised_challenge():
    failure = CaptchaSolveError("solver timed out after 120 s")

    challenge = _challenge_after_solver_failure(failure)

    assert isinstance(challenge.__cause__, CaptchaSolveError)
    assert challenge.__cause__ is not failure
    assert str(challenge.__cause__) == "CaptchaSolveError: solver timed out after 120 s"


def test_the_challenge_traceback_does_not_show_the_solver_key():
    register_secrets(["synthetic-solver-key-5555555555"])

    challenge = _challenge_after_solver_failure(
        _failure_with_key_in_url("synthetic-solver-key-5555555555")
    )

    text = "".join(traceback.format_exception(challenge))
    assert "CaptchaSolveError: CaptchaSolveError: 2captcha: request failed" in text
    assert "synthetic-solver-key-5555555555" not in text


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
    challenge = _challenge_after_solver_failure(
        CaptchaSolveError("solver timed out after 120 s")
    )
    message = SimpleNamespace(author=SimpleNamespace(id=1))

    result = asyncio.run(
        JoinServerTool(_join_bot(challenge)).execute(
            message, invite="https://discord.gg/target"
        )
    )

    assert result.startswith("Error joining Target: CAPTCHA REQUIRED")
    assert (
        "Auto-solver failed: CaptchaSolveError: solver timed out after 120 s" in result
    )


def test_join_server_redacts_the_solver_key_in_the_failure():
    register_secrets(["synthetic-solver-key-0123456789"])
    challenge = _challenge_after_solver_failure(
        _failure_with_key_in_url("synthetic-solver-key-0123456789")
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

    with caplog.at_level(logging.ERROR):
        _challenge_after_solver_failure(
            _failure_with_key_in_url("synthetic-solver-key-9876543210")
        )

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "auto captcha solve failed: CaptchaSolveError: 2captcha" in logged
    assert "synthetic-solver-key-9876543210" not in logged
