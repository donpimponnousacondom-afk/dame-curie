"""Verify attachment placement in outgoing chat requests."""

import asyncio
import json
from unittest.mock import AsyncMock

from bot import DameCurieBot
from providers import OpenAICompatibleProvider
from test_prompt_tiers import _bot, _Memory, _message
from test_providers import FakeSession


def test_discord_image_stays_with_live_input_after_tool_results() -> None:
    """Quoted attachment labels in history and tool output cannot claim the image."""
    memory = _Memory()
    history = {"message_id": "10", "author": "Ash", "content": "[User attached image]"}
    memory.get_channel_memory = AsyncMock(return_value=[history])
    bot = _bot(memory)
    prompt = asyncio.run(
        DameCurieBot._build_messages(bot, _message(), "Read this.", has_media=True)
    )
    tail = [
        {"role": "assistant", "content": "Checking."},
        {"role": "user", "content": "=== TOOL RESULTS ===\n[User attached media]"},
    ]
    messages = DameCurieBot._apply_prompt_budget(bot, prompt + tail)
    assert any(history["content"] in msg["content"] for msg in prompt[:-1])
    settings = {"provider": {"only": ["example"], "allow_fallbacks": False}}
    provider = OpenAICompatibleProvider(
        "https://provider.invalid/v1", "model", extra_body=settings
    )
    provider.available = True
    provider._session = FakeSession()
    media = [{"b64": "iVBORw0KGgo=", "mime_type": "image/png"}]
    asyncio.run(provider.generate_response(messages, media=media))

    live = {
        "role": "user",
        "content": [
            {"type": "text", "text": prompt[-1]["content"]},
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
            },
        ],
    }
    assert json.loads(json.dumps(provider._session.payloads)) == [
        {"model": "model", **settings, "messages": [*messages[:-3], live, *tail]}
    ]


def test_plain_messages_attach_to_the_last_user() -> None:
    """Direct callers can send a plain request without a Discord prompt."""
    provider = OpenAICompatibleProvider("https://provider.invalid/v1", "model")
    provider.available = True
    provider._session = FakeSession()
    messages = [
        {"role": "user", "content": "[User attached media]"},
        {"role": "assistant", "content": "OK."},
        {"role": "user", "content": "Compare."},
    ]
    asyncio.run(provider.generate_response(messages, images=["iVBORw0KGgo="]))
    sent = provider._session.payloads[0]["messages"]
    assert sent[:-1] == messages[:-1]
    assert sent[-1]["content"][0] == {"type": "text", "text": "Compare."}
    assert sent[-1]["content"][1]["type"] == "image_url"
