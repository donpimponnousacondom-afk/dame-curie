"""Root, 13 December 2026: the first log line of a failure names the failed step and its cause."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot as bot_module
from bot import DameCurieBot
from error_reporting import bounded_notice, redact_sensitive_text
from providers import ProviderRequestError, ProviderResponseError
from scripts.log_console.append_events import AppendHistory, AppendParser
from scripts.log_console.append_render import heading
from scripts.log_console.controls import ConsoleState
from scripts.log_console.history import EventHistory
from test_foreground_observability import Message, foreground_bot, measured_call  # noqa: F401 - pytest fixtures, used by name
from test_log_console_render import add, screen
from test_provider_error_reporting import (  # noqa: F401 - pytest fixtures, used by name
    MESSAGES,
    Response,
    captured,
    incident_state,
    provider_for,
    retry_sleep,
    success,
)
from test_response_observability import Message as ToolMessage
from test_response_observability import fake_bot

SECRET_MESSAGE = "model not allowed for Authorization: Bearer sk-live-123"


def _messages(caplog, prefix):
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith(prefix)
    ]


@pytest.mark.parametrize(
    ("status", "body", "shown"),
    [
        (
            400,
            '{"error":{"message":"%s","type":"invalid_request_error"}}'
            % SECRET_MESSAGE,
            redact_sensitive_text(SECRET_MESSAGE),
        ),
        (400, '{"error":"quota is not set"}', "quota is not set"),
        (
            400,
            "upstream gateway\nrefused the request",
            "upstream gateway refused the request",
        ),
        (400, '{"detail":"no error field"}', '{"detail":"no error field"}'),
        (400, "", "the response body is empty"),
        (400, "[" * 100_000, bounded_notice("[" * 100_000)),
        (
            422,
            '{"error":{"message":"  ","code":422}}',
            '{"error":{"message":" ","code":422}}',
        ),
        (400, '{"error":{"message":"bad \\ud800 char"}}', "bad \\ud800 char"),
    ],
    ids=[
        "json-message",
        "json-string",
        "plain-text",
        "json-without-error",
        "empty",
        "too-deep-for-json",
        "blank-json-message",
        "lone-surrogate",
    ],
)
def test_a_rejected_request_logs_the_provider_message_first(
    captured, retry_sleep, caplog, status, body, shown
):
    provider = provider_for([Response(body.encode(), status)], retry_attempts=1)
    with caplog.at_level(logging.WARNING), pytest.raises(ProviderRequestError):
        asyncio.run(provider.generate_response(MESSAGES))
    lines = _messages(caplog, "Provider HTTP ")
    assert len(lines) == 1
    assert lines[0].startswith(f"Provider HTTP {status} failed: {shown}. Endpoint ")
    lines[0].encode("utf-8")
    assert lines[0].endswith(f" body_chars={len(body)}")
    assert "sk-live-123" not in caplog.text
    assert "Provider timing status" not in caplog.text


def test_a_retried_status_logs_its_heading_before_the_retry(
    captured, retry_sleep, caplog
):
    provider = provider_for(
        [Response(b'{"error":{"message":"overloaded"}}', 503), success()],
        retry_attempts=2,
    )
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(provider.generate_response(MESSAGES)) == "ok"
    lines = _messages(caplog, "Provider HTTP ")
    assert len(lines) == 1
    assert lines[0].startswith("Provider HTTP 503 failed: overloaded. Endpoint ")
    order = [record.getMessage() for record in caplog.records]
    retry = next(index for index, text in enumerate(order) if "retrying in" in text)
    assert order.index(lines[0]) < retry


def test_a_bad_response_logs_its_cause_first(captured, caplog):
    provider = provider_for(
        [
            Response(
                chunks=[b"data: unterminated private tail"],
                headers={"Content-Type": "text/event-stream"},
            ),
        ],
        retry_attempts=1,
    )
    with caplog.at_level(logging.WARNING), pytest.raises(ProviderResponseError):
        asyncio.run(provider.generate_response(MESSAGES))
    lines = _messages(caplog, "Provider response failed: ")
    assert len(lines) == 1
    assert lines[0].startswith(
        "Provider response failed: ProviderResponseError: Provider stream has an unterminated tail"
    )
    assert " Endpoint " in lines[0] and lines[0].endswith(
        " format=sse content_type=text/event-stream"
    )


def test_a_foreground_failure_logs_its_cause_first(foreground_bot, caplog):
    def fail(*args, **kwargs):
        raise RuntimeError("upstream rejected") from OSError("socket closed")

    foreground_bot._generate_response = AsyncMock(side_effect=fail)
    with caplog.at_level(logging.ERROR):
        asyncio.run(DameCurieBot._handle_message(foreground_bot, Message()))
    lines = _messages(caplog, "Foreground turn failed: ")
    assert len(lines) == 1
    first, traceback_text = lines[0].split("\n", 1)
    assert first == (
        "Foreground turn failed: RuntimeError: upstream rejected <- caused by OSError: socket closed. Channel 100."
    )
    assert "Traceback (most recent call last)" in traceback_text


def test_a_failed_prompt_build_logs_its_cause_first(foreground_bot, caplog):
    foreground_bot._build_messages = AsyncMock(side_effect=KeyError("channel_history"))
    with caplog.at_level(logging.ERROR):
        asyncio.run(DameCurieBot._handle_message(foreground_bot, Message()))
    lines = _messages(caplog, "Prompt build failed: ")
    assert len(lines) == 1
    first, traceback_text = lines[0].split("\n", 1)
    assert first == "Prompt build failed: KeyError: 'channel_history'. Channel 100."
    assert traceback_text.startswith("Traceback (most recent call last)")


def test_a_tool_error_heading_names_the_chain_in_both_viewers(monkeypatch, caplog):
    monkeypatch.setattr(bot_module, "record_explanation", AsyncMock())

    async def broken(message, **params):
        raise RuntimeError("tool broke") from TimeoutError()

    bot = fake_bot(
        tools={"boom": SimpleNamespace(execute=broken)},
        _tool_breaker=SimpleNamespace(
            is_open=lambda name: False, record_failure=lambda name: None
        ),
        _render_custom_emojis=lambda text, guild: text,
    )
    with caplog.at_level(logging.ERROR):
        result = asyncio.run(
            DameCurieBot._execute_tool_by_name(
                bot,
                ToolMessage(),
                "boom",
                {},
                disabled=set(),
                compatible={"boom"},
            )
        )
    first = "Tool execution error for boom: RuntimeError: tool broke <- caused by TimeoutError (no message)"
    assert (
        result
        == "Tool boom: Error - RuntimeError: tool broke <- caused by TimeoutError (no message)"
    )
    lines = _messages(caplog, "Tool execution error for boom: ")
    assert len(lines) == 1 and lines[0].split("\n", 1)[0] == first
    # The interactive viewer keeps the tool scope and shows the heading.
    history = EventHistory()
    entry = add(history, first, logger="__main__", level="ERROR")
    assert entry.first.scope == "tool"
    assert first in screen(history, ConsoleState(folded=False), width=400)
    # The Screen viewer shows the same heading.
    event = AppendParser().record(
        f"bot-1 | 2026-12-13 10:22:49,123 - __main__ - ERROR - {first}\n"
    )
    record = AppendHistory().append(event)
    assert first in heading(record, "live", color=False, width=400)


def test_a_large_error_keeps_the_heading_short(foreground_bot, caplog):
    text = "\n".join(f"line {index} " + "y" * 4090 for index in range(25))
    foreground_bot._generate_response = AsyncMock(side_effect=RuntimeError(text))
    with caplog.at_level(logging.ERROR):
        asyncio.run(DameCurieBot._handle_message(foreground_bot, Message()))
    lines = _messages(caplog, "Foreground turn failed: ")
    assert len(lines) == 1
    first, traceback_text = lines[0].split("\n", 1)
    # The Screen viewer refuses a line over 64 KiB. The traceback keeps the full text.
    assert len(first.encode("utf-8")) < 1024
    assert first.startswith("Foreground turn failed: RuntimeError: line 0 ")
    assert " characters omitted ...] " in first
    assert first.endswith("y" * 300 + ". Channel 100.")
    assert text in traceback_text
