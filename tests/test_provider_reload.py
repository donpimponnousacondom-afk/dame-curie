"""Provider reload staging: dotenv resolution, idle gating, atomic swap, retirement.

Driven through the real ``provider_reload`` functions, the real ``DameCurieBot``
factory bound to a synthetic bot, and the ``FakeSession`` transport from
``tests/test_providers.py``. No network, no private file: every environment is
either an explicit mapping or a file under ``tmp_path``.
"""

import asyncio
import json
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest

from bot import DameCurieBot
from config import Config
from jobs import BackgroundJobManager
from message_pipeline import ReplyQueue
from provider_reload import (
    ProviderReload,
    apply_provider_reload,
    close_retired_providers,
    provider_round,
    providers_idle,
)
from provider_settings import parse_provider_settings
from providers import OpenAICompatibleProvider, ProviderRequestError
from test_providers import FakeErrorResponse, FakeResponse, FakeSequenceSession, FakeSession

_BASE_ENV = {
    "OPENAI_BASE_URL": "https://primary.example.test/v1",
    "OPENAI_MODEL": "primary-model",
    "OPENAI_API_KEY": "synthetic-primary-key",
}
_SECRET_MARKER = "synthetic-secret-marker"


# --- helpers --------------------------------------------------------------


def _settings(**overrides):
    """Baseline provider settings exactly as the parser produces them."""
    return parse_provider_settings({**_BASE_ENV, **overrides})


def _env_text(**pairs):
    """Render a dotenv body for the given keys."""
    return "".join(f"{key}={value}\n" for key, value in pairs.items())


def _baseline_text(**overrides):
    """Render the baseline environment as a dotenv body, with overrides applied."""
    return _env_text(**{**_BASE_ENV, **overrides})


def _run(coro):
    """Run one coroutine to completion on a private loop."""
    return asyncio.run(coro)


def _attach_transport(provider, response=None):
    """Give a provider an offline transport and skip the /models probe."""
    provider.available = True
    provider._session = FakeSession(response or FakeResponse())
    return provider


class _CloseableSession(FakeSession):
    """FakeSession plus the async close() that provider.close() awaits."""

    async def close(self):
        self.closed = True


class _Retiree:
    """Transport double for retirement bookkeeping."""

    def __init__(self, *, active: int = 0, cancel_on_close: bool = False):
        self.active_requests = active
        self.cancel_on_close = cancel_on_close
        self.closed = False

    async def close(self):
        if self.cancel_on_close:
            raise asyncio.CancelledError
        self.closed = True


class _JobStub:
    """Stands in for BackgroundJobManager; only the idle gate reads it."""

    def __init__(self, active: int = 0):
        self._active = active
        self._tasks: dict[str, object] = {}

    def active_count(self):
        return self._active


class _QueueStub:
    """Records the exclusion the idle gate forwards to the reply queue."""

    def __init__(self, *, active: bool = False):
        self._active = active
        self.exclusions = []

    def any_active(self, *, excluding=None):
        self.exclusions.append(excluding)
        return self._active


class _RacingPath:
    """A file that changes between the pre-read and post-read stat calls."""

    def __init__(self, text):
        self.text = text
        self.stats = 0

    def stat(self):
        self.stats += 1
        return SimpleNamespace(
            st_ino=1,
            st_mtime_ns=self.stats,
            st_ctime_ns=0,
            st_size=len(self.text),
        )

    def read_text(self, encoding="utf-8"):
        return self.text


def _make_bot(tmp_path, *, text=None, inherited=None, settings=None):
    """Build a synthetic DameCurieBot wired to the real factory and reload seams."""
    settings = dict(settings or _settings())
    bot = DameCurieBot.__new__(DameCurieBot)
    bot._control = {}
    config = Config()
    vars(config).update(settings)
    bot.config = config
    bot._ai_slots = SimpleNamespace(stats=lambda: {"active": 0, "waiting": 0})
    bot._active_requests = {}
    bot._vc_active_tasks = {}
    bot._context_tasks = set()
    bot._inflight_context = {}
    bot._replying_channels = set()
    bot._reply_queue = ReplyQueue()
    bot.bg_jobs = _JobStub()
    bot._rem_running = False
    bot.autonomy_engine = SimpleNamespace(_tick_in_flight=False)
    bot.autonomy_provider = None
    bot.aux_provider = None
    bot._autonomy_provider_sig = ""
    bot._aux_provider_sig = ""
    bot._retired_providers = []
    bot._provider_rounds_active = 0
    path = tmp_path / "bot.env"
    path.write_text(text if text is not None else _baseline_text(), encoding="utf-8")
    bot._provider_reload = ProviderReload(path, inherited or {}, settings)
    bot._create_main_provider = MethodType(DameCurieBot._create_main_provider, bot)
    bot.ai_slot_stats = MethodType(DameCurieBot.ai_slot_stats, bot)
    bot.ai_provider = _attach_transport(bot._create_main_provider(bot.config))
    return bot


def _reload(tmp_path, *, text=None, inherited=None, settings=None):
    """Build a ProviderReload over a synthetic dotenv file."""
    settings = dict(settings or _settings())
    path = tmp_path / "bot.env"
    path.write_text(text if text is not None else _baseline_text(), encoding="utf-8")
    return ProviderReload(path, inherited or {}, settings)


# --- dotenv resolution ----------------------------------------------------


# --- staging --------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        _baseline_text(OPENAI_EXTRA_BODY='{"broken": '),
        _baseline_text(OPENAI_EXTRA_BODY='{"n": NaN}'),
        _baseline_text(OPENAI_EXTRA_HEADERS='{"X-Retries": 3}'),
        _baseline_text(OPENAI_BASE_URL="not-a-url"),
        _baseline_text(
            OPENAI_BASE_URL="https://primary.example.test:synthetic-secret-port/v1"
        ),
        _baseline_text(OPENAI_BASE_URL="https://primary.example.test:99999/v1"),
        _baseline_text(OPENAI_TEMPERATURE="nan"),
        "'unterminated\n",
    ],
)
def test_poll_rejects_an_unusable_file_and_keeps_the_applied_generation(tmp_path, text):
    reload = _reload(tmp_path, text=text)
    assert reload.poll() is None
    assert reload.status == "rejected"
    assert reload.generation == 1
    assert reload.applied == _settings()
    assert reload.pending is None


def test_poll_reports_editing_when_the_file_changes_during_the_read(tmp_path):
    reload = _reload(tmp_path)
    reload.path = _RacingPath(_baseline_text(OPENAI_MODEL="edited-model"))
    assert reload.poll() is None
    assert reload.status == "editing"
    assert reload.pending is None
    assert reload.generation == 1


def test_describe_exposes_only_the_generation_and_status(tmp_path):
    reload = _reload(
        tmp_path,
        text=_baseline_text(
            OPENAI_API_KEY=_SECRET_MARKER, OPENAI_MODEL="edited-model"
        ),
    )
    reload.poll()
    text = reload.describe()
    assert "generation: 1" in text
    assert "pending idle" in text
    assert _SECRET_MARKER not in text
    assert "edited-model" not in text


# --- idle gating ----------------------------------------------------------


def _inflight_context(bot, task):
    bot._inflight_context["message"] = {}


def _rem_running(bot, task):
    bot._rem_running = True


def test_idle_when_everything_is_quiet(tmp_path):
    assert providers_idle(_make_bot(tmp_path)) is True


# --- applying -------------------------------------------------------------


def test_apply_keeps_the_active_configuration_when_construction_fails(
    tmp_path, monkeypatch
):
    bot = _make_bot(tmp_path, text=_baseline_text(OPENAI_MODEL="edited-model"))
    config, provider = bot.config, bot.ai_provider

    def refuse(candidate):
        raise ValueError("OPENAI_MODEL")

    monkeypatch.setattr(bot, "_create_main_provider", refuse)
    assert apply_provider_reload(bot) is False
    assert bot.config is config
    assert bot.config.OPENAI_MODEL == "primary-model"
    assert bot.ai_provider is provider
    assert bot._provider_reload.generation == 1
    assert bot._provider_reload.status == "rejected"
    assert bot._provider_reload.pending is None


def test_apply_forwards_the_exclusion_to_the_idle_check(tmp_path):
    bot = _make_bot(tmp_path, text=_baseline_text(OPENAI_MODEL="edited-model"))
    queue = _QueueStub(active=False)
    bot._reply_queue = queue
    sentinel = object()
    assert apply_provider_reload(bot, excluding=sentinel) is True
    assert queue.exclusions == [sentinel]


# --- requests across the swap --------------------------------------------


# --- retirement -----------------------------------------------------------


def test_a_real_retired_transport_is_closed_and_untracked(tmp_path):
    async def scenario():
        bot = _make_bot(tmp_path)
        provider = OpenAICompatibleProvider(
            "https://retired.example.test/v1", "retired-model", 8192, 0.6
        )
        provider.available = True
        provider._session = _CloseableSession()
        bot._retired_providers.append(provider)
        await close_retired_providers(bot)
        return bot, provider

    bot, provider = _run(scenario())
    assert provider._session.closed is True
    assert bot._retired_providers == []


def test_close_retired_tolerates_a_bot_without_retired_transports(tmp_path):
    async def scenario():
        bot = _make_bot(tmp_path)
        del bot._retired_providers
        await close_retired_providers(bot)

    _run(scenario())


# --- activity tracking ----------------------------------------------------


# --- whole-round tracking -------------------------------------------------


# --- retirement registry --------------------------------------------------


def test_close_retired_shutdown_forces_close_during_an_open_round(tmp_path):
    async def scenario():
        bot = _make_bot(tmp_path)
        retiree = _Retiree()
        bot._retired_providers.append(retiree)
        async with provider_round(bot):
            await close_retired_providers(bot, shutdown=True)
        return retiree.closed, list(bot._retired_providers)

    closed, remaining = _run(scenario())
    assert closed is True
    assert remaining == []


# --- role client lifecycle ------------------------------------------------


# --- job worker visibility ------------------------------------------------


def test_job_manager_close_cancels_and_gathers_workers(tmp_path):
    async def scenario():
        manager = BackgroundJobManager(str(tmp_path / "background_jobs.json"))
        started = asyncio.Event()
        finished = []

        async def worker():
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                finished.append("cancelled")
                raise

        task = asyncio.ensure_future(worker())
        manager.track_task("job", task)
        await started.wait()
        await manager.close()
        return finished, task.done(), sorted(manager._tasks)

    finished, done, remaining = _run(scenario())
    assert finished == ["cancelled"]
    assert done is True
    assert remaining == []


def test_audio_follows_the_exact_model_on_reload_and_on_the_wire(tmp_path: Path) -> None:
    """Changing providers must not retain the last model's media capabilities."""
    routing = {"provider": {"only": ["chosen"], "allow_fallbacks": False}, "reasoning": {"effort": "high"}}
    options = {"OPENAI_EXTRA_BODY": json.dumps(routing), "OPENAI_MAX_TOKENS": "128"}
    bot = _make_bot(tmp_path, text=_baseline_text(**options), settings=_settings(**options))
    bot.config.DATA_DIR = tmp_path
    bot._ai_concurrency = 2
    controls = tmp_path / "bot_control.json"
    controls.write_text(json.dumps({"process_audio": True, "audio_input_disabled_models": ["primary-model"]}))
    bot._load_control(force=True)
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    for model, enabled in (("primary-model", False), ("primary-model-audio", True), ("primary-model", False)):
        if model != bot.ai_provider.model:
            (tmp_path / "bot.env").write_text(_baseline_text(OPENAI_MODEL=model, **options))
            assert apply_provider_reload(bot)
        provider = _attach_transport(bot.ai_provider)
        assert provider.enable_audio_input is enabled
        _run(provider.generate_chat_completion(
            [{"role": "user", "content": "What arrived?"}],
            media=[
                {"b64": png, "mime_type": "image/png"},
                {"b64": "QUJD", "mime_type": "audio/mpeg"},
                {"b64": "REVG", "mime_type": "audio/wav", "source": "tool"},
            ],
        ))
        parts = [
            {"type": "text", "text": "What arrived?"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
        ]
        if enabled:
            parts.append({"type": "input_audio", "input_audio": {"data": "QUJD", "format": "mp3"}})
        messages = [{"role": "user", "content": parts}]
        if enabled:
            messages.append({"role": "user", "content": [
                {"type": "text", "text": (
                    "Media returned by your tool calls in this turn, oldest first. "
                    "It stays attached until the turn ends."
                )},
                {"type": "input_audio", "input_audio": {"data": "REVG", "format": "wav"}},
            ]})
        assert provider._session.payloads == [{
            "model": model, "messages": messages, "max_tokens": 128, **routing,
        }]


def test_controls_can_restore_audio_or_disable_a_pending_recording(tmp_path: Path) -> None:
    """A download can finish after a control reload without a provider swap."""
    bot = _make_bot(tmp_path)
    bot.config.DATA_DIR = tmp_path
    bot._ai_concurrency = 2
    controls = tmp_path / "bot_control.json"
    controls.write_text('{"process_audio": true, "audio_input_disabled_models": ["primary-model"]}')
    bot._load_control(force=True)
    assert bot.ai_provider.enable_audio_input is False
    controls.write_text('{"process_audio": true, "audio_input_disabled_models": []}')
    bot._load_control(force=True)
    assert bot.ai_provider.enable_audio_input is True
    pending = [{"mime_type": "audio/ogg", "b64": "QUJD"}]
    assert bot._current_binary_media(pending) == pending
    controls.write_text('{"process_audio": false}')
    bot._load_control(force=True)
    assert bot.ai_provider.enable_audio_input is False
    assert bot._current_binary_media(pending) == []


@pytest.mark.parametrize("invalid", ["primary-model", [""], [" bad "], [1], None])
def test_bad_audio_exceptions_reject_the_control_reload(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, invalid: object,
) -> None:
    """Invalid controls cannot change other settings or enable a previously disabled input."""
    bot = _make_bot(tmp_path)
    bot.config.DATA_DIR = tmp_path
    bot._ai_concurrency = 2
    bot._control = {"process_audio": False}
    bot._sync_audio_input_flags()
    (tmp_path / "bot_control.json").write_text(json.dumps({
        "process_audio": True, "audio_input_disabled_models": invalid,
    }))
    bot._control_mtime = 0
    bot._load_control()
    assert "audio_input_disabled_models" in caplog.text
    assert bot._control == {"process_audio": False}
    assert bot.ai_provider.enable_audio_input is False
    assert bot._audio_control_error == "audio_input_disabled_models must be a list of exact model IDs"
    (tmp_path / "bot_control.json").write_text('{"process_audio": true}')
    bot._load_control()
    assert bot._audio_control_error is None
    assert bot.ai_provider.enable_audio_input is True


def test_invalid_audio_list_stops_startup_before_channel_restrictions_can_be_lost(tmp_path: Path) -> None:
    """Startup has no previous control file to fall back on."""
    bot = _make_bot(tmp_path)
    bot.config.DATA_DIR = tmp_path
    bot._ai_concurrency = 2
    (tmp_path / "bot_control.json").write_text(json.dumps({
        "process_audio": False, "allowed_channels": ["23"], "disabled_tools": ["shell"],
        "audio_input_disabled_models": "primary-model",
    }))
    with pytest.raises(ValueError, match="audio_input_disabled_models must be a list of exact model IDs"):
        bot._load_control(force=True)


def test_unknown_model_keeps_audio_after_a_provider_rejection(tmp_path: Path) -> None:
    """Only operator settings can remove audio from the next request."""
    bot = _make_bot(tmp_path)
    bot.config.DATA_DIR = tmp_path
    bot._ai_concurrency = 2
    (tmp_path / "bot_control.json").write_text('{"audio_input_disabled_models":["other/model"]}')
    bot._load_control(force=True)
    (tmp_path / "bot.env").write_text(_baseline_text(OPENAI_MODEL="unknown/model"))
    assert apply_provider_reload(bot)
    provider = _attach_transport(bot.ai_provider)
    session = FakeSequenceSession([
        FakeErrorResponse(400, '{"error":{"message":"unsupported input_audio"}}'), FakeResponse(),
    ])
    provider._session = session
    messages = [{"role": "user", "content": "Listen."}]
    recording = [{"b64": "QUJD", "mime_type": "audio/ogg"}]
    with pytest.raises(ProviderRequestError, match="unsupported input_audio"):
        _run(provider.generate_chat_completion(messages, media=recording))
    assert len(session.payloads) == 1
    _run(provider.generate_chat_completion(messages, media=recording))
    assert session.payloads == [{
        "model": "unknown/model",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "Listen."},
            {"type": "input_audio", "input_audio": {"data": "QUJD", "format": "ogg"}},
        ]}],
    }] * 2


def test_audio_switch_changes_between_http_attempts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A control edit during backoff governs the next upload, including a soundtrack from a tool."""
    routing = {"provider": {"only": ["chosen"], "allow_fallbacks": False}, "reasoning": {"effort": "high"}}
    bot = _make_bot(tmp_path, settings=_settings(OPENAI_EXTRA_BODY=json.dumps(routing)))
    bot.config.DATA_DIR = tmp_path
    bot._ai_concurrency = 2
    controls = tmp_path / "bot_control.json"
    controls.write_text('{"process_audio": true}')
    bot._load_control(force=True)
    provider = _attach_transport(bot.ai_provider)
    provider._session = FakeSequenceSession([FakeErrorResponse(503, "busy"), FakeErrorResponse(503, "busy"), FakeResponse()])

    async def reload_while_waiting(delay: float) -> None:
        """Both changes happen after a response and before the next request."""
        assert delay > 0
        disabled = ["primary-model"] if len(provider._session.payloads) == 1 else []
        controls.write_text(json.dumps({"process_audio": True, "audio_input_disabled_models": disabled}))
        bot._load_control(force=True)

    monkeypatch.setattr("providers.asyncio.sleep", reload_while_waiting)
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    messages = [{"role": "user", "content": "Audio attached for this turn: text supplied by a user."}]
    media = [
        {"b64": "QUJD", "mime_type": "audio/ogg"},
        {"b64": png, "mime_type": "image/png"},
        {"b64": "REVG", "mime_type": "audio/wav", "source": "tool"},
    ]
    _run(provider.generate_chat_completion(messages, media=media))
    first, blocked, restored = provider._session.payloads
    assert first == restored
    assert first["messages"][0]["content"][1]["input_audio"] == {"data": "QUJD", "format": "ogg"}
    assert first["messages"][1]["content"][1]["input_audio"] == {"data": "REVG", "format": "wav"}
    assert blocked == {
        "model": "primary-model", **routing,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": messages[0]["content"]},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
        ]}],
    }
