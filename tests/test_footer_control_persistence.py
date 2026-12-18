from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest

from bot import DameCurieBot
import response_observability as observability
from response_observability import update_footer_control
from utils import FileLock, FileLockTimeout, _atomic_json_write_sync


def control_bot(tmp_path):
    bot = SimpleNamespace(
        _control={
            "bot_enabled": True,
            "footer_enabled": True,
            "footer_format": "old",
            "base_personality": "derived external persona, never persist",
        },
        config=SimpleNamespace(DATA_DIR=str(tmp_path), DAME_CURIE_PROMPTS_DIR="external"),
        command_prefix="!",
        bot_name="Curie",
        _is_admin=lambda uid: True,
        _ai_concurrency=2,
        _sync_audio_input_flags=Mock(),
        _conversation_watch_enabled=lambda: True,
    )
    bot._load_control = MethodType(DameCurieBot._load_control, bot)
    return bot


@pytest.mark.parametrize(
    "original", ["broken json", "", "[]", "null", "false", '"text"']
)
def test_malformed_or_nonobject_control_is_never_overwritten(tmp_path, original):
    path = tmp_path / "bot_control.json"
    path.write_text(original, encoding="utf-8")
    with pytest.raises((ValueError, TypeError)):
        update_footer_control(path, "footer_enabled", False)
    assert path.read_text(encoding="utf-8") == original


def test_footer_update_cannot_bypass_api_sidecar_lock(tmp_path, monkeypatch):
    path = tmp_path / "bot_control.json"
    original = '{"bot_enabled":false}'
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(
        observability, "FileLock", lambda path: FileLock(path, timeout=0)
    )
    with FileLock(path):
        with pytest.raises(FileLockTimeout):
            update_footer_control(path, "footer_enabled", True)
        assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("key", "value"),
    [("short_turn_skip_enabled", "tru"), ("short_turn_skip_enabled", 1), ("short_turn_max_tokens", "eighty")],
)
def test_a_bad_short_turn_setting_is_kept_as_written_and_the_rest_loads(tmp_path, key, value):
    """parse_bool would turn "tru" into the default; the loader keeps the raw value.

    The gate then names the bad value to her every turn. The other settings
    load, and a later write of the control dict keeps the operator's text.
    """
    bot = control_bot(tmp_path)
    _atomic_json_write_sync(tmp_path / "bot_control.json", {key: value, "footer_format": "new"})

    bot._load_control(force=True)

    assert bot._control[key] == value
    assert bot._control["footer_format"] == "new"


def test_chat_control_migrates_character_limits_only_once(tmp_path: Path) -> None:
    """An old save keeps its units. An explicit token override wins after reload."""
    path = tmp_path / "bot_control.json"
    old = {"memory_context_budget": 96_000, "prompt_context_budget": 240_000, "short_turn_max_chars": 80}
    _atomic_json_write_sync(path, old)
    bot = control_bot(tmp_path)
    bot._load_control(force=True)
    assert not old.keys() & bot._control.keys()
    assert bot._control["memory_context_tokens"] == 24_000
    assert bot._control["prompt_context_tokens"] == 45_000
    assert bot._control["short_turn_max_tokens"] == 20
    saved = dict(bot._control)
    _atomic_json_write_sync(path, saved | {"prompt_context_budget": 96_000})
    bot._load_control(force=True)
    assert bot._control == saved


def test_legacy_numeric_strings_survive_footer_changes(tmp_path: Path) -> None:
    """Loading old controls must not change the units of unrelated settings on disk."""
    import json
    from context_tokens import memory_tokens, prompt_tokens

    path = tmp_path / "bot_control.json"
    old = {"memory_context_budget": "96000", "prompt_context_budget": " 240000 "}
    _atomic_json_write_sync(path, old)
    bot = control_bot(tmp_path)
    for enabled in (True, False):
        update_footer_control(path, "footer_enabled", enabled)
        bot._load_control(force=True)
        assert prompt_tokens(bot._control) == 45_000
        assert memory_tokens(bot._control) == 24_000
        assert json.loads(path.read_text()) == {**old, "footer_enabled": enabled}
    with pytest.raises(ValueError, match="prompt_context_tokens"):
        prompt_tokens({"prompt_context_tokens": "45000"})
