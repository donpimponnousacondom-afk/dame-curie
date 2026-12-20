"""Configuration management for Dame Curie Bot.

Design note - optional features
-------------------------------
Dame Curie only *requires* three things: a Discord token, the Chrome identity
(``DISCORD_CLIENT_PLATFORM`` and ``DISCORD_CLIENT_CHROME_VERSION``) and an
OpenAI-compatible model endpoint. Everything else (voice, YouTube, web search, TTS,
video frames, RAG embeddings) is optional and gated behind an ``ENABLE_*``
switch.

Those switches are tri-state:

    true   -> force on  (you promise the dependency is installed)
    false  -> force off (never register the tool / import the dep)
    auto   -> DEFAULT. Turn the feature on only if its dependency is
              actually present on this machine.

"auto" is what makes a bare ``git clone`` + ``.venv/bin/python -m pip install -r
requirements.txt`` work: features whose system package, Python package or
API key is missing quietly stay off instead of erroring on first use, and
``.venv/bin/python doctor.py`` explains every decision.
"""

import math
import os
import shutil
import sys
from collections.abc import Callable, Mapping
from functools import partial
from importlib.util import find_spec
from pathlib import Path
from typing import ClassVar

from curl_cffi.requests.impersonate import BrowserType
from dotenv.main import load_dotenv

from provider_settings import json_field, parse_provider_settings, url_field

APP_ROOT = Path(__file__).resolve().parent
ENV_FILE = Path(os.getenv("DAME_CURIE_ENV_FILE", APP_ROOT / ".env"))
# Runtime configuration overrides the inherited process environment.
load_dotenv(ENV_FILE, override=True)


def _int_env(
    name: str, default: int, min_value: int | None = None, max_value: int | None = None,
    *, env: Mapping[str, str] = os.environ, strict: bool = False,
) -> int:
    """Read a bounded integer. Refuse an invalid edit before it can replace the active value."""
    try:
        value = int(env.get(name, str(default)))
    except (TypeError, ValueError):
        if strict:
            raise ValueError(f"{name} must be an integer") from None
        value = default
    if min_value is not None:
        value = max(min_value, value)
    if max_value is not None:
        value = min(max_value, value)
    return value


def _float_env(
    name: str,
    default: float,
    min_value: float | None = None,
    max_value: float | None = None,
    *, env: Mapping[str, str], strict: bool,
) -> float:
    """Resolve the same timeout bounds for startup and reload."""
    try:
        value = float(env.get(name, str(default)))
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value):
        if strict:
            raise ValueError(f"{name} must be a finite number")
        value = default
    if min_value is not None:
        value = max(min_value, value)
    if max_value is not None:
        value = min(max_value, value)
    return value


def _optional_dimensions_env(name: str, expected: int, *, env: Mapping[str, str] | None = None) -> int | None:
    """Read an optional request dimension; a value that is not EMBED_DIM stops startup."""
    raw = (os.environ if env is None else env).get(name, "").strip()
    if not raw:
        return None
    if not (raw.isascii() and raw.isdigit()) or int(raw) != expected:
        field = f"{name}={raw!r}" if env is None else name
        raise ValueError(f"{field} must be blank or the same whole number as DAME_CURIE_EMBED_DIM")
    return int(raw)


def _similarity_env(name: str, default: float, *, env: Mapping[str, str] | None = None) -> float:
    """Read a cosine cut-off; a value outside 0 to 1 stops startup."""
    raw = (os.environ if env is None else env).get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not 0.0 <= value <= 1.0:
        field = f"{name}={raw!r}" if env is None else name
        raise ValueError(f"{field} must be a number from 0 to 1")
    return value


def _bool_env(
    name: str, default: bool, *, env: Mapping[str, str] = os.environ, strict: bool = False,
) -> bool:
    """Preserve explicit blanks. An invalid edit must not switch a feature off."""
    value = env.get(name)
    if value is None:
        return default
    value = value.strip().lower()
    if strict and value and value not in _TRUE | _FALSE:
        raise ValueError(f"{name} must be true or false")
    return value in _TRUE


def _first_env(*names: str, default: str = "") -> str:
    """First non-empty value among ``names`` (aliases), else ``default``."""
    for name in names:
        value = os.getenv(name)
        if value is not None and value.strip():
            return value.strip()
    return default


# Chrome identity platforms: the info API platform and the "os" super property.
CHROME_PLATFORMS = {
    "Windows": ("windows", "Windows"),
    "macOS": ("mac", "Mac OS X"),
    "Linux": ("linux", "Linux"),
}


def chrome_tls_target(platform: str, version: int) -> str:
    """Return the curl_cffi fingerprint name of Chrome `version` on `platform`."""
    return f"chrome{version}_macos" if platform == "macOS" else f"chrome{version}"


def chrome_identity_error(platform: str, version: str) -> str:
    """Return why the configured Chrome identity cannot start, or "" when it can."""
    if platform not in CHROME_PLATFORMS:
        return f"DISCORD_CLIENT_PLATFORM must be Windows, macOS or Linux, not {platform!r}."
    if not version.isdecimal():
        return f"DISCORD_CLIENT_CHROME_VERSION must be a Chrome major version, not {version!r}."
    target = chrome_tls_target(platform, int(version))
    if target not in {browser.value for browser in BrowserType}:
        return (
            f"curl_cffi has no TLS fingerprint {target} for "
            f"DISCORD_CLIENT_PLATFORM={platform} and DISCORD_CLIENT_CHROME_VERSION={version}."
        )
    return ""


IMAGE_FEATURE_NAMES = frozenset({"gif", "svg", "markup"})


def _image_config_error(
    protocol: str, base_url: str, models: dict, model: str, features: dict | None = None,
) -> str:
    """Name unusable image settings without disclosing configured values."""
    error = ""
    if protocol != "images":
        error = "IMAGE_GEN_PROTOCOL must be 'images'; other image protocols are unsupported"
    elif not base_url.strip().rstrip("/"):
        error = "set IMAGE_GEN_BASE_URL to the native Images endpoint"
    elif not models:
        error = "set IMAGE_GEN_MODELS to a JSON object of exact model IDs and descriptions"
    elif any(
        not isinstance(model_id, str)
        or not model_id.strip()
        or model_id != model_id.strip()
        or not isinstance(description, str)
        or not description.strip()
        for model_id, description in models.items()
    ):
        error = "IMAGE_GEN_MODELS must map exact non-empty model IDs to non-empty descriptions"
    elif model not in models:
        error = "IMAGE_GEN_MODEL must exactly match an ID in IMAGE_GEN_MODELS"
    elif any(
        model_id not in models
        or not isinstance(names, list)
        or not all(isinstance(name, str) and name in IMAGE_FEATURE_NAMES for name in names)
        for model_id, names in (features or {}).items()
    ):
        error = "IMAGE_GEN_FEATURES must map IDs in IMAGE_GEN_MODELS to lists of gif, svg and markup"
    return error


# --- optional-feature detection -------------------------------------------
# Provider switches use the same local checks at startup and when the file changes.
# Other features are detected once at startup.

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _has_module(name: str) -> bool:
    try:
        return find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _has_binary(name: str) -> bool:
    """True if ``name`` is runnable: on PATH, or beside this interpreter.

    The second case matters for venv installs started by absolute
    interpreter path: the venv's bin/ holds the
    console scripts but is not on PATH.
    """
    if not name:
        return False
    if shutil.which(name):
        return True
    sibling = Path(sys.executable).parent / name
    return sibling.is_file() and os.access(sibling, os.X_OK)


# Human-readable reason for each feature decision, filled in by
# _feature_env(). Consumed by Config.feature_report() / doctor.py.
FEATURE_REASONS: dict[str, str] = {}


def _feature_env(
    name: str,
    detect: Callable[[], bool] | None = None,
    *,
    needs: str = "",
    default: bool = True,
    on_text: str = "",
    off_text: str = "",
    env: Mapping[str, str] = os.environ,
    reasons: dict[str, str] | None = None,
    strict: bool = False,
) -> bool:
    """Resolve a tri-state ENABLE_* switch (true / false / auto).

    ``detect`` is a zero-arg callable returning True when the feature's
    dependency is available. With no ``detect`` the feature has no external
    dependency and ``auto`` means ``default``. Accepts the legacy plain
    booleans, so an existing .env keeps behaving exactly as before.
    """
    if reasons is None:
        reasons = FEATURE_REASONS
    raw = env.get(name, "").strip().lower()
    if strict and raw not in _TRUE | _FALSE | {"", "auto"}:
        raise ValueError(f"{name} must be true, false or auto")
    if raw in _TRUE:
        reasons[name] = f"forced on ({name}=true)"
        return True
    if raw in _FALSE:
        reasons[name] = f"disabled ({name}=false)"
        return False
    # auto / unset / garbage
    if detect is None:
        reasons[name] = "on by default" if default else "off by default"
        return default
    if detect():
        reasons[name] = (
            on_text or (f"auto: {needs} found" if needs else "auto: available")
        )
        return True
    reasons[name] = off_text or (
        f"auto: off, {needs} not installed" if needs else "auto: off, dependency missing"
    )
    return False


def _image_settings(
    env: Mapping[str, str], feature: Callable[..., bool], *, startup: bool,
) -> dict[str, object]:
    """Resolve the model, tool features and request fields from the same file version."""
    protocol = env.get("IMAGE_GEN_PROTOCOL", "images").strip().lower()
    base = env.get("IMAGE_GEN_BASE_URL", "")
    model = env.get("IMAGE_GEN_MODEL", "")
    quality = env.get("IMAGE_GEN_QUALITY")
    svg_model = env.get("IMAGE_GEN_SVG_MODEL")
    allow_selection = False
    models, extra, features = {}, {}, {}
    try:
        allow_selection = _bool_env("IMAGE_GEN_ALLOW_MODEL_SELECTION", False, env=env, strict=True)
        models = json_field(env, "IMAGE_GEN_MODELS")
        extra = json_field(env, "IMAGE_GEN_EXTRA_BODY")
        features = json_field(env, "IMAGE_GEN_FEATURES")
        url_field(env, "IMAGE_GEN_BASE_URL")
        error = _image_config_error(protocol, base, models, model, features)
        if "model" in extra and extra["model"] != model:
            error = "IMAGE_GEN_EXTRA_BODY conflicts with IMAGE_GEN_MODEL"
        elif "model" in extra and allow_selection and len(models) > 1:
            error = "IMAGE_GEN_EXTRA_BODY cannot pin model with IMAGE_GEN_ALLOW_MODEL_SELECTION"
        if svg_model is not None and (not svg_model or svg_model != svg_model.strip()):
            error = "IMAGE_GEN_SVG_MODEL must be an exact nonempty ID without surrounding spaces"
        elif svg_model is not None and "svg" in extra:
            error = "Set IMAGE_GEN_SVG_MODEL or svg in IMAGE_GEN_EXTRA_BODY, not both"
        if quality is not None and "quality" in extra and extra["quality"] != quality:
            error = "IMAGE_GEN_EXTRA_BODY conflicts with IMAGE_GEN_QUALITY"
    except ValueError as exc:
        if not startup:
            raise
        error = str(exc)
    enabled = feature(
        "ENABLE_IMAGE_GEN", lambda: not error, off_text="auto: off, image profile is not configured",
    )
    if error and startup:
        FEATURE_REASONS["ENABLE_IMAGE_GEN"] = f"disabled: {error}"
    configured = base or model or models or features or allow_selection or svg_model is not None or protocol != "images"
    disabled = env.get("ENABLE_IMAGE_GEN", "").strip().lower() in _FALSE
    if error and not startup and (enabled or (configured and not disabled)):
        raise ValueError(error)
    return {
        "IMAGE_GEN_PROTOCOL": protocol, "IMAGE_GEN_BASE_URL": base,
        "IMAGE_GEN_API_KEY": env.get("IMAGE_GEN_API_KEY", ""),
        "IMAGE_GEN_MODELS": models, "IMAGE_GEN_MODEL": model, "IMAGE_GEN_QUALITY": quality,
        "IMAGE_GEN_ALLOW_MODEL_SELECTION": allow_selection, "IMAGE_GEN_SVG_MODEL": svg_model,
        "IMAGE_GEN_EXTRA_BODY": extra, "IMAGE_GEN_FEATURES": features,
        "IMAGE_GEN_TIMEOUT": _int_env("IMAGE_GEN_TIMEOUT", 300, 30, 900, env=env, strict=not startup),
        "IMAGE_GEN_CONFIG_ERROR": error, "ENABLE_IMAGE_GEN": enabled and not error,
    }


def _embedding_settings(
    env: Mapping[str, str], feature: Callable[..., bool], *, strict: bool,
) -> dict[str, object]:
    """Keep vector dimensions, similarity cut-offs and traffic limits with the endpoint."""
    settings = {
        f"EMBED_{key}": env.get(f"DAME_CURIE_EMBED_{key}", env.get(f"EMBED_{key}", ""))
        for key in ("BASE_URL", "MODEL", "API_KEY")
    }
    if strict:
        name = "DAME_CURIE_EMBED_BASE_URL"
        url_field({name: settings["EMBED_BASE_URL"]}, name)
    dimension = _int_env("DAME_CURIE_EMBED_DIM", 1024, 8, 16384, env=env, strict=strict)
    bounded = partial(_float_env, env=env, strict=strict)
    return {
        **settings, "ENABLE_RAG": feature("ENABLE_RAG"),
        "RAG_WEB_STORE_ENABLED": _bool_env("RAG_WEB_STORE_ENABLED", True, env=env, strict=strict),
        "EMBED_DIM": dimension,
        "EMBED_REQUEST_DIMENSIONS": _optional_dimensions_env("DAME_CURIE_EMBED_REQUEST_DIMENSIONS", dimension, env=env),
        "RAG_FACT_MIN_SIMILARITY": _similarity_env("DAME_CURIE_RAG_FACT_MIN_SIMILARITY", 0.35, env=env),
        "RAG_MESSAGE_MIN_SIMILARITY": _similarity_env("DAME_CURIE_RAG_MESSAGE_MIN_SIMILARITY", 0.40, env=env),
        "RAG_WEB_MIN_SIMILARITY": _similarity_env("DAME_CURIE_RAG_WEB_MIN_SIMILARITY", 0.40, env=env),
        "RAG_NEGATIVE_SIMILARITY": _similarity_env("DAME_CURIE_RAG_NEGATIVE_SIMILARITY", 0.85, env=env),
        "RAG_QUERY_TIMEOUT_SECONDS": bounded("DAME_CURIE_RAG_QUERY_TIMEOUT_SECONDS", 30, 0.25, 180),
        "RAG_QUERY_FAILURE_COOLDOWN_SECONDS": bounded("DAME_CURIE_RAG_QUERY_FAILURE_COOLDOWN_SECONDS", 15, 1, 120),
        "EMBED_ENDPOINT_COOLDOWN_SECONDS": bounded("DAME_CURIE_EMBED_ENDPOINT_COOLDOWN_SECONDS", 30, 5, 600),
        "EMBED_HTTP_TIMEOUT_SECONDS": bounded("DAME_CURIE_EMBED_HTTP_TIMEOUT_SECONDS", 30, 2, 180),
        "MAX_BACKGROUND_EMBED_TASKS": int(bounded("DAME_CURIE_MAX_BACKGROUND_EMBED_TASKS", 8, 1, 64)),
    }


def _speech_settings(env: Mapping[str, str], feature: Callable[..., bool]) -> dict[str, object]:
    """Resolve the speech tools and the shared Riva credential together."""
    fish = env.get("FISH_API_KEY", "")
    nvidia = env.get("NVIDIA_API_KEY", "")
    engine = env.get("TTS_ENGINE", "").strip().lower()
    # An ASR credential alone must not enable an unconfigured speech synthesizer.
    tts = feature(
        "ENABLE_TTS",
        lambda: bool(
            (engine == "fish" and fish.strip())
            or (engine == "riva" and nvidia.strip())
            or (engine == "local" and (_has_binary("espeak-ng") or _has_binary("espeak")))
        ),
        needs="the selected TTS engine and its key or executable",
    )
    return {
        "ENABLE_TTS": tts,
        "ENABLE_TTS_VC": feature("ENABLE_TTS_VC", lambda: tts and _has_binary("ffmpeg"), needs="ffmpeg + a TTS engine"),
        "TTS_ENGINE": engine,
        "FISH_API_KEY": fish, "NVIDIA_API_KEY": nvidia,
        **{key: env.get(key, "") for key in (
            "TTS_FISH_MODEL", "TTS_FISH_REFERENCE_ID", "TTS_RIVA_FUNCTION_ID",
            "TTS_RIVA_VOICE", "TTS_RIVA_LANGUAGE", "ASR_RIVA_FUNCTION_ID", "ASR_RIVA_LANGUAGE",
        )},
        **{key: env.get(key) for key in (
            "TTS_FISH_FORMAT", "TTS_LOCAL_VOICE", "TTS_LOCAL_SPEED", "TTS_LOCAL_PITCH",
        )},
    }


def parse_ai_settings(env: Mapping[str, str], *, startup: bool = False) -> dict[str, object]:
    """Use one parser for startup and idle edits. Staging cannot change the startup feature report."""
    feature = partial(_feature_env, env=env, reasons=FEATURE_REASONS if startup else {}, strict=not startup)
    return {
        **parse_provider_settings(env, require_primary=not startup),
        **_image_settings(env, feature, startup=startup),
        **_speech_settings(env, feature),
        **_embedding_settings(env, feature, strict=not startup),
        "ENABLE_AUDIO_INPUT": feature("ENABLE_AUDIO_INPUT"),
        "ENABLE_IMAGE_INPUT": feature("ENABLE_IMAGE_INPUT"),
        "ENABLE_VIDEO_INPUT": feature("ENABLE_VIDEO_INPUT", lambda: _has_binary("ffmpeg"), needs="ffmpeg"),
        "CUSTOM_TOOL_CALLS": _bool_env("DAME_CURIE_CUSTOM_TOOL_CALLS", False, env=env, strict=not startup),
    }


AI_SETTINGS = parse_ai_settings(os.environ, startup=True)


class Config:
    DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
    # The Chrome identity that she shows to Discord. No default: root selects it.
    DISCORD_CLIENT_PLATFORM = os.getenv("DISCORD_CLIENT_PLATFORM", "").strip()
    DISCORD_CLIENT_CHROME_VERSION = os.getenv("DISCORD_CLIENT_CHROME_VERSION", "").strip()

    locals().update(AI_SETTINGS)

    ENABLE_FETCH_URL = _feature_env("ENABLE_FETCH_URL")
    ENABLE_AVATAR = _feature_env("ENABLE_AVATAR")
    ENABLE_AUTONOMY = _feature_env("ENABLE_AUTONOMY")
    # The tool shells out to the yt-dlp binary, so the binary is what counts.
    ENABLE_YOUTUBE = _feature_env(
        "ENABLE_YOUTUBE", lambda: _has_binary("yt-dlp"), needs="the yt-dlp binary"
    )
    ENABLE_WEB_SEARCH = _feature_env(
        "ENABLE_WEB_SEARCH", lambda: _has_module("ddgs"), needs="the ddgs package"
    )
    ENABLE_VC = _feature_env(
        "ENABLE_VC",
        lambda: _has_module("discord.ext.voice_recv") and _has_module("nacl"),
        needs="discord-ext-voice-recv + PyNaCl",
    )
    DAME_CURIE_USER_ID = os.getenv("DAME_CURIE_USER_ID", "1545541390392369165").strip()
    CREATOR_NAME = os.getenv("CREATOR_NAME", ".normal.man").strip() or ".normal.man"
    CREATOR_ID = os.getenv("CREATOR_ID", "1482143139828596916").strip() or "1482143139828596916"
    BOT_NAME = os.getenv("BOT_NAME", "Dame Curie").strip() or "Dame Curie"

    # Shell stays on by default inside the outer bot container, sharing the
    # bot user's permissions and mounted state rather than an inner sandbox.
    # validate() warns at startup about that access.
    ENABLE_SHELL = _feature_env("ENABLE_SHELL")

    # Live tool progress messages. OFF by default: a per-server `!progress on`
    # opts a server in, and DAME_CURIE_PROGRESS_MESSAGES=true enables it for every
    # server as a baseline. `!progress off` silences a noisy server even under
    # the env baseline; DMs never get them. See tool_progress.py.
    PROGRESS_MESSAGES = _bool_env("DAME_CURIE_PROGRESS_MESSAGES", False)

    # Discord join-captcha handling. Discord sometimes challenges an invite
    # accept (or other API action) with an hCaptcha - surfaced by the library
    # as discord.CaptchaRequired. When CAPTCHA_SOLVER_SERVICE+API_KEY are set,
    # the bot solves the challenge via the external service and auto-retries.
    # When unset, the challenge details are surfaced in the tool result so the
    # user sees exactly why the join failed. Supported services: capsolver,
    # 2captcha.
    CAPTCHA_SOLVER_SERVICE = os.getenv("CAPTCHA_SOLVER_SERVICE", "").strip().lower()
    CAPTCHA_SOLVER_API_KEY = os.getenv("CAPTCHA_SOLVER_API_KEY", "").strip()
    CAPTCHA_SOLVER_TIMEOUT = _int_env(
        "CAPTCHA_SOLVER_TIMEOUT", 180, min_value=10, max_value=600
    )

    # The parallel_search tool exists only when this key is set.
    PARALLEL_API_KEY = os.getenv("DAME_CURIE_PARALLEL_API_KEY", "").strip()

    MEMORY_MESSAGE_LIMIT = _int_env(
        "MEMORY_MESSAGE_LIMIT", 2000, min_value=1, max_value=10000
    )
    # REM is a background LLM loop: it spends tokens on its own schedule.
    # Opt-in, so a fresh install never quietly bills you. `ENABLE_REM` is
    # accepted as an alias because that is the name the docs always used.
    REM_ENABLED = _bool_env("REM_ENABLED", _bool_env("ENABLE_REM", False))
    FEATURE_REASONS["REM_ENABLED"] = (
        "enabled in .env" if REM_ENABLED else "off by default (opt in with ENABLE_REM=true)"
    )
    REM_INTERVAL_SECONDS = _int_env("REM_INTERVAL_SECONDS", 600, min_value=10)
    REM_MAX_TURNS = _int_env("REM_MAX_TURNS", 3, min_value=0, max_value=10)
    REM_EVENT_BUFFER_MAX = _int_env(
        "REM_EVENT_BUFFER_MAX", 500, min_value=1, max_value=10000
    )
    REM_RUN_HISTORY = _int_env("REM_RUN_HISTORY", 50, min_value=1, max_value=1000)

    DATA_DIR = os.getenv("DATA_DIR", "data")
    DAME_CURIE_PROMPTS_DIR = os.getenv("DAME_CURIE_PROMPTS_DIR", "").strip()
    LOGS_DIR = os.getenv("LOGS_DIR", os.getenv("LOGS", "logs"))
    LOG_LEVEL = os.getenv("LOG_LEVEL", "info")

    DAME_CURIE_SITE_DIR = os.getenv("DAME_CURIE_SITE_DIR", "public/bot")
    DAME_CURIE_IMAGE_PUBLIC_BASE_URL = os.getenv("DAME_CURIE_IMAGE_PUBLIC_BASE_URL", "").strip()
    DAME_CURIE_SITE_PUBLIC_BASE_URL = os.getenv("DAME_CURIE_SITE_PUBLIC_BASE_URL", "").strip()
    DAME_CURIE_PUBLISHER_STATUS = os.getenv("DAME_CURIE_PUBLISHER_STATUS", "").strip()

    # Owner allowlist. Re-exported here so Config is the single
    # source of truth; bot_tools.refresh_owner_ids() still does a runtime
    # reload but the initial parse lives here.
    DAME_CURIE_OWNER_IDS: ClassVar[set[str]] = {
        item.strip()
        for item in os.getenv("DAME_CURIE_OWNER_IDS", "").split(",")
        if item.strip()
    }

    # Every optional feature, in the order doctor.py and the startup log
    # print them. (attribute, human label).
    FEATURE_SWITCHES = (
        ("ENABLE_IMAGE_INPUT", "image input (vision)"),
        ("ENABLE_VIDEO_INPUT", "video input (frame extraction)"),
        ("ENABLE_AUDIO_INPUT", "audio input (omni models)"),
        ("ENABLE_IMAGE_GEN", "image generation"),
        ("ENABLE_TTS", "text-to-speech"),
        ("ENABLE_TTS_VC", "TTS playback in voice channels"),
        ("ENABLE_VC", "voice channels (live listening)"),
        ("ENABLE_WEB_SEARCH", "web search"),
        ("ENABLE_FETCH_URL", "fetch_url"),
        ("ENABLE_YOUTUBE", "YouTube"),
        ("ENABLE_AVATAR", "avatar changes"),
        ("ENABLE_SHELL", "shell (outer container)"),
        ("ENABLE_RAG", "RAG vector memory"),
        ("ENABLE_AUTONOMY", "autonomy engine"),
        ("REM_ENABLED", "REM dreaming pass"),
    )

    @classmethod
    def feature_report(cls) -> list[tuple[str, str, bool, str]]:
        """(env name, label, enabled, reason) for every optional feature."""
        report = []
        for name, label in cls.FEATURE_SWITCHES:
            enabled = bool(getattr(cls, name, False))
            reason = FEATURE_REASONS.get(name, "")
            if not reason:
                reason = "set in .env" if os.getenv(name) else "default"
            report.append((name, label, enabled, reason))
        return report

    @classmethod
    def validate(cls):
        # Discord token, Chrome identity and explicit remote endpoint/model are required.
        # Other features default or degrade to "feature off", which is the
        # point of the ENABLE_*=auto design.
        if not cls.DISCORD_TOKEN:
            raise ValueError(
                "DISCORD_TOKEN is required. Run ./setup.sh, or set it in .env, "
                "then start the bot again."
            )
        identity_error = chrome_identity_error(cls.DISCORD_CLIENT_PLATFORM, cls.DISCORD_CLIENT_CHROME_VERSION)
        if identity_error:
            raise ValueError(identity_error)
        if not cls.OPENAI_BASE_URL:
            raise ValueError(
                "OPENAI_BASE_URL is required - set your remote OpenAI-compatible "
                "chat endpoint explicitly; no vendor or endpoint is assumed."
            )
        if not cls.OPENAI_MODEL:
            raise ValueError(
                "OPENAI_MODEL is required - set the model name your endpoint serves."
            )
        if cls.OPENAI_MAX_TOKENS is not None and cls.OPENAI_MAX_TOKENS < 1:
            raise ValueError("OPENAI_MAX_TOKENS must be >= 1")
        if os.getenv("DAME_CURIE_PUBLIC_BASE_URL") is not None:
            raise ValueError(
                "DAME_CURIE_PUBLIC_BASE_URL is retired. Set DAME_CURIE_IMAGE_PUBLIC_BASE_URL "
                "to the public URL of the publisher's image_root and remove the old line."
            )
        # Soft warnings - these don't block startup but they WILL cause
        # runtime errors the first time someone hits the feature, which is
        # confusing without a hint. Log via the standard logging facility
        # so pm2 captures it.
        import logging

        _log = logging.getLogger("dame_curie.config")

        if not cls.DAME_CURIE_OWNER_IDS:
            _log.warning(
                "DAME_CURIE_OWNER_IDS is empty - admin commands (`!prompt`, "
                "`!clearmem`, `!autonomy`, `!rem`, etc.) will be denied to "
                "everyone. Set your Discord user ID in .env."
            )
        if cls.ENABLE_SHELL:
            _log.warning(
                "ENABLE_SHELL is on - the model can run commands inside the bot container "
                "with the bot's permissions and mounted state. Set ENABLE_SHELL=false "
                "in .env if you did not mean to grant that."
            )
        # TTS engine sanity check
        if cls.TTS_ENGINE not in {"local", "riva", "fish"}:
            _log.warning(
                "TTS_ENGINE=%r must explicitly select local/riva/fish; TTS requests will fail.",
                cls.TTS_ENGINE,
            )

        # One line per optional feature, so "why isn't X working" is answered
        # by the top of the log instead of by reading the source.
        on = [label for _, label, enabled, _ in cls.feature_report() if enabled]
        off = [
            f"{label} ({reason})"
            for _, label, enabled, reason in cls.feature_report()
            if not enabled
        ]
        _log.info("Features on: %s", ", ".join(on) or "none")
        if off:
            _log.info("Features off: %s", "; ".join(off))
