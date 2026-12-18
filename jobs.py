"""Background sub-agent jobs for long tasks (sites, builds, research).

The problem: a site build holds the channel's ``ReplyQueue`` turn (and one
of only two global LLM slots) for minutes, so everyone else in the room
queues behind it and the bot looks channel-locked.

The fix: the model calls ``spawn_background`` (or a user runs ``!bg``).
The live turn ends with a one-line ack naming the job id, and the work runs
detached in :func:`run_background_job`. An independently issued ``!bg`` uses
its configured job limits; a model-spawned job still shares its originating
foreground turn's remaining attempt and deadline budget.
Detaching work does not reset that budget.
When the job finishes it mentions the requester in the origin channel with
the result data. Progress lands in a ``build: <goal>`` thread - in the origin
thread's parent channel when the job was started from inside a thread, since
Discord cannot nest them, and only when the bot's own gates allow it to act
in that parent; a job started from an explicitly allowed thread under a
blocked parent keeps its progress in the origin thread. A progress thread
that cannot be created or written to is reported in the origin channel and
recorded on the job; it is never implied by a "done" message.

Additive by design: this module never monkey-patches the bot. It reuses the
bot's own seams (``_generate_response``, ``_build_openai_tools``,
``_dispatch_tool_calls``, ``_acquire_ai_slot``) and posts via
``channel.send`` directly, never through ``ReplyQueue``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import time
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

import aiohttp

from context_tokens import schema_tokens, token_count, token_prefix
from control_defaults import SERVER_PROMPT_MAX_BYTES
from error_reporting import (
    PUBLIC_ERROR_TEXT,
    bounded_notice,
    capture_incident,
    describe_failure,
    redact_sensitive_text,
)
from job_routing import JobProvider
from tool_schemas import message_tokens, tool_tail_groups
from tools import Tool
from turn_budget import TOOL_GROUPS_CONTEXT, TurnBudgetExceeded, current_foreground_turn
from response_observability import TURN_INPUT, harness_block, prepare_delivery, record_delivery
from utils import _spawn_background

if TYPE_CHECKING:
    from discord import Message

    from bot import DameCurieBot

logger = logging.getLogger(__name__)

# A job id is short on purpose: the model has to quote it in its ack line.
JOB_ID_BYTES = 4

# Independent-job limits; model-spawned descendants also retain their foreground budget.
BG_TIMEOUT_DEFAULT = 7200
BG_TIMEOUT_HARD_CAP = 14400
BG_ITERS_DEFAULT = 100
BG_ITERS_HARD_CAP = 200
# Context compaction: when the job's next prompt would reach this many input
# tokens, older steps are summarized by the configured main model and replaced
# by the summary. This is a working budget, independent of the model window.
BG_COMPACT_DEFAULT = 180_000
BG_COMPACT_HARD_CAP = 900_000
BG_COMPACT_KEEP_ROUNDS = 4
JOB_SUMMARY_HEADER = "=== JOB PROGRESS SUMMARY ==="
# Tool-result masking (root, 1 November 2026, from Fable's research: JetBrains
# Research, arXiv 2508.21433, found that masking old tool results halves cost
# with the same solve rate as model summaries). Results of rounds older than
# the newest BG_MASK_KEEP_ROUNDS become one line before each model call.
BG_MASK_KEEP_ROUNDS = 4
BG_MASK_MIN_TOKENS = 128
BG_MASK_PREFIX = "[masked]"
# A bare first line is ambiguous when the output starts with a header.
BG_MASK_CALL_TOKENS = 40
BG_MASK_LINE_TOKENS = 64

JOB_COMPACT_PROMPT = (
    "You compact the working history of a background job so the job can "
    "continue without its older steps. Write a progress summary in plain "
    "text. Include: the goal; what is done; every file created or changed, "
    "with its full path; commands that matter and their key results; URLs; "
    "facts learned; errors and how they were resolved; what remains, and the "
    "next step. Keep exact paths, names, values and identifiers. Do not "
    "invent anything that the steps do not show. A previous summary, if "
    "present, is part of the history: carry its facts forward."
)

# How many jobs may run at once, and per user. Queued extras are refused
# with a "busy" message rather than piling up behind each other.
BG_MAX_JOBS_DEFAULT = 2
BG_MAX_PER_USER_DEFAULT = 1

# Job tools never include this: a background turn that spawns another
# background turn is recursion, not progress.
_NO_RECURSE_TOOL = "spawn_background"

# True while a detached job is running its own tool loop. Every tool subtask the
# job spawns inherits it, while the live turn that started the job is a
# different task and keeps its own value, so a second spawn from the live turn
# is still answered with the requester's real limit instead of "you are inside a
# job".
JOB_TURN: ContextVar[bool] = ContextVar("job_turn", default=False)


def resolve_job_budgets(control: Any, config: Any) -> dict[str, int]:
    """Local timeout and iteration budgets for background jobs.

    Precedence per key: control override > env > default. Every value is
    clamped to its hard cap so a typo cannot book a 24h call.
    """
    control = control or {}
    def _pick(control_key: str, env_key: str, default: int, cap: int) -> int:
        raw = (control or {}).get(control_key, None)
        if raw is None:
            raw = os.getenv(env_key, "")
        text = str(raw or "").strip()
        # 0/blank = unset → fall back to env, then to the default.
        if text in ("", "0"):
            text = str(os.getenv(env_key, "") or "").strip()
        if text in ("", "0"):
            value = default
        else:
            try:
                value = int(text)
            except (TypeError, ValueError):
                value = default
        return max(1, min(int(value), cap))

    return {
        "timeout_seconds": _pick(
            "bg_timeout_seconds", "BG_TIMEOUT_SECONDS", BG_TIMEOUT_DEFAULT, BG_TIMEOUT_HARD_CAP
        ),
        "max_iters": _pick(
            "bg_max_iters", "BG_MAX_ITERS", BG_ITERS_DEFAULT, BG_ITERS_HARD_CAP
        ),
        "compact_at_tokens": _pick(
            "bg_compact_at_tokens", "BG_COMPACT_AT_TOKENS", BG_COMPACT_DEFAULT, BG_COMPACT_HARD_CAP
        ),
    }


def _call_excerpt(call: dict) -> str:
    """The tool name and its arguments without ``explanation``, shortened."""
    function = call.get("function") or {}
    raw = function.get("arguments")
    arguments = raw
    if isinstance(raw, str):
        try:
            arguments = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            arguments = raw
    if isinstance(arguments, dict):
        arguments = {key: value for key, value in arguments.items() if key != "explanation"}
    if isinstance(arguments, str) and arguments is raw:
        # Arguments that are not JSON are shown on one line.
        text = " ".join(arguments.split())
    else:
        text = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    text = token_prefix(text, BG_MASK_CALL_TOKENS, marker="...")
    return f"{function.get('name') or 'tool'} {text}"


def _render_job_rounds(groups: list[list[dict]]) -> str:
    """Plain-text transcript of job rounds for the compaction request."""
    lines: list[str] = []
    for group in groups:
        for msg in group:
            content = msg.get("content")
            text = content if isinstance(content, str) else "" if content is None else json.dumps(content, ensure_ascii=False)
            if msg.get("role") == "assistant":
                if text:
                    lines.append(f"ASSISTANT: {text}")
                for call in msg.get("tool_calls") or []:
                    function = call.get("function") or {}
                    lines.append(f"CALL {function.get('name')}: {function.get('arguments')}")
            elif msg.get("role") == "tool":
                lines.append(f"RESULT {msg.get('tool_call_id')}: {text}")
            else:
                lines.append(text)
        lines.append("")
    return "\n".join(lines)


class _JobSummary(str):
    """Distinguish a compacted job from assistant text that quotes the summary header."""


class _MaskedResult(str):
    """Mark results already shortened by this job without reading tool output as a command."""


def mask_old_tool_results(messages: list[dict], keep_rounds: int = BG_MASK_KEEP_ROUNDS) -> tuple[int, int]:
    """Replace long tool results of older job rounds with one line, in place.

    Masking runs in batches. It waits until at least 2 * ``keep_rounds``
    rounds lie between the oldest round with an unmasked long result and the
    newest round, counting both. It then masks down to the newest
    ``keep_rounds``.
    The prompt prefix therefore changes once every ``keep_rounds`` steps, not
    at every step. A result shorter than BG_MASK_MIN_TOKENS stays. The marker
    names the call that produced the result (tool and shortened arguments)
    and keeps the first line of the result, for example
    "Tool shell: Error ...", so the outcome of a call stays visible. A masked result is never changed
    again. Returns the number of results masked by this call and the
    tokens removed.
    """
    start = 3 if len(messages) > 2 and isinstance(messages[2].get("content"), _JobSummary) else 2
    groups = tool_tail_groups(messages[start:])

    def marker_for(msg: dict, calls: dict[str, dict]) -> tuple[str, int] | None:
        """Return a marker and token savings only when masking reduces this message.

        A result stays when it is short, already masked, or when its marker
        would not be shorter. Such a result is not "open", so it never holds
        the batch trigger.
        """
        content = msg.get("content")
        if not isinstance(content, str):
            return None
        # A synthetic result needs its header to stay paired with the call.
        head = "" if msg.get("role") == "tool" else "=== TOOL RESULTS ===\n"
        body = content[len(head):]
        if isinstance(content, _MaskedResult):
            return None
        before = token_count(content)
        if before < BG_MASK_MIN_TOKENS:
            return None
        body_tokens = token_count(body) if head else before
        first_line = token_prefix(body.partition("\n")[0].strip(), BG_MASK_LINE_TOKENS, marker="...") or "(an empty line)"
        call = calls.get(str(msg.get("tool_call_id"))) if msg.get("role") == "tool" else None
        if call is not None:
            what = f"the result of the older call {_call_excerpt(call)}"
        else:
            what = "the tool results of an older step"
        marker = (
            f"{head}{BG_MASK_PREFIX} {what} ({body_tokens:,} tokens) "
            f"is masked to keep the job prompt small. It began: {first_line} "
            "Call it again only if repeating it is safe."
        )
        saved = before - token_count(marker)
        return (marker, saved) if saved > 0 else None

    # No result in the protected tail can open a batch.
    if len(groups) < 2 * keep_rounds:
        return 0, 0
    plans = []
    for index, group in enumerate(groups[: len(groups) - keep_rounds]):
        if not plans and index > len(groups) - 2 * keep_rounds:
            return 0, 0
        calls = {str(call.get("id")): call for call in group[0].get("tool_calls") or []}
        plans.extend((msg, *replacement) for msg in group[1:] if (replacement := marker_for(msg, calls)))
    removed = 0
    for msg, marker, saved in plans:
        removed += saved
        msg["content"] = _MaskedResult(marker)
    return len(plans), removed


def next_prompt_tokens(
    provider_tokens: int | None, messages: list[dict], history_len: int, masked_tokens: int,
    previous_overhead: int, schema_tokens: int,
) -> int:
    """Apply changes to the last provider count, including tools discovered during this step.

    The previous overhead includes both the system prompt and the tool schemas.
    Without provider usage, count the already masked prompt and current schemas once.
    """
    if provider_tokens is None:
        return estimate_job_tokens(messages) + schema_tokens
    overhead = message_tokens(messages[0]) + schema_tokens
    previous = max(0, provider_tokens - masked_tokens + overhead - previous_overhead)
    return previous + estimate_job_tokens(messages[history_len:])


def estimate_job_tokens(messages: list[dict]) -> int:
    """Count the same text and call arguments as foreground tool history."""
    return sum(map(message_tokens, messages))


async def compact_job_messages(
    bot: Any, job: Any, messages: list[dict], *, timeout: float, compaction: int, limit_tokens: int,
    overhead_tokens: int = 0,
) -> tuple[list[dict], int, str]:
    """Replace older job rounds with a model-written summary.

    Keeps the system prompt, the goal and up to BG_COMPACT_KEEP_ROUNDS newest
    rounds, fewer when those rounds alone would reach ``limit_tokens``. Returns
    the new message list, the number of rounds summarized and the summary text. Raises when the
    history has one round, or when the newest round alone or the compacted
    prompt still reaches ``limit_tokens``. ``overhead_tokens`` is the estimated
    size of the tool schemas sent with each step. A fifth of the limit, at most
    16,000 tokens, is reserved for the summary.
    """
    start = 2
    previous = ""
    if len(messages) > 2 and isinstance(messages[2].get("content"), _JobSummary):
        previous = str(messages[2]["content"])
        start = 3
    groups = tool_tail_groups(messages[start:])
    if len(groups) < 2:
        raise RuntimeError(
            f"the history has one step and the prompt reaches the {limit_tokens}-token "
            "compaction limit, so nothing can be compacted"
        )
    head = messages[:2]
    room = limit_tokens - overhead_tokens - min(limit_tokens // 5, 16_000)
    keep = min(BG_COMPACT_KEEP_ROUNDS, len(groups) - 1)
    while keep > 0 and estimate_job_tokens(head + [m for g in groups[-keep:] for m in g]) >= room:
        keep -= 1
    if keep == 0:
        newest = overhead_tokens + estimate_job_tokens(head + groups[-1])
        if newest >= limit_tokens:
            raise RuntimeError(
                f"the newest step alone is about {newest} tokens, at or above the "
                f"{limit_tokens}-token compaction limit"
            )
        keep = 1
    older, kept = groups[:-keep], groups[-keep:]
    request = [
        {"role": "system", "content": JOB_COMPACT_PROMPT},
        {
            "role": "user",
            "content": (
                f"Job goal:\n{messages[1].get('content')}\n\n"
                + (f"Previous summary:\n{previous}\n\n" if previous else "")
                + "Steps to summarize:\n"
                + _render_job_rounds(older)
            ),
        },
    ]
    await bot._acquire_ai_slot(timeout=float(min(timeout, 600)), priority="background", key=job.channel_id)
    try:
        response = await bot._generate_response(request, timeout=timeout)
    except BaseException:
        try:
            await bot._release_ai_slot()
        except Exception as exc:
            logger.warning(
                "background job %s: AI slot release after a failed compaction call failed: %s",
                job.id, exc,
            )
        raise
    await bot._release_ai_slot()
    summary = str(response or "").strip()
    if not summary:
        raise RuntimeError("the compaction call returned no summary text")
    note = {
        "role": "assistant",
        "content": _JobSummary(
            f"{JOB_SUMMARY_HEADER}\nCompaction {compaction}. My older steps of this job are "
            "summarized below; their raw calls and results are no longer in my context.\n\n"
            f"{summary}\n=== END SUMMARY ==="
        ),
    }
    compacted = [messages[0], messages[1], note, *[msg for group in kept for msg in group]]
    after = overhead_tokens + estimate_job_tokens(compacted)
    if after >= limit_tokens:
        raise RuntimeError(
            f"after compaction the prompt is still about {after} tokens, at or above the "
            f"{limit_tokens}-token compaction limit"
        )
    return compacted, len(older), summary


def _short(text: Any, limit: int = 50) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit] or "project"


@dataclass
class BackgroundJob:
    id: str
    guild_id: str
    channel_id: str
    user_id: str
    goal: str
    context: str = ""
    status: str = "queued"  # queued | running | done | error | cancelled
    progress: str = ""
    result: str = ""
    thread_id: str = ""
    thread_error: str = ""
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    provider: JobProvider = JobProvider.MAIN
    model: str | None = None

    @property
    def requested_route(self) -> str:
        """Describe selection, not the endpoint/model that eventually answers."""
        model = _short(self.model, 100) if self.model is not None else "configured"
        model = model.replace("`", "").replace("@", "@\u200b")
        return f"requested {self.provider}, model={model}"


class BackgroundJobManager:
    """Track detached jobs. Discord objects live only in _runtime (memory);
    _jobs (metadata) is what gets persisted."""

    def __init__(
        self,
        data_path: str = "data/background_jobs.json",
        *,
        max_jobs: int | None = None,
        max_per_user: int | None = None,
    ) -> None:
        self.data_path = data_path
        self.max_jobs = max(1, int(max_jobs if max_jobs is not None else os.getenv("DAME_CURIE_BG_JOBS", BG_MAX_JOBS_DEFAULT) or BG_MAX_JOBS_DEFAULT))
        self.max_per_user = max(1, int(max_per_user if max_per_user is not None else os.getenv("DAME_CURIE_BG_PER_USER", BG_MAX_PER_USER_DEFAULT) or BG_MAX_PER_USER_DEFAULT))
        self._jobs: dict[str, BackgroundJob] = {}
        self._runtime: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self.load()

    # ---- persistence ----------------------------------------------------
    def _save(self) -> None:
        try:
            directory = os.path.dirname(self.data_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            payload = {
                jid: asdict(job)
                for jid, job in self._jobs.items()
            }
            tmp = f"{self.data_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump({"jobs": payload}, handle)
            os.replace(tmp, self.data_path)
        except Exception as exc:  # best effort; a job must never die on a write
            logger.warning("background jobs save failed: %s", exc)

    def load(self) -> None:
        try:
            with open(self.data_path, encoding="utf-8") as handle:
                raw = json.load(handle)
        except FileNotFoundError:
            return
        except Exception as exc:
            logger.warning("background jobs load failed (%s); starting empty", exc)
            return
        items = raw.get("jobs") if isinstance(raw, dict) else None
        if not isinstance(items, dict):
            return
        for jid, data in items.items():
            if not isinstance(data, dict):
                continue
            try:
                job = BackgroundJob(
                    id=str(jid),
                    guild_id=str(data.get("guild_id") or ""),
                    channel_id=str(data.get("channel_id") or ""),
                    user_id=str(data.get("user_id") or ""),
                    goal=str(data.get("goal") or "")[:2000],
                    context=str(data.get("context") or "")[:4000],
                    status=str(data.get("status") or "cancelled"),
                    progress=str(data.get("progress") or "")[:2000],
                    result=str(data.get("result") or "")[:8000],
                    thread_id=str(data.get("thread_id") or ""),
                    thread_error=str(data.get("thread_error") or "")[:200],
                    created_at=float(data.get("created_at") or 0.0),
                    finished_at=float(data.get("finished_at") or 0.0),
                    provider=JobProvider(data.get("provider", "main")),
                    model=data.get("model"),
                )
            except (TypeError, ValueError):
                continue
            # A restart kills in-flight work; say so instead of lying.
            if job.status in ("queued", "running"):
                job.status = "cancelled"
                job.progress = "bot restarted while this job was running"
                job.finished_at = time.time()
            self._jobs[job.id] = job
        # History, not archive: keep the recent slice.
        if len(self._jobs) > 50:
            ordered = sorted(self._jobs.values(), key=lambda j: j.created_at)
            for stale in ordered[:-50]:
                self._jobs.pop(stale.id, None)
                self.cleanup_runtime(stale.id)

    # ---- lifecycle ------------------------------------------------------
    def active_count(self) -> int:
        return sum(1 for j in self._jobs.values() if j.status in ("queued", "running"))

    def user_active_count(self, user_id: str) -> int:
        uid = str(user_id or "")
        return sum(
            1
            for j in self._jobs.values()
            if j.status in ("queued", "running") and j.user_id == uid
        )

    def create(
        self,
        *,
        guild_id: Any,
        channel_id: Any,
        user_id: Any,
        goal: str,
        context: str = "",
        provider: JobProvider | str = JobProvider.MAIN,
        model: str | None = None,
    ) -> BackgroundJob:
        provider = JobProvider(provider)
        if provider != JobProvider.MAIN or model is not None:
            raise ValueError("background jobs use the active provider configuration; edit provider/model there")
        goal = str(goal or "").strip()[:2000]
        if not goal:
            raise ValueError("need a goal for the background job")
        if self.user_active_count(str(user_id)) >= self.max_per_user:
            raise RuntimeError("ALREADY_RUNNING: you already have a background job running")
        if self.active_count() >= self.max_jobs:
            raise RuntimeError("ALL_BUSY: all background slots are busy - try again in a bit")
        jid = secrets.token_hex(JOB_ID_BYTES)
        while jid in self._jobs:
            jid = secrets.token_hex(JOB_ID_BYTES)
        job = BackgroundJob(
            id=jid,
            guild_id=str(guild_id or ""),
            channel_id=str(channel_id or ""),
            user_id=str(user_id or ""),
            goal=goal,
            context=str(context or "")[:4000],
            provider=provider,
            model=model,
        )
        self._jobs[jid] = job
        self._save()
        return job

    def get(self, job_id: str) -> BackgroundJob | None:
        return self._jobs.get(str(job_id or "").strip().lower())

    def list_text(self, limit: int = 10, *, guild_id: Any = None) -> tuple[str, list[str]]:
        """Return the job lines and the requester IDs, in order of first appearance.

        The caller puts the requester mentions after the harness block, so they stay clickable.
        """
        if not self._jobs:
            return "no background jobs yet.", []
        gid = str(guild_id or "").strip()
        jobs = [j for j in self._jobs.values() if not gid or j.guild_id == gid]
        if not jobs:
            return "no background jobs in this server yet.", []
        ordered = sorted(jobs, key=lambda j: j.created_at, reverse=True)[: max(1, limit)]
        lines = []
        for job in ordered:
            age = time.strftime("%H:%M", time.localtime(job.created_at)) if job.created_at else "??:??"
            lines.append(f"{job.id} [{job.status}] user {job.user_id} {_short(job.goal, 60)} ({age}; {job.requested_route})")
        return "\n".join(lines), list(dict.fromkeys(str(job.user_id) for job in ordered))

    def cleanup_runtime(self, job_id: str) -> None:
        jid = str(job_id)
        self._runtime.pop(jid, None)

    def attach_runtime(self, job_id: str, **objects: Any) -> None:
        self._runtime[str(job_id)] = dict(objects)

    def runtime(self, job_id: str) -> dict[str, Any]:
        return self._runtime.get(str(job_id), {})

    def track_task(self, job_id: str, task: asyncio.Task) -> None:
        """Keep final delivery and cancellation cleanup visible until the worker actually exits."""
        jid = str(job_id)
        self._tasks[jid] = task

        def finished(completed: asyncio.Task) -> None:
            """Release only this worker's registration after its last awaited operation."""
            if self._tasks.get(jid) is completed:
                self._tasks.pop(jid, None)
                self._runtime.pop(jid, None)

        task.add_done_callback(finished)

    def mark(self, job_id: str, **fields: Any) -> BackgroundJob | None:
        job = self.get(job_id)
        if job is None:
            return None
        for key, value in fields.items():
            if hasattr(job, key):
                setattr(job, key, value)
        if fields.get("status") in ("done", "error", "cancelled") and not job.finished_at:
            job.finished_at = time.time()
        self._save()
        return job

    def cancel(self, job_id: str, *, requester_id: Any = None, is_admin: bool = False) -> tuple[bool, str]:
        job = self.get(job_id)
        if job is None:
            return False, "no such job."
        if job.status not in ("queued", "running"):
            return False, f"job `{job.id}` already {job.status}."
        uid = str(requester_id or "")
        if not is_admin and (not uid or uid != job.user_id):
            return False, "only the job owner (or an admin) can cancel it."
        task = self._tasks.get(job.id)
        if task is not None and not task.done():
            task.cancel()
        self.mark(job.id, status="cancelled", progress="cancelled on request")
        return True, f"job `{job.id}` cancelled."

    async def close(self) -> None:
        """Drain cancelled workers before shutdown closes their shared provider transports."""
        tasks = tuple(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        for job in self._jobs.values():
            if job.status in {"queued", "running"}:
                self.mark(job.id, status="cancelled", progress="bot shutting down")
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def stats(self) -> dict[str, Any]:
        return {
            "tracked": len(self._jobs),
            "active": self.active_count(),
            "max_jobs": self.max_jobs,
            "max_per_user": self.max_per_user,
        }


class SpawnBackgroundTool(Tool):
    """Hand a long task to a detached background job and end the live turn."""

    def get_description(self):
        return (
            "Start a BACKGROUND job for a long task (site build, big research, "
            "multi-step work) and END this turn. The job runs detached and pings "
            "the user when done, so the channel stays free. It shares this foreground "
            "turn's remaining attempt and deadline budget; spawning "
            "does not replenish them. Params: goal (what to build/do, required), context (extra "
            "spec, optional). Uses the configured provider and model. "
            "After calling, reply with send_message: ONE short ack line naming the "
            "job id and requested profile/model - nothing else, no other tools."
        )

    async def execute(
        self, message: Any, goal: str | None = None, context: str | None = None,
        **kwargs: Any,
    ) -> str:
        if JOB_TURN.get():
            return "ALREADY INSIDE a background job - do the work inline with normal tools, do not spawn again."
        bot = getattr(self, "bot", None)
        manager = getattr(bot, "bg_jobs", None) if bot is not None else None
        if manager is None:
            return "ERROR: background jobs are not enabled on this bot. Do the work inline."
        raw_goal = str(goal or kwargs.get("text") or kwargs.get("prompt") or "").strip()
        if not raw_goal:
            raw_goal = str(getattr(message, "content", "") or "").strip()[:500]
        if not raw_goal:
            return "ERROR: no goal given. Pass goal='...' describing what to build."
        author = getattr(message, "author", None)
        channel = getattr(message, "channel", None)
        guild = getattr(message, "guild", None)
        try:
            if "provider" in kwargs or "model" in kwargs:
                raise ValueError("provider/model selection is not available to tools; use the provider configuration")
            job = manager.create(
                guild_id=getattr(guild, "id", "") or "",
                channel_id=getattr(channel, "id", "") or "",
                user_id=getattr(author, "id", "") or "",
                goal=raw_goal,
                context=str(context or kwargs.get("details") or "")[:4000],
            )
        except (ValueError, RuntimeError) as exc:
            text = str(exc)
            if text.startswith("ALREADY_RUNNING:"):
                return (
                    "A background job is ALREADY RUNNING for this user - do not start another. "
                    "Reply NOW with send_message: ONE short ack line and NOTHING else."
                )
            if text.startswith("ALL_BUSY:"):
                return f"COULD NOT START background job ({text[len('ALL_BUSY:'):].strip()}). Do the work inline instead."
            return f"COULD NOT START background job: {text} Report this selection error; do not silently use another route."
        manager.attach_runtime(job.id, message=message, channel=channel)
        try:
            task = _spawn_background(run_background_job(bot, job.id))
            manager.track_task(job.id, task)
        except RuntimeError as exc:
            capture_incident(
                "jobs", "Background job launch failed", exception=exc,
                context={"job_id": job.id, "guild_id": job.guild_id, "channel_id": job.channel_id, "user_id": job.user_id},
            )
            manager.mark(job.id, status="error", progress=f"could not launch: {exc}")
            return f"ERROR launching background job `{job.id}`: {exc} Do the work inline."
        return (
            f"Background job `{job.id}` started for '{_short(raw_goal, 80)}' ({job.requested_route}). "
            f"Reply NOW with send_message: ONE short ack line naming job `{job.id}` "
            f"and '{job.requested_route}', then say you'll ping when done. "
            "NOTHING else. Do not start the work "
            "in this turn - the detached job does it."
        )


def _call_name(call: Any) -> str:
    if isinstance(call, dict):
        name = call.get("name")
        if name:
            return str(name)
        fn = call.get("function")
        if isinstance(fn, dict) and fn.get("name"):
            return str(fn["name"])
    return ""


async def _post_thread(
    thread, text: str, *, context: dict[str, str] | None = None, mention: str = "", reply: str = ""
) -> bool:
    """Post one job message and report whether all of it landed.

    Root, 18 December 2026: harness text goes in code blocks. PUBLIC_ERROR_TEXT stays plain.
    The mention goes before the block, because a mention in a code block does not ping.
    Her reply goes after the block as plain text.
    """
    if thread is None or not text:
        return False
    if text == PUBLIC_ERROR_TEXT:
        messages = [text]
    else:
        _, messages = prepare_delivery(None, str(text), None, code_block=True)
    if mention:
        messages[0] = f"{mention}\n{messages[0]}"
    if reply and len(messages[-1]) + 1 + len(reply) <= 2000:
        messages[-1] += f"\n{reply}"
    elif reply:
        messages.append(reply)
    try:
        for content in messages:
            await thread.send(content)
    except Exception as exc:
        capture_incident(
            "jobs", "Background job message delivery failed", exception=exc,
            details="Unsent job message:\n" + "\n".join(messages) + "\n" + str(getattr(exc, "text", "") or ""), context=context,
        )
        logger.debug("background job thread post failed: %s", type(exc).__name__)
        return False
    return True


def background_messages(
    bot: DameCurieBot, job: BackgroundJob, message: Message, platform: str,
) -> list[dict[str, str]]:
    """Use canonical identity and only the origin's configured server prompt."""
    server_id = str(message.guild.id) if message.guild else "DM"
    server_prompt = bot.memory.get_server_prompt(server_id)
    system_parts = [f"Core personality: {bot._get_personality()}"]
    if server_prompt:
        if len(server_prompt.encode("utf-8")) > SERVER_PROMPT_MAX_BYTES:
            system_parts.append(
                "Stored server prompt omitted from model context: it exceeds the 16 KiB UTF-8 limit. "
                f"An admin can export it with {bot.command_prefix}longprompt and replace it with a bounded prompt."
            )
        else:
            system_parts.append(f"Server-specific instructions: {server_prompt}")
    system_parts.append(bot._tool_system_prompt(platform, message=message, content=job.goal))
    system_parts.append(
        f"You are working on background job `{job.id}`. The user was already "
        "told the work is running. Complete the goal with the available tools; "
        "do not spawn another background job. Preserve actor authorization and "
        "configured tool/platform restrictions. Keep intermediate chatter out of the main channel "
        "- progress goes to the job thread. End with a concise summary of the "
        "result and relevant URLs, if any.\n"
        "Website authoring uses shell writes to local files. An external "
        "automatic publisher mirrors those files; do not start local hosting "
        "or administer the remote server."
    )
    return [
        {"role": "system", "content": "\n\n".join(part for part in system_parts if part)},
        {
            "role": "user",
            "content": (
                f"Background job `{job.id}` from <@{job.user_id}>: {job.goal}"
                + (f"\nContext: {job.context}" if job.context else "")
                + "\nDo it now."
            ),
        },
    ]


async def run_background_job(bot: Any, job_id: str) -> None:
    """Detached worker: full tool loop on extended budgets, then deliver.

    Never raises: every failure mode ends with the job marked and (when
    possible) a friendly message to the requester.
    """
    # This task inherits the spawning turn's context. A detached job is not part
    # of that turn, so its deliveries must never join the turn's input record.
    TURN_INPUT.set("")
    manager = getattr(bot, "bg_jobs", None)
    job = manager.get(job_id) if manager is not None else None
    if job is None:
        capture_incident("jobs", "Background job vanished before start", context={"job_id": str(job_id)})
        logger.warning("background job %s vanished before start", job_id)
        return
    job_context = {
        "job_id": job.id, "guild_id": job.guild_id,
        "channel_id": job.channel_id, "user_id": job.user_id,
    }
    partial_tool_results: list[str] = []
    rt = manager.runtime(job.id)
    orig_message = rt.get("message")
    channel = rt.get("channel")
    if channel is None and orig_message is not None:
        channel = getattr(orig_message, "channel", None)
    origin_error = None
    if channel is None:
        try:
            channel = bot.get_channel(int(job.channel_id))
        except Exception as exc:
            origin_error = exc
            capture_incident("jobs", "Background origin lookup failed", exception=exc, context=job_context)
        if channel is None:
            try:
                channel = await bot.fetch_channel(int(job.channel_id))
            except Exception as exc:
                origin_error = exc
                capture_incident("jobs", "Background origin fetch failed", exception=exc, context=job_context)

    def _notice(
        text: str, exception: BaseException | None, replied: bool,
        where: str = "The channel", thread_replied: bool = False,
    ) -> None:
        # Root, 13 December 2026: her next prompt in the origin channel names the cause.
        if exception is not None:
            # The cause repeats the exception text. One copy keeps the type inside the notice limit.
            text = text.removesuffix(f": {exception}")
            if text == str(exception):
                text = "the job stopped"
        notice = f"Background job {job.id} failed: {redact_sensitive_text(text).rstrip('.')}."
        if exception is not None:
            notice += f" Cause: {describe_failure(exception)}."
        notice += f" {where} got an error reply." if replied else f" {where} got no error reply."
        if thread_replied:
            notice += " The job thread got an error reply."
        bot._failure_notices.record(job.channel_id, notice)

    async def _fail(
        text: str, exception: BaseException | None = None, *, partial: str = "", reply_in_thread: bool = False,
    ) -> None:
        capture_incident(
            "jobs", "Background job failed", exception=exception,
            details=text + ("\nPartial output:\n" + partial if partial else "")
            + ("\nCompleted tool results:\n" + "\n".join(partial_tool_results) if partial_tool_results else ""),
            context=job_context,
        )
        manager.mark(job.id, status="error", progress=text[:500], result=partial[:8000])
        replied = thread_replied = False
        if (getattr(bot, "_control", {}) or {}).get("error_replies", True):
            if channel is not None:
                replied = await _post_thread(channel, PUBLIC_ERROR_TEXT, context=job_context)
            if reply_in_thread:
                thread_replied = await _post_thread(thread, PUBLIC_ERROR_TEXT, context=job_context)
                thread_replied = thread_replied and thread is not channel
        _notice(text, exception, replied, thread_replied=thread_replied)

    if orig_message is None or channel is None:
        await _fail("lost the origin channel (restart or deleted channel).", origin_error)
        return

    budgets = resolve_job_budgets(getattr(bot, "_control", {}) or {}, getattr(bot, "config", None))
    timeout = int(budgets["timeout_seconds"])
    max_iters = int(budgets["max_iters"])
    compact_at = int(budgets["compact_at_tokens"])
    compactions = 0
    previous_overhead = history_len = masked_tokens = 0
    provider_tokens = None

    manager.mark(job.id, status="running", progress="starting")

    # Progress thread: keeps the origin channel clean while work runs. Discord
    # cannot nest threads, so a job started inside one gets its progress thread
    # in that thread's own parent channel instead of losing it - but only when
    # the bot's own gates allow it to act there. A job started from an
    # explicitly allowed thread whose parent is refused stays in that thread:
    # the allowance is the thread's own, and it is never turned into a new
    # thread or post in the refused parent.
    thread = None
    thread_err = ""
    thread_name = f"build: {_short(job.goal, 40)}"
    parent = getattr(channel, "parent", None)
    try:
        import discord  # local import: no hard dep at module load

        if isinstance(channel, discord.Thread):
            allowed = {str(value) for value in (bot._control.get("allowed_channels", []) or [])}
            blocked = {str(value) for value in (bot._control.get("blocked_channels", []) or [])}
            if parent is None:
                thread_err = "the origin thread's parent channel is unknown"
            elif getattr(parent, "type", None) is discord.ChannelType.forum:
                thread_err = "the origin thread lives in a forum channel"
            elif str(parent.id) in blocked or not bot._channel_allowed(parent, allowed):
                thread_err = "the origin thread's parent channel is not allowed for this bot"
            else:
                thread = await parent.create_thread(
                    name=thread_name,
                    auto_archive_duration=60,
                    type=discord.ChannelType.public_thread,
                )
        elif hasattr(orig_message, "create_thread"):
            thread = await orig_message.create_thread(
                name=thread_name, auto_archive_duration=60
            )
    except Exception as exc:
        capture_incident("jobs", "Background progress thread creation failed", exception=exc, context=job_context)
        thread_err = type(exc).__name__
    if thread is not None:
        manager.mark(job.id, thread_id=str(getattr(thread, "id", "") or ""))
        if not await _post_thread(
            thread,
            f"Job {job.id} running - {_short(job.goal, 120)}\n"
            f"{job.requested_route}.\n"
            f"Job limits: {timeout}s timeout, {max_iters} steps. "
            "An originating foreground budget, if any, still applies. Progress lands here.",
            context=job_context,
            mention=f"<@{job.user_id}>",
        ):
            # A thread whose first post failed carries no progress, and it is
            # not retried for this job: stop advertising it as the progress
            # location rather than linking an empty thread from a "done" job.
            thread_err = "initial progress post failed"
            manager.mark(job.id, thread_id="", thread_error=thread_err)
            thread = None
    if thread is None:
        logger.info("background job %s: no thread (%s)", job.id, thread_err or "DMs have no threads")
        # No thread means the origin channel is the only place this job can
        # report. For a thread origin that is the thread itself, never the
        # parent it was refused from.
        if thread_err and orig_message.guild is not None:
            manager.mark(job.id, thread_error=thread_err)
            if (getattr(bot, "_control", {}) or {}).get("error_replies", True):
                await _post_thread(
                    channel,
                    f"job {job.id} is running, but there is no progress thread ({thread_err}). "
                    "The job continues; its result lands here.",
                    context=job_context,
                )

    try:
        from tool_schemas import TURN_ENDING_TOOL_NAMES
    except Exception:
        TURN_ENDING_TOOL_NAMES = frozenset({"send_message", "no_response", "sleep"})

    platform = "discord"
    try:
        platform = str(bot._message_tool_platform(orig_message) or "discord")
    except Exception:
        pass

    final_text = ""
    # Harness text for the job header. It never goes out as her result.
    harness_note = ""
    final_metrics = None
    succeeded = False
    terminal_failure = None
    failure_text = ""
    unresolved_error = ""
    deadline = time.monotonic() + float(timeout)
    turn = current_foreground_turn()
    timeout_scope = asyncio.timeout_at(turn.deadline if turn is not None else None)
    effective_route = ""
    # Inside the job's own task, so every tool subtask it spawns inherits the
    # value and refuses to spawn another job. The live turn that started this
    # job runs in its own task and is unaffected.
    job_turn_token = JOB_TURN.set(True)
    tool_groups_token = TOOL_GROUPS_CONTEXT.set(set())
    try:
        async with timeout_scope:
            for step in range(max(1, max_iters)):
                if turn is not None and turn.remaining_seconds <= 0:
                    terminal_failure = TurnBudgetExceeded("deadline")
                    failure_text = str(terminal_failure)
                    break
                if time.monotonic() > deadline:
                    manager.mark(job.id, progress=f"time budget ({timeout}s) hit at step {step}")
                    if not final_text:
                        harness_note = "I ran out of time budget - partial work is in the thread."
                    break

                stage = "tool catalog"
                try:
                    openai_tools = list(bot._build_openai_tools(platform, message=orig_message, content=job.goal) or [])
                    openai_tools = [t for t in openai_tools if (t.get("function") or {}).get("name") != _NO_RECURSE_TOOL]
                    custom_tool_calls, provider_tools = bot._select_tool_protocol(openai_tools)
                    stage = "prompt sizing"
                    catalog_tokens = schema_tokens(provider_tools)
                    prompt = background_messages(bot, job, orig_message, platform)
                    if step == 0:
                        messages = prompt
                        estimate = estimate_job_tokens(messages) + catalog_tokens
                        if estimate >= compact_at:
                            raise ValueError(
                                f"the initial prompt needs {estimate} tokens and reaches the "
                                f"{compact_at}-token compaction limit before any step can run"
                            )
                    else:
                        # Discovery can expand the schemas and the system prompt between calls.
                        messages[0] = prompt[0]
                        estimate = next_prompt_tokens(
                            provider_tokens, messages, history_len, masked_tokens, previous_overhead, catalog_tokens
                        )
                    previous_overhead = message_tokens(messages[0]) + catalog_tokens
                except Exception as exc:
                    terminal_failure = exc
                    failure_text = f"{stage} failed at step {step + 1}: {exc}"
                    logger.warning("Job %s failed at step %s: %s. Job %s.", stage, step + 1, bounded_notice(describe_failure(exc)), job.id)
                    break
                known_tool_names = {
                    name for tool in openai_tools
                    if isinstance(name := (tool.get("function") or {}).get("name"), str)
                    and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
                }
                if step and provider_tokens is None:
                    logger.info(
                        "background job %s step %d has no provider token count; estimated %d tokens",
                        job.id, step, estimate,
                    )
                if estimate >= compact_at:
                    try:
                        messages, summarized, summary = await compact_job_messages(
                            bot, job, messages,
                            timeout=float(max(10.0, deadline - time.monotonic())),
                            compaction=compactions + 1,
                            limit_tokens=compact_at,
                            overhead_tokens=catalog_tokens,
                        )
                    except (RuntimeError, ValueError, TypeError, LookupError, AttributeError, OSError, aiohttp.ClientError) as exc:
                        terminal_failure = exc
                        failure_text = f"context compaction failed at step {step}: {exc}"
                        capture_incident("jobs", "Background context compaction failed", exception=exc, context=job_context | {"step": str(step)})
                        break
                    compactions += 1
                    logger.info(
                        "background job %s compaction %d at step %d: about %d input tokens, threshold %d, %d step(s) summarized",
                        job.id, compactions, step, estimate, compact_at, summarized,
                    )
                    await _post_thread(
                        thread,
                        f"Context compacted at step {step}: about {estimate} input tokens "
                        f"(threshold {compact_at}). {summarized} older steps are summarized; "
                        "the newest steps are kept word for word.",
                        context=job_context,
                    )
                    for start_at in range(0, len(summary), 1800):
                        if not await _post_thread(thread, summary[start_at:start_at + 1800], context=job_context):
                            logger.error(
                                "background job %s: summary posting stopped at character %d of %d",
                                job.id, start_at, len(summary),
                            )
                            break
                    if time.monotonic() > deadline:
                        manager.mark(job.id, progress=f"time budget ({timeout}s) hit at step {step}")
                        if not final_text:
                            harness_note = "I ran out of time budget - partial work is in the thread."
                        break
                remaining = max(10.0, deadline - time.monotonic())
                try:
                    await bot._acquire_ai_slot(
                        timeout=float(min(remaining, 600)), priority="background", key=job.channel_id
                    )
                except Exception as exc:
                    # The heading comes after the capture, so the incident keeps its job summary.
                    if step == 0:
                        await _fail(f"still waiting on an LLM slot after 10m ({exc}).", exc)
                        logger.warning("Job LLM slot wait failed at step 1: %s. Job %s.", bounded_notice(describe_failure(exc)), job.id)
                        return
                    terminal_failure = exc
                    failure_text = f"LLM slot wait failed at step {step + 1}: {exc}"
                    capture_incident("jobs", "Background LLM slot wait failed", exception=exc, context=job_context | {"step": str(step + 1)})
                    logger.warning("Job LLM slot wait failed at step %s: %s. Job %s.", step + 1, bounded_notice(describe_failure(exc)), job.id)
                    break

                try:
                    response = await bot._generate_response(
                        messages,
                        timeout=min(timeout, remaining),
                        tools=provider_tools,
                        custom_tool_calls=custom_tool_calls,
                    )
                    response_metrics = getattr(response, "metrics", None)
                    provider_tokens = (
                        response_metrics.input_tokens
                        if response_metrics is not None and response_metrics.input_source == "provider"
                        else None
                    )
                    history_len = len(messages)
                    masked_tokens = 0
                    succeeded = True
                except Exception as exc:
                    terminal_failure = exc
                    failure_text = f"generation failed at step {step + 1}: {exc}"
                    capture_incident("jobs", "Background generation failed", exception=exc, context=job_context | {"step": str(step + 1)})
                    logger.warning("Job generation failed at step %s: %s. Job %s.", step + 1, bounded_notice(describe_failure(exc)), job.id)
                    break
                finally:
                    with contextlib.suppress(Exception):
                        await bot._release_ai_slot()
                if response_metrics is not None:
                    actual_model = _short(response_metrics.model, 100).replace("`", "").replace("@", "@\u200b")
                    actual_route = f"{job.provider}/{response_metrics.endpoint}, model={actual_model}"
                    if actual_route != effective_route:
                        await _post_thread(thread, f"Effective response route: {actual_route}", context=job_context)
                        effective_route = actual_route
                try:
                    calls = list(bot._native_calls_from(response) or [])
                except Exception as exc:
                    terminal_failure = exc
                    failure_text = (
                        f"reading tool calls failed at step {step + 1}: {exc}"
                    )
                    capture_incident(
                        "jobs",
                        "Background tool-call read failed",
                        exception=exc,
                        context=job_context | {"step": str(step + 1)},
                    )
                    break
                metrics_kwargs = {"response_metrics": response_metrics} if response_metrics is not None else {}
                if turn is not None and turn.remaining_seconds <= 0:
                    terminal_failure = TurnBudgetExceeded("deadline")
                    failure_text = str(terminal_failure)
                    break
                if not calls:
                    unresolved_error = ""
                    try:
                        cleaned = await bot._dispatch_tool_calls(orig_message, response or "", **metrics_kwargs)
                        final_text = cleaned[0] if isinstance(cleaned, (list, tuple)) else str(cleaned or "")
                        terminal_failure = None
                    except Exception as exc:
                        terminal_failure = exc
                        failure_text = f"final dispatch failed at step {step + 1}: {exc}"
                        capture_incident("jobs", "Background final dispatch failed", exception=exc, context=job_context | {"step": str(step + 1)})
                        final_text = str(response or "")
                    final_text = str(final_text or "").strip()
                    final_metrics = response_metrics if final_text else None
                    break
                names = [_call_name(c) for c in calls]
                try:
                    dispatched = await bot._dispatch_tool_calls(
                        orig_message, response, native_tool_calls=calls, **metrics_kwargs
                    )
                    followups = list(getattr(bot, "_last_native_followup_messages", None) or [])
                    if isinstance(dispatched, (list, tuple)):
                        resp_text = str(dispatched[0] or "")
                        tool_results = list(dispatched[1] or []) if len(dispatched) > 1 else []
                    else:
                        resp_text, tool_results = str(dispatched or ""), []
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    terminal_failure = exc
                    failure_text = f"tool dispatch failed at step {step + 1}: {exc}"
                    capture_incident("jobs", "Background tool dispatch failed", exception=exc, context=job_context | {"step": str(step + 1)})
                    logger.warning("Job tool dispatch failed at step %s: %s. Job %s.", step + 1, bounded_notice(describe_failure(exc)), job.id)
                    messages.append({"role": "assistant", "content": str(response or "")})
                    messages.append({"role": "user", "content": f"=== TOOL RESULTS ===\ntool error: {exc}"})
                    continue
                terminal_failure = None
                partial_tool_results.extend(tool_results)
                safe_names = [name for name in names if name in known_tool_names][:4]
                manager.mark(job.id, progress=f"step {step + 1}: {', '.join(safe_names) or 'tools'}")
                await _post_thread(
                    thread,
                    f"step {step + 1} {', '.join(safe_names) or 'tools'} - {len(calls)} tool call(s), {len(tool_results)} result(s) received",
                    context=job_context,
                )
                # An ending-only batch (e.g. the model wrapped up via send_message)
                # is the finished answer - do not loop for more.
                named = {n for n in names if n}
                unresolved_error = next(
                    (result for result in tool_results if re.match(r"Tool [^:\n]+: Error", result)), ""
                )
                if named and named <= set(TURN_ENDING_TOOL_NAMES) and resp_text.strip() and not unresolved_error:
                    final_text = resp_text.strip()
                    final_metrics = response_metrics if final_text else None
                    break
                if followups:
                    # Copies: masking edits history messages in place.
                    messages.extend(dict(item) for item in followups)
                else:
                    messages.append({"role": "assistant", "content": str(response or "")})
                    messages.append(
                        {"role": "user", "content": "=== TOOL RESULTS ===\n" + "\n".join(tool_results)}
                    )
                if not tool_results:
                    final_text = resp_text.strip()
                    final_metrics = response_metrics if final_text else None
                    break
                final_text = resp_text.strip()
                final_metrics = response_metrics if final_text else None
                try:
                    masked, masked_tokens = mask_old_tool_results(
                        messages, keep_rounds=BG_MASK_KEEP_ROUNDS
                    )
                except (ValueError, AttributeError, TypeError, KeyError) as exc:
                    # A broken call/result pairing or a malformed call: the
                    # job stops with the exact cause, as a failed compaction
                    # does.
                    terminal_failure = exc
                    failure_text = (
                        f"tool-result masking failed at step {step + 1}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    capture_incident("jobs", "Background tool-result masking failed", exception=exc, context=job_context | {"step": str(step + 1)})
                    break
                if masked:
                    logger.info(
                        "background job %s step %d: masked %d older tool result(s), %d tokens",
                        job.id, step + 1, masked, masked_tokens,
                    )
    except TimeoutError as exc:
        if not timeout_scope.expired():
            raise
        terminal_failure = exc
        failure_text = str(TurnBudgetExceeded("deadline"))
    except asyncio.CancelledError:
        manager.mark(job.id, status="cancelled", progress="cancelled on request")
        await _post_thread(thread, f"Job {job.id} cancelled.", context=job_context)
        raise
    finally:
        TOOL_GROUPS_CONTEXT.reset(tool_groups_token)
        JOB_TURN.reset(job_turn_token)
        manager.cleanup_runtime(job.id)

    if terminal_failure is None and unresolved_error:
        limit = "time budget" if time.monotonic() > deadline else "step limit"
        failure_text = f"the job reached its {limit} with an unresolved tool error: {unresolved_error}"
        terminal_failure = RuntimeError(failure_text)
    if terminal_failure is not None or not succeeded:
        await _fail(
            failure_text or final_text or harness_note or "the model never returned anything.", terminal_failure,
            partial=final_text, reply_in_thread=True,
        )
        return

    model_text = str(final_text or "").strip()
    final_text = model_text or harness_note or "Done - details are in the thread."
    manager.mark(job.id, status="done", result=final_text[:8000], progress="done")

    # Deliver: mention the requester in the ORIGIN channel with the data.
    # Direct send - never through ReplyQueue, so nothing else ever waits.
    max_chars = 4000
    try:
        max_chars = max(500, min(int((getattr(bot, "_control", {}) or {}).get("max_response_chars", 4000) or 4000), 1900 * 4))
    except Exception:
        pass
    body = model_text[:max_chars]
    thread_ref = ""
    try:
        thread_ref = getattr(thread, "jump_url", None) or getattr(thread, "mention", "") or ""
    except Exception:
        pass
    # Root, 18 December 2026: the harness header is a code block and her result is plain text.
    # The mention and the thread link stay outside the block, so they ping and link.
    header = f"job {job.id} done ({job.requested_route})" + ("" if body else f". {harness_note or 'Details are in the thread.'}")
    delivery = f"<@{job.user_id}>\n{harness_block(header)}" + (f"\n{body}" if body else "")
    if thread_ref:
        delivery += f"\n{thread_ref}"
    try:
        splitter = getattr(bot, "_split_response", None)
        _, chunks = prepare_delivery(bot, delivery, final_metrics, splitter, platform=platform)
        for chunk in chunks:
            if chunk.strip():
                sent = await channel.send(chunk)
                record_delivery(bot, channel, sent, final_metrics, platform=platform)
    except Exception as exc:
        capture_incident(
            "jobs", "Background final delivery failed", exception=exc,
            details="Undelivered output:\n" + final_text
            + ("\nCompleted tool results:\n" + "\n".join(partial_tool_results) if partial_tool_results else ""),
            context=job_context,
        )
        manager.mark(job.id, status="error", progress=f"delivery failed: {exc}"[:500])
        logger.warning("Job delivery failed: %s. Job %s.", bounded_notice(describe_failure(exc)), job.id)
        replied = False
        if (getattr(bot, "_control", {}) or {}).get("error_replies", True):
            replied = await _post_thread(thread, PUBLIC_ERROR_TEXT, context=job_context)
        _notice(
            "its finished answer could not be delivered", exc, replied,
            "The job thread" if thread is not None and thread is not channel else "The channel",
        )
        return
    finished = f"Finished. {harness_note}" if harness_note and not body else "Finished."
    await _post_thread(thread, finished, context=job_context, reply=body[:1500])
