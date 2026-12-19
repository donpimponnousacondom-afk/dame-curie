"""Auxiliary profiles preserve declared main request options without hidden routes."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import job_routing
from bot import DameCurieBot


class _FakeProvider:
    """Stand-in for OpenAICompatibleProvider; records close() and init()."""

    def __init__(self, name="main"):
        self.name = name
        self.available = True
        self.closed = False
        self.inited = 0

    async def initialize(self):
        self.inited += 1

    async def close(self):
        self.closed = True


def _make_bot(monkeypatch, *, control=None, aux_env=None, auto_env=None):
    """Build only the bot surface needed for configured-profile resolution."""
    cfg = {
        "AUX_BASE_URL": (aux_env or {}).get("base_url", ""),
        "AUX_API_KEY": (aux_env or {}).get("api_key"),
        "AUX_MODEL": (aux_env or {}).get("model", ""),
        "AUTONOMY_BASE_URL": (auto_env or {}).get("base_url", ""),
        "AUTONOMY_API_KEY": (auto_env or {}).get("api_key"),
        "AUTONOMY_MODEL": (auto_env or {}).get("model", ""),
        "OPENAI_BASE_URL": "https://main.example/v1",
        "OPENAI_API_KEY": "synthetic-main-key",
        "OPENAI_MODEL": "main-model",
        "OPENAI_MAX_TOKENS": 64000,
        "OPENAI_TEMPERATURE": 0.6,
        "OPENAI_TOP_P": 0.95,
        "OPENAI_TOP_K": 20,
        "OPENAI_EXTRA_BODY": {"reasoning": {"effort": 37}, "provider": {"only": ["chosen"], "allow_fallbacks": False}},
        "OPENAI_EXTRA_HEADERS": {"X-Profile": "main"},
        "OPENAI_RETRY_ATTEMPTS": 1,
        "OPENAI_EMPTY_RESPONSE_RETRIES": None,
        "ENABLE_AUDIO_INPUT": False,
    }
    inst = DameCurieBot.__new__(DameCurieBot)
    inst.config = SimpleNamespace(**cfg)
    inst._control = control or {}
    inst.ai_provider = _FakeProvider("main")
    inst.autonomy_provider = None
    inst._autonomy_provider_sig = ""
    inst.aux_provider = None
    inst._aux_provider_sig = ""
    inst._tracked = []

    def _track(task):
        inst._tracked.append(task)

    inst._track_task = _track
    built = []

    class _FakeOpenAICompatible:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.available = True
            self.closed = False
            built.append(self)

        async def initialize(self):
            self.inited = True

        async def close(self):
            self.closed = True

    monkeypatch.setattr(job_routing, "OpenAICompatibleProvider", _FakeOpenAICompatible)
    inst._built = built
    return inst


def test_aux_model_env_fallback(monkeypatch):
    bot = _make_bot(monkeypatch, auto_env={"model": "auto-env"})
    assert asyncio.run(bot._get_aux_provider()) is bot.ai_provider
    assert asyncio.run(bot._get_autonomy_provider()).kwargs["model"] == "auto-env"
    bot.config.AUX_MODEL = "aux-env"
    assert asyncio.run(bot._get_aux_provider()).kwargs["model"] == "aux-env"


def test_get_aux_provider_retires_prior_on_config_churn(monkeypatch):
    bot = _make_bot(monkeypatch, aux_env={"model": "aux-m"})
    first = asyncio.run(bot._get_aux_provider())
    bot.config.AUX_MODEL = "aux-m2"
    asyncio.run(bot._get_aux_provider())
    assert len(bot._built) == 2
    assert bot._retired_providers == [first]
    assert first.closed is False
    assert bot._tracked == []


@pytest.mark.parametrize("profile", ["aux", "autonomy"])
@pytest.mark.parametrize("raises", [False, True])
def test_get_aux_provider_falls_back_to_main_when_unavailable(monkeypatch, profile, raises):
    bot = _make_bot(monkeypatch, aux_env={"model": "aux-m"}, auto_env={"model": "auto-m"})
    getter = getattr(bot, f"_get_{profile}_provider")
    provider = asyncio.run(getter())
    provider.available = False
    provider.initialize = AsyncMock(side_effect=RuntimeError("init failed") if raises else None)
    with pytest.raises(RuntimeError, match="init failed" if raises else "unavailable"):
        asyncio.run(getter())
    provider.initialize.assert_awaited_once()
    assert getattr(bot, f"{profile}_provider") is provider
    assert provider is not bot.ai_provider


def test_audio_uses_each_resolved_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Role-specific providers can differ from the main model at creation and at reload."""
    bot = _make_bot(
        monkeypatch, control={"process_audio": True, "audio_input_disabled_models": ["main-model"]},
        aux_env={"model": "main-model-audio"}, auto_env={"base_url": "https://main.example/v1"},
    )
    aux = asyncio.run(bot._get_aux_provider())
    auto = asyncio.run(bot._get_autonomy_provider())
    assert aux.kwargs["enable_audio_input"] is True
    assert auto.kwargs["enable_audio_input"] is False
    bot.ai_provider.model = "main-model"
    auto.model = auto.kwargs["model"]
    aux.model = aux.kwargs["model"]
    bot._control["audio_input_disabled_models"] = ["main-model-audio"]
    bot._sync_audio_input_flags()
    assert bot.ai_provider.enable_audio_input is True
    assert auto.enable_audio_input is True
    assert aux.enable_audio_input is False
