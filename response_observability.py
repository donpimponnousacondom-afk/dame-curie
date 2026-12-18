"""Per-call Discord presentation, delivered-message measurements, and build identity."""

from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import json
import logging
import os
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import time
from urllib.parse import urlsplit

from error_reporting import describe_failure
from provider_telemetry import CallMetrics
from utils import FileLock, _atomic_json_write_sync


logger = logging.getLogger(__name__)

# Which operator input a delivered message belongs to. The turn handler sets it
# inside the turn's own task, so everything that turn awaits or spawns inherits
# it; record_delivery reads it. Empty means the delivery belongs to no observed
# input.
TURN_INPUT: ContextVar[str] = ContextVar("turn_input", default="")

# Each send_message call has its own list, including any confirmed partial send.
TOOL_MESSAGE_IDS: ContextVar[list[str] | None] = ContextVar("tool_message_ids", default=None)

# True while the bot posts one of its own notices - a sleep gate, a public error.
# A notice is a real message in the channel but never the model's answer, so the
# turn observer records it as evidence and not as output. Set only around the
# send, by notice_send.
NOTICE_SEND: ContextVar[bool] = ContextVar("notice_send", default=False)


@contextmanager
def notice_send() -> Iterator[None]:
    """Mark the sends inside this block as the bot's own notices."""
    token = NOTICE_SEND.set(True)
    try:
        yield
    finally:
        NOTICE_SEND.reset(token)


FOOTER_MARKER = "\u2063\u2060\u2063\u2060"
DEFAULT_FOOTER_FORMAT = "TTFT {{TTFT}} | TPS {{TPS}}"
FOOTER_TOKENS = frozenset({"TTFT", "TPS", "PROVIDER", "CONTEXT", "MODEL", "BOT"})


def update_control_file(path: Path, change: Callable[[dict], None]) -> None:
    """Apply `change` to the control file under its lock.

    The file keeps only the keys that it holds and that `change` sets. A file
    that is not a JSON object raises and stays as it is.
    """
    with FileLock(path):
        control = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(control, dict):
            raise TypeError("Control file must contain a JSON object")
        change(control)
        _atomic_json_write_sync(path, control)


def update_footer_control(path: Path, key: str, value: str | bool) -> None:
    update_control_file(path, lambda control: control.update({key: value}))


def footer_template_error(template: str) -> str | None:
    error = None
    if not template.strip() or len(template) > 300 or len(template.splitlines()) != 1:
        error = "footer format must be one nonempty line, at most 300 characters"
    elif (
        any(c in template for c in "\r\n\x85\u2028\u2029") or FOOTER_MARKER in template
    ):
        error = "footer format must be one line without the reserved footer marker"
    elif set(re.findall(r"\{\{(.*?)\}\}", template)) - FOOTER_TOKENS:
        error = "unknown footer token; use {{TTFT}} {{TPS}} {{PROVIDER}} {{CONTEXT}} {{MODEL}} {{BOT}}"
    return error


# Root, 18 December 2026: the "dame" tag tells her that the harness wrote the block.
# Discord does not show the tag.
HARNESS_OPEN = "```dame\n"


def render_footer(
    template: str,
    metrics: CallMetrics | None,
    bot_name: str,
    *,
    code_block: bool = False,
) -> str:
    values = dict.fromkeys(FOOTER_TOKENS, "-")
    values["BOT"] = bot_name
    if metrics is not None:
        values.update(
            {
                "TTFT": "n/a"
                if metrics.ttft_ms is None
                else f"{'~' if metrics.ttft_estimated else ''}{metrics.ttft_ms:.0f}ms",
                "TPS": "n/a"
                if metrics.tps is None
                else f"{'~' if metrics.estimated else ''}{metrics.tps:.1f}",
                "PROVIDER": metrics.provider,
                "CONTEXT": f"{'~' if metrics.input_source != 'provider' else ''}{metrics.input_tokens}",
                "MODEL": metrics.model,
            }
        )
    rendered = re.sub(r"\{\{(.*?)\}\}", lambda match: str(values[match[1]]), template)
    rendered = (
        " ".join(rendered.split()).replace(FOOTER_MARKER, "").replace("@", "@\u200b")
    )
    prefix = "" if code_block else "-# "
    if code_block:
        rendered = escape_fences(rendered)
    return prefix + rendered[: 300 - len(prefix) - len(FOOTER_MARKER)] + FOOTER_MARKER


def strip_footer(text: str, *, self_authored: bool) -> str:
    # Blocks from before 18 December 2026 have no tag. Their footers are stripped too.
    fenced = text.startswith(("```\n", HARNESS_OPEN)) and text.endswith("\n```")
    body, separator, last_line = (text[:-4] if fenced else text).rpartition("\n")
    if (
        self_authored
        and separator
        and (fenced or last_line.startswith("-# "))
        and last_line.endswith(FOOTER_MARKER)
    ):
        return body + "\n```" if fenced else body
    return text


def footer_text(text: str) -> str:
    if strip_footer(text, self_authored=True) == text:
        return ""
    body = text[:-4] if text.startswith(("```\n", HARNESS_OPEN)) and text.endswith("\n```") else text
    return body.rpartition("\n")[2].removesuffix(FOOTER_MARKER).removeprefix("-# ")


def discord_message_excerpt(message: object, limit: int = 150, *, query: str = "") -> str:
    """Show the matching passage when search recovers a detail outside the preview."""
    text = str(getattr(message, "content", "") or "")
    body = strip_footer(text, self_authored=True).replace(FOOTER_MARKER, "")
    lowered = body.lower() if query else ""
    offset = lowered.find(query) if query else 0
    if offset > 0 and len(lowered) != len(body):
        # A lowercase character can occupy more than one code point.
        used = 0
        for index, character in enumerate(body):
            used += len(character.lower())
            if used > offset:
                offset = index
                break
    start = max(0, min(len(body) - limit, offset - max(0, limit - len(query)) // 2))
    excerpt = ("..." if start else "") + body[start : start + limit]
    if len(body) > start + limit:
        excerpt += "..."
    footer = footer_text(text)
    return excerpt + (f"\n[Message footer: {footer}]" if footer else "")


def latest_delivered_footer(bot, channel_id: str) -> str:
    for (cid, mid), text in reversed(getattr(bot, "_delivered_footers", {}).items()):
        if cid == str(channel_id):
            return f"[Runtime-added footer on your Discord message {mid}: {text}]"
    return ""


def clean_message_content(bot, message, content: str | None = None) -> str:
    text = str(getattr(message, "content", "") or "") if content is None else content
    own_id = str(getattr(getattr(bot, "user", None), "id", "") or "")
    author_id = str(getattr(getattr(message, "author", None), "id", "") or "")
    return strip_footer(text, self_authored=bool(own_id and author_id == own_id))


def escape_fences(text: str) -> str:
    """Break each backtick run, so the text cannot close a code block."""
    return re.sub(r"`(?=`)", "`\u200b", text)


def harness_block(text: str, limit: int = 2000) -> str:
    """Return harness text as one code block of at most limit characters."""
    room = limit - len(HARNESS_OPEN) - 4
    return f"{HARNESS_OPEN}{escape_fences(text)[:room]}\n```"


def prepare_delivery(
    bot,
    text: str,
    metrics: CallMetrics | None,
    splitter=None,
    *,
    platform: str = "discord",
    limit: int = 1900,
    unmeasured: bool = False,
    code_block: bool = False,
    fence_repair: bool = True,
) -> tuple[list[str], list[str]]:
    control = getattr(bot, "_control", {}) or {}
    footer = ""
    if (
        (metrics is not None or unmeasured)
        and platform == "discord"
        and control.get("footer_enabled", True)
    ):
        template = control.get("footer_format", DEFAULT_FOOTER_FORMAT)
        if not isinstance(template, str) or footer_template_error(template):
            template = DEFAULT_FOOTER_FORMAT
        footer = render_footer(
            template,
            metrics,
            str(getattr(bot, "bot_name", "Dame Curie")),
            code_block=code_block,
        )
    limit = min(limit, 2000 - len(footer) - 1) if footer else limit
    if code_block:
        text = escape_fences(text)
        limit = min(limit, 2000) - len(HARNESS_OPEN) - 4

    def split(size: int) -> list[str]:
        if splitter is not None:
            return splitter(text, limit=size)
        return [text[i : i + size] for i in range(0, len(text), size)]

    clean_chunks = split(limit)
    # _split_response can add 8 characters to a chunk when it splits her code fence.
    # Split 8 characters shorter only when the last chunk and the footer do not fit.
    # A splitter that does not repair fences passes fence_repair=False.
    if (
        footer
        and fence_repair
        and not code_block
        and clean_chunks
        and len(clean_chunks[-1]) + 1 + len(footer) > 2000
    ):
        clean_chunks = split(limit - 8)
    wire_chunks = list(clean_chunks)
    if footer and wire_chunks and wire_chunks[-1]:
        wire_chunks[-1] += "\n" + footer
    if code_block:
        clean_chunks = [f"{HARNESS_OPEN}{chunk}\n```" for chunk in clean_chunks]
        wire_chunks = [f"{HARNESS_OPEN}{chunk}\n```" for chunk in wire_chunks]
    return clean_chunks, wire_chunks


async def send_measured(bot, channel, text: str, metrics: CallMetrics | None) -> None:
    _, chunks = prepare_delivery(
        bot, text, metrics, getattr(bot, "_split_response", None)
    )
    for chunk in chunks:
        sent = await channel.send(chunk)
        record_delivery(bot, getattr(sent, "channel", channel), sent, metrics)


async def send_command_response(
    bot,
    channel,
    text: str,
    *,
    allowed_mentions,
    unmeasured: bool = True,
) -> None:
    """Post a command reply in harness code blocks."""
    _, chunks = prepare_delivery(
        bot,
        text,
        None,
        getattr(bot, "_split_response", None),
        unmeasured=unmeasured,
        code_block=True,
    )
    for chunk in chunks:
        sent = await channel.send(chunk, allowed_mentions=allowed_mentions)
        record_delivery(bot, channel, sent, None)


async def send_harness(bot, channel, text: str, *, suffix: str = "", after: str = "", **kwargs):
    """Post harness text in code blocks, so nobody reads it as her reply.

    Root, 18 December 2026: all text that is not her reply goes in a code block.
    PUBLIC_ERROR_TEXT is the only exception. Its senders do not use this function.
    The first chunk gets all keyword arguments. Later chunks get only allowed_mentions.
    Each chunk ends with suffix. The last chunk ends with after, outside the block,
    so that a link in it stays clickable.
    """
    _, chunks = prepare_delivery(
        bot, text, None, getattr(bot, "_split_response", None), code_block=True
    )
    chunks = [chunk + suffix for chunk in chunks]
    if after and len(chunks[-1]) + 1 + len(after) <= 2000:
        chunks[-1] += f"\n{after}"
    elif after:
        chunks.append(after)
    later = {k: v for k, v in kwargs.items() if k == "allowed_mentions"}
    sent = None
    for index, chunk in enumerate(chunks):
        sent = await channel.send(chunk, **(kwargs if index == 0 else later))
    return sent


class MeasuredActions(list[dict]):
    def __init__(self, actions: list[dict], metrics: CallMetrics | None):
        super().__init__(actions)
        self.metrics = metrics


class DeliveryMeasurements:
    def __init__(self, limit: int = 1024):
        self.limit = limit
        self.records: OrderedDict[tuple[str, str], CallMetrics] = OrderedDict()

    def record(self, channel_id: str, message_id: str, metrics: CallMetrics) -> None:
        key = (str(channel_id), str(message_id))
        self.records[key] = metrics
        self.records.move_to_end(key)
        while len(self.records) > self.limit:
            self.records.popitem(last=False)

    def lookup(
        self, channel_id: str, message_id: str | None = None
    ) -> tuple[str, CallMetrics] | None:
        for (cid, mid), metrics in reversed(self.records.items()):
            if cid == str(channel_id) and (
                message_id is None or mid == str(message_id)
            ):
                return mid, metrics
        return None


def record_delivered_footer(bot, channel, sent_message, *, replace: bool = False) -> None:
    message_id = getattr(sent_message, "id", None)
    channel_id = getattr(channel, "id", None)
    if message_id is None or channel_id is None:
        return
    key = (str(channel_id), str(message_id))
    footers = getattr(bot, "_delivered_footers", None)
    if replace and footers is not None:
        footers.pop(key, None)
    delivered_footer = footer_text(str(getattr(sent_message, "content", "") or ""))
    if delivered_footer:
        if footers is None:
            footers = bot._delivered_footers = OrderedDict()
        footers[key] = delivered_footer
        footers.move_to_end(key)
        while len(footers) > 1024:
            footers.popitem(last=False)


def record_delivery(
    bot,
    channel,
    sent_message,
    metrics: CallMetrics | None,
    *,
    platform: str = "discord",
    replace: bool = False,
    reply_source: object | None = None,
) -> None:
    message_id = getattr(sent_message, "id", None)
    channel_id = getattr(channel, "id", None)
    if platform == "discord":
        record_delivered_footer(bot, channel, sent_message, replace=replace)
        ids = TOOL_MESSAGE_IDS.get()
        if ids is not None and message_id is not None and not replace and not NOTICE_SEND.get():
            ids.append(str(message_id))
        # A progress edit and later chunks do not carry a Discord reply reference.
        parent = getattr(reply_source, "id", None)
        if (
            parent and message_id and getattr(channel, "guild", None)
            and getattr(bot, "_control", {}).get("store_memory", True)
            and getattr(getattr(bot, "memory", None), "record_summary_link", None) is not None
        ):
            try:
                bot.memory.record_summary_link(str(channel_id), str(message_id), str(parent))
            except sqlite3.Error as exc:
                cause = f"Saving the reply link for post {message_id} failed. {describe_failure(exc)}"
                logger.error("%s", cause)
                bot._failure_notices.record(str(channel_id), cause)
    registry = getattr(bot, "_delivery_measurements", None)
    if replace and registry is not None and platform == "discord":
        registry.records.pop((str(channel_id), str(message_id)), None)
    if (
        metrics is not None
        and platform == "discord"
        and message_id is not None
        and channel_id is not None
    ):
        if registry is None:
            registry = bot._delivery_measurements = DeliveryMeasurements()
        registry.record(str(channel_id), str(message_id), metrics)
    observer = getattr(bot, "_turn_observer", None)
    input_id = TURN_INPUT.get()
    if (
        observer is not None
        and input_id
        and platform == "discord"
        and message_id is not None
        and channel_id is not None
    ):
        try:
            observer.delivered(input_id, str(channel_id), str(message_id), NOTICE_SEND.get())
        except Exception:
            # Optional instrumentation may never cost a real delivery.
            logger.exception("turn observer delivery hook failed")


def format_runtime_provider(provider) -> str:
    lines = ["Loaded runtime configuration:"]
    if provider is None:
        lines.append("Provider not initialized.")
    else:
        for endpoint in provider._endpoints:
            if endpoint.name in ("primary", "fallback"):
                label = endpoint.name.capitalize()
                lines.extend(
                    [
                        f"{label} model: {endpoint.model}",
                        f"{label} provider: {urlsplit(endpoint.base_url).hostname or 'unknown'}",
                    ]
                )
        lines.append(
            "Per-request fallback/overrides may differ; see measurements below."
        )
    return "\n".join(lines)


def format_debug(
    registry: DeliveryMeasurements, channel_id: str, message_id: str | None = None
) -> str:
    found = registry.lookup(channel_id, message_id)
    if found is None:
        target = (
            f"message {message_id}"
            if message_id is not None
            else "a measured bot message in this channel"
        )
        return f"No measurements recorded by this process for {target}."
    mid, metrics = found
    ttft = (
        "n/a"
        if metrics.ttft_ms is None
        else f"{'~' if metrics.ttft_estimated else ''}{metrics.ttft_ms:.0f}ms"
    )
    tps = (
        "n/a"
        if metrics.tps is None
        else f"{'~' if metrics.estimated else ''}{metrics.tps:.1f} tok/s"
    )
    return "\n".join(
        [
            f"Measured bot message: {mid} (channel {channel_id})",
            f"Call: {metrics.call_id}",
            f"Model: {metrics.model}",
            f"Provider: {metrics.provider} ({metrics.endpoint})",
            f"Tokens: {metrics.input_tokens} input / {metrics.output_tokens} output; reasoning: {metrics.reasoning_tokens if metrics.reasoning_tokens is not None else 'n/a'}",
            f"Token sources: input {metrics.input_source}, output {metrics.output_source}",
            f"TTFT: {ttft} | TPS: {tps}",
            f"Request: {metrics.elapsed_ms:.0f}ms | attempt {metrics.attempt} | {'SSE' if metrics.stream else 'JSON'} | {metrics.output_bytes} output bytes",
        ]
    )


PROVENANCE_IMAGE = "image"
PROVENANCE_CHECKOUT = "checkout"
PROVENANCE_UNKNOWN = "unknown"

MANIFEST_FILENAME = "build_provenance.json"
MANIFEST_TEXT_FIELDS = ("commit", "branch", "date", "subject")
MANIFEST_FIELDS = (*MANIFEST_TEXT_FIELDS, "dirty")


class ImageManifestError(ValueError):
    """A manifest is present next to the running source but is not usable."""


@dataclass(frozen=True)
class RunningBuild:
    commit: str
    branch: str
    date: str
    subject: str
    dirty: bool | None
    started_at: str
    python: str
    provenance: str = PROVENANCE_CHECKOUT

    def format(self) -> str:
        dirty = "unknown" if self.dirty is None else "yes" if self.dirty else "no"
        if self.provenance == PROVENANCE_IMAGE:
            label = "image (committed tree, baked manifest)"
            source = "image build manifest"
        elif self.provenance == PROVENANCE_CHECKOUT:
            label = "checkout at boot, not necessarily this image"
            source = "checkout at boot"
        else:
            label = "unknown; no image manifest and no readable checkout"
            source = "unknown"
        return "\n".join(
            [
                f"Provenance: {label}",
                f"Source: {source}",
                f"Commit: {self.commit[:12]} ({self.commit})",
                f"Branch: {self.branch} | dirty: {dirty}",
                f"Commit date: {self.date}",
                f"Subject: {self.subject}",
                f"Process started: {self.started_at}",
                f"Python: {self.python}",
            ]
        )


def read_startup_git_snapshot(path: str) -> dict[str, str | bool]:
    deadline = time.monotonic() + 10
    body = bytearray()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(5)
        connection.connect(path)
        while len(body) <= 65536:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("startup Git snapshot timed out")
            connection.settimeout(remaining)
            chunk = connection.recv(min(4096, 65537 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
    if len(body) > 65536:
        raise ValueError("startup Git snapshot exceeds 64 KiB")
    snapshot = json.loads(body)
    fields = {"commit", "branch", "date", "subject", "dirty"}
    if not isinstance(snapshot, dict) or snapshot.keys() != fields:
        raise ValueError("invalid startup Git snapshot fields")
    if type(snapshot["dirty"]) is not bool or any(
        not isinstance(snapshot[field], str) for field in fields - {"dirty"}
    ):
        raise ValueError("invalid startup Git snapshot types")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", snapshot["commit"]) or not snapshot["branch"]:
        raise ValueError("invalid startup Git commit or branch")
    date = datetime.fromisoformat(snapshot["date"])
    if date.tzinfo is None:
        raise ValueError("startup Git date has no timezone")
    snapshot["date"] = date.astimezone(timezone.utc).isoformat()
    return snapshot


def _utc_iso(value: datetime) -> str:
    """Normalize recorded commit times without inventing a timezone for naive input."""
    if value.tzinfo is None:
        raise ValueError("build provenance date has no timezone")
    return value.astimezone(timezone.utc).isoformat()


def read_image_manifest(path: Path) -> dict[str, str | bool]:
    """Parse the identity the image baked in at build time.

    Every field is required and typed: a wrong value here means the operator must
    know, not that the report quietly degrades to a checkout or to unknown.
    """
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ImageManifestError("image manifest is not a JSON object")
    missing = [
        field
        for field in MANIFEST_FIELDS
        if field not in manifest or manifest[field] in (None, "")
    ]
    if missing:
        raise ImageManifestError(f"image manifest is missing {', '.join(missing)}")
    if any(not isinstance(manifest[field], str) for field in MANIFEST_TEXT_FIELDS):
        raise ImageManifestError("image manifest text field is not a string")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", manifest["commit"]):
        raise ImageManifestError("image manifest commit is not a full hex revision")
    if type(manifest["dirty"]) is not bool:
        raise ImageManifestError("image manifest dirty is not a JSON boolean")
    try:
        date = _utc_iso(datetime.fromisoformat(manifest["date"]))
    except ValueError as error:
        raise ImageManifestError(
            "image manifest date is not an ISO 8601 instant"
        ) from error
    return {**manifest, "date": date}


def capture_running_build(root: Path) -> RunningBuild:
    """Freeze the identity of what is actually running, once, at process start.

    The image's own manifest, a fixed name next to the source the process is
    running, wins over every mutable source: no environment variable selects it,
    the build environment cannot claim it and the local checkout cannot replace
    it. A manifest that is present but unusable fails the boot loudly. Only an
    absent manifest falls back, and that fallback is labelled as a checkout when
    it actually reads one and unknown when it reads nothing.
    """
    started_at = datetime.now(timezone.utc).isoformat()
    manifest_path = root / MANIFEST_FILENAME
    if manifest_path.exists():
        manifest = read_image_manifest(manifest_path)
        return RunningBuild(
            **manifest,
            started_at=started_at,
            python=platform.python_version(),
            provenance=PROVENANCE_IMAGE,
        )
    socket_path = os.getenv("DAME_CURIE_STARTUP_GIT_SOCKET", "").strip()
    if socket_path:
        snapshot = read_startup_git_snapshot(socket_path)
        return RunningBuild(
            **snapshot,
            started_at=started_at,
            python=platform.python_version(),
            provenance=PROVENANCE_CHECKOUT,
        )
    commit = branch = date = subject = "unknown"
    dirty = None
    provenance = PROVENANCE_UNKNOWN
    git = shutil.which("git")
    if git and (root / ".git").exists():
        provenance = PROVENANCE_CHECKOUT
        result = subprocess.run(
            [git, "-C", str(root), "log", "-1", "--format=%H%n%cI%n%s"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            commit, date, subject = result.stdout.rstrip("\n").split("\n", 2)
            date = _utc_iso(datetime.fromisoformat(date))
        result = subprocess.run(
            [git, "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            branch = result.stdout.strip()
        result = subprocess.run(
            [git, "-C", str(root), "status", "--porcelain", "--untracked-files=normal"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            dirty = bool(result.stdout.strip())
    return RunningBuild(
        commit, branch, date, subject, dirty, started_at, platform.python_version(),
        provenance,
    )
