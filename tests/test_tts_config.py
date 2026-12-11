import asyncio

import pytest

from config import Config
from bot_tools import (
    _fish_reference_id,
    _tts_language_key,
    _tts_riva_voice_config,
)


def test_fish_reference_id_falls_back_to_hardcoded_default(monkeypatch):
    monkeypatch.delenv("TTS_FISH_REFERENCE_ID_TIKTOK", raising=False)
    monkeypatch.delenv("TTS_FISH_REFERENCE_ID_MOMMY", raising=False)
    monkeypatch.delenv("TTS_FISH_REFERENCE_ID_ESPANOL", raising=False)
    monkeypatch.delenv("TTS_FISH_REFERENCE_ID", raising=False)

    monkeypatch.setattr(Config, "TTS_FISH_REFERENCE_ID", "")
    with pytest.raises(ValueError, match="TTS_FISH_REFERENCE_ID"):
        _fish_reference_id("tiktok")
    assert _fish_reference_id(None) == ""


def test_tts_language_key_defaults_to_english():
    assert _tts_language_key() == "english"
    assert _tts_language_key(language="unknown") == "english"


def test_tts_spanish_riva_default_matches_available_nvidia_voice(monkeypatch):
    monkeypatch.setattr(Config, "TTS_RIVA_VOICE", "configured-spanish")
    monkeypatch.setattr(Config, "TTS_RIVA_LANGUAGE", "es-US")
    assert _tts_riva_voice_config("spanish") == ("configured-spanish", "es-US")
    with pytest.raises(ValueError, match="TTS_RIVA_LANGUAGE"):
        _tts_riva_voice_config("english")


def test_tts_english_riva_default_unchanged(monkeypatch):
    monkeypatch.setattr(Config, "TTS_RIVA_VOICE", "configured-english")
    monkeypatch.setattr(Config, "TTS_RIVA_LANGUAGE", "en-US")
    assert _tts_riva_voice_config("english") == ("configured-english", "en-US")


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308, 401])
def test_fish_tts_returns_none_on_api_error(monkeypatch, code):
    """A rejection remains visible instead of selecting another provider."""
    from bot_tools import _synthesize_fish_tts

    calls = []

    class FakeResponse:
        status = code

        async def read(self):
            return b""

        async def text(self):
            return "unauthorized"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def post(self, *args, **kwargs):
            calls.append((args, kwargs))
            assert kwargs["allow_redirects"] is False
            return FakeResponse()

    async def fake_get_session():
        return FakeSession()

    monkeypatch.setattr("bot_tools._get_shared_session", fake_get_session)

    async def run():
        with pytest.raises(RuntimeError, match=f"{code}.*unauthorized"):
            await _synthesize_fish_tts(
                "x", "/tmp/should_not_exist.mp3", api_key="synthetic-key",
                model="s2.1-pro-free", reference_id="configured-voice",
            )

    asyncio.run(run())
    assert len(calls) == 1
