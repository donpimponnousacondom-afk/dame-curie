"""Stage provider-only environment edits without changing process-global configuration."""

import asyncio
import copy
import json
import logging
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import asynccontextmanager
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bot import DameCurieBot
    from providers import OpenAICompatibleProvider

from dotenv.parser import parse_stream
from dotenv.variables import parse_variables

from config import parse_ai_settings
from error_reporting import register_secrets
from provider_settings import PROVIDER_FIELDS

logger = logging.getLogger(__name__)


def provider_environment(text: str, inherited: Mapping[str, str]) -> dict[str, str]:
    """Reproduce the two startup passes without using credentials from the last file version."""
    bindings = list(parse_stream(StringIO(text)))
    if any(binding.error for binding in bindings):
        raise ValueError("Invalid environment file syntax")
    environment = dict(inherited)
    # bot_tools loads missing values first. config then expands against that environment.
    for override in (False, True):
        parsed: dict[str, str | None] = {}
        for binding in bindings:
            if binding.key is None:
                continue
            value = binding.value
            if value is not None:
                scope = environment | parsed if override else parsed | environment
                value = "".join(atom.resolve(scope) for atom in parse_variables(value))
            parsed[binding.key] = value
        environment.update({
            key: value for key, value in parsed.items()
            if value is not None and (override or key not in environment)
        })
    return environment


def _validate_profile_edit(settings: dict[str, object], changed: set[str]) -> None:
    """Check coupled selectors before staging. Dormant profiles need no credentials."""
    if settings["ENABLE_RAG"] and changed.intersection(
        {"ENABLE_RAG", "EMBED_MODEL", "EMBED_BASE_URL", "EMBED_API_KEY"}
    ):
        if not settings["EMBED_BASE_URL"]:
            raise ValueError("ENABLE_RAG requires DAME_CURIE_EMBED_BASE_URL")
        if not str(settings["EMBED_MODEL"]).strip():
            raise ValueError("ENABLE_RAG requires DAME_CURIE_EMBED_MODEL")
    asr = ("ASR_RIVA_FUNCTION_ID", "ASR_RIVA_LANGUAGE")
    if changed.intersection((*asr, "NVIDIA_API_KEY")) and any(settings[key] for key in asr):
        for field in (*asr, "NVIDIA_API_KEY"):
            if not str(settings[field]).strip():
                raise ValueError(f"Riva transcription requires {field}")
    engine = settings["TTS_ENGINE"]
    if not any(key.startswith(("TTS_", "ENABLE_TTS")) for key in changed) and not (
        (engine == "fish" and "FISH_API_KEY" in changed)
        or (engine == "riva" and "NVIDIA_API_KEY" in changed)
    ):
        return
    if engine == "local":
        return
    enabled = settings["ENABLE_TTS"] or settings["ENABLE_TTS_VC"]
    if engine == "fish":
        required = ("FISH_API_KEY", "TTS_FISH_MODEL", "TTS_FISH_REFERENCE_ID")
    elif engine == "riva":
        required = ("NVIDIA_API_KEY", "TTS_RIVA_FUNCTION_ID", "TTS_RIVA_VOICE", "TTS_RIVA_LANGUAGE")
    elif enabled or ("TTS_ENGINE" in changed and engine):
        raise ValueError("TTS_ENGINE must explicitly select fish, riva or local")
    else:
        return
    if not enabled:
        return
    for field in required:
        if not str(settings[field]).strip():
            raise ValueError(f"TTS_ENGINE requires {field}")


class ProviderReload:
    """Keep pending edits separate from the last provider configuration actually applied."""

    def __init__(self, path: Path, inherited: Mapping[str, str], applied: dict[str, object]) -> None:
        """Keep the original environment separate from every file version."""
        self.path = path
        self.inherited = dict(inherited)
        self.applied = applied.copy()
        self.pending: dict[str, object] | None = None
        self.checked: tuple[int, int, int, int] | None = None
        self.status = "unchanged"
        self.generation = 1
        self.changed: set[str] = set()
        self.error = ""

    def reject(self, cause: str) -> None:
        """Expose a field-level cause without logging credentials or file contents."""
        self.pending = None
        self.changed.clear()
        if cause != self.error:
            logger.error("Provider configuration reload rejected: %s. Previous settings still apply.", cause)
        self.error = cause
        self.status = "rejected"

    def poll(self) -> dict[str, object] | None:
        """Read one stable file version. Reject incomplete edits without exposing their values."""
        try:
            stat = self.path.stat()
            stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
            if stamp != self.checked:
                text = self.path.read_text(encoding="utf-8")
                after = self.path.stat()
                if stamp != (after.st_ino, after.st_mtime_ns, after.st_ctime_ns, after.st_size):
                    self.pending = None
                    self.changed.clear()
                    self.checked = None
                    self.status = "editing"
                    return None
                self.checked = stamp
                candidate = parse_ai_settings(provider_environment(text, self.inherited))
                # Python compares True, 1 and 1.0 as equal. Their JSON request values differ.
                changed = {
                    key for key, value in candidate.items()
                    if json.dumps(value) != json.dumps(self.applied[key])
                }
                _validate_profile_edit(candidate, changed)
                self.changed = changed
                self.error = ""
                self.pending = candidate if changed else None
                self.status = "pending idle" if changed else "unchanged"
        except OSError as error:
            self.checked = None
            self.reject(f"Cannot read the environment file ({error.strerror})")
        except UnicodeError:
            self.reject("The environment file must use UTF-8")
        except ValueError as error:
            self.reject(str(error))
        return self.pending

    def accept(self, settings: dict[str, object]) -> None:
        """Advance the process-local generation only after the full provider swap succeeds."""
        changed = sorted(self.changed)
        self.changed.clear()
        self.applied = settings.copy()
        self.pending = None
        self.generation += 1
        self.status = "applied"
        logger.info(
            "Provider configuration applied at idle: generation %s; fields %s",
            self.generation, ", ".join(changed),
        )

    def describe(self) -> str:
        """Report applied configuration state without keys, endpoints or file contents."""
        detail = f" ({self.error})" if self.error else ""
        return f"Provider configuration generation: {self.generation} | reload: {self.status}{detail}"


@asynccontextmanager
async def provider_round(bot: DameCurieBot):
    """Hold provider profiles across multi-call maintenance work, including between-call gaps."""
    bot._provider_rounds_active += 1
    try:
        yield
    finally:
        bot._provider_rounds_active -= 1


def providers_idle(bot: DameCurieBot, excluding: asyncio.Task | None = None) -> bool:
    """Require complete rounds and transport calls to finish, including between-tool gaps."""
    slots = bot.ai_slot_stats()
    tasks = [
        *bot._active_requests.values(), *bot._vc_active_tasks.values(), *bot._context_tasks,
        *bot.bg_jobs._tasks.values(),
    ]
    providers = (
        bot.ai_provider, bot.autonomy_provider, bot.aux_provider, *bot._retired_providers,
    )
    return not (
        bot._replying_channels or bot._inflight_context
        or bot._reply_queue.any_active(excluding=excluding)
        or slots["active"] or slots["waiting"] or bot.bg_jobs.active_count()
        or bot._rem_running or bot.autonomy_engine._tick_in_flight or bot._provider_rounds_active
        or any(task is not excluding and not task.done() for task in tasks)
        or any(provider is not None and provider.active_requests for provider in providers)
    )


def apply_provider_reload(bot: DameCurieBot, *, excluding: asyncio.Task | None = None) -> bool:
    """Apply validated settings at idle. No network call or await can split the swap."""
    reload = getattr(bot, "_provider_reload", None)
    settings = reload.poll() if reload is not None else None
    if settings is None or not providers_idle(bot, excluding):
        return False
    changed = reload.changed
    embedding_edit = any(
        key.startswith(("EMBED_", "RAG_")) or key in {"ENABLE_RAG", "MAX_BACKGROUND_EMBED_TASKS"}
        for key in changed
    )
    if embedding_edit and bot.memory.embeddings_busy():
        return False

    candidate = copy.copy(bot.config)
    vars(candidate).update(settings)
    try:
        provider = bot._create_main_provider(candidate) if changed.intersection(PROVIDER_FIELDS) else None
        tools = bot._provider_tools(candidate) if changed.intersection({"ENABLE_IMAGE_GEN", "ENABLE_TTS"}) else None
    except (TypeError, ValueError) as error:
        reload.reject(str(error))
        return False
    register_secrets(getattr(candidate, key) for key in changed if key.endswith("_API_KEY"))
    if embedding_edit and bot.memory.reload_embeddings(candidate):
        bot._warm_query_vectors = OrderedDict()
        bot._warm_refresh_failures = {}
    bot.config = candidate
    if tools is not None:
        bot.tools = tools
    if provider is not None:
        for old in (bot.ai_provider, bot.autonomy_provider, bot.aux_provider):
            if old is not None:
                retire_provider(bot, old)
        bot.ai_provider = provider
        bot.autonomy_provider = bot.aux_provider = None
        bot._autonomy_provider_sig = bot._aux_provider_sig = ""
    if "ENABLE_AUDIO_INPUT" in changed:
        bot._sync_audio_input_flags()
    reload.accept(settings)
    return True


def retire_provider(bot: DameCurieBot, provider: OpenAICompatibleProvider) -> None:
    """Retain displaced role/main transports for idle cleanup rather than closing in-flight calls."""
    retired = vars(bot).setdefault("_retired_providers", [])
    if all(item is not provider for item in retired):
        retired.append(provider)


async def close_retired_providers(bot: DameCurieBot, *, shutdown: bool = False) -> None:
    """Keep retired transports reachable until whole rounds and their close have finished."""
    retired = tuple(getattr(bot, "_retired_providers", ()))
    if not retired or (not shutdown and not providers_idle(bot)):
        return
    for provider in retired:
        if shutdown or not provider.active_requests:
            await provider.close()
            bot._retired_providers.remove(provider)
