import asyncio
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest

from bot import DameCurieBot
from control_defaults import DEFAULT_CONTROL
from providers import OpenAICompatibleProvider
from response_observability import harness_block


class Channel:
    id = 23

    def __init__(self):
        self.sent = []

    async def send(self, content, **kwargs):
        assert len(content) <= 2000
        self.sent.append(content)


def reasoning_bot(tmp_path, *, admin=True, direct=False):
    bot = SimpleNamespace(
        _control=dict(DEFAULT_CONTROL), _control_mtime=-1,
        config=SimpleNamespace(DATA_DIR=str(tmp_path), DAME_CURIE_PROMPTS_DIR="external"),
        command_prefix="!", _is_admin=lambda uid: admin, _ai_concurrency=2,
        _sync_audio_input_flags=Mock(),
        _conversation_watch_enabled=lambda: True,
    )
    bot._load_control = MethodType(DameCurieBot._load_control, bot)
    bot._handle_reasoning_command = MethodType(DameCurieBot._handle_reasoning_command, bot)
    bot.ai_provider = OpenAICompatibleProvider(
        "https://api.deepseek.com/v1" if direct else "https://openrouter.ai/api/v1",
        "deepseek-flash" if direct else "deepseek/deepseek-v4.1-flash", 64000, 0.6,
        extra_body={"provider": {"only": ["deepseek"]}, "reasoning": {"effort": 37}},
    )
    return bot


def command(bot, content):
    message = SimpleNamespace(content=content, channel=Channel(), author=SimpleNamespace(id=7), guild=None)
    asyncio.run(DameCurieBot._handle_command(bot, message))
    return "\n".join(message.channel.sent)


@pytest.mark.parametrize("setting", ["reasoning low", "reasoning off", "effort 50", "effort 75", "effort 100", "effort 1"])
def test_nonadmins_cannot_change_settings(tmp_path, setting):
    bot = reasoning_bot(tmp_path, admin=False)
    assert command(bot, "!" + setting) == harness_block("not authorized")
    assert not (tmp_path / "bot_control.json").exists()


@pytest.mark.parametrize("name", ["reasoning", "effort"])
def test_disabled_commands_remain_disabled(tmp_path, name):
    bot = reasoning_bot(tmp_path)
    bot._control["disabled_commands"] = [name]
    assert command(bot, f"!{name} 50") == ""
    assert not (tmp_path / "bot_control.json").exists()


def test_help_lists_configured_prefix_and_numeric_openrouter_control(tmp_path):
    text = command(reasoning_bot(tmp_path), "!help")
    assert "`!reasoning` / `!effort`" in text
    assert "provider configuration guidance" in text
    assert "exact numeric effort on OpenRouter" not in text


def test_missing_file_persists_no_derived_defaults(tmp_path):
    assert "No setting changed" in command(reasoning_bot(tmp_path / "new"), "!reasoning max")
    assert not (tmp_path / "new").exists()
