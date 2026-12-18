"""Live smoke runtime: one authorized operator input per poll.

Installed by ``bot.setup_hook`` only when ``DAME_CURIE_SMOKE_CONFIG`` is set
and inert when that config says ``enabled: false``. It invents no bot policy: the
injected input goes through ``bot._on_message_impl``, so the allowlist, blacklist,
``bot_enabled`` and sleep windows stay where they already live. An input those
gates drop is recorded as a request that never became a turn, never retried.

Correlation is the notice's own message id, carried by
``response_observability.TURN_INPUT`` into everything the turn spawns. Deliveries
come from ``record_delivery`` and from a wrapper around the client's
``send_message``, which is what catches file and plugin posts; only deliveries in
the target channel count for the receipt. ``completed`` needs more than a
delivery: the turn's own model call has to have returned usable output, and one of
the messages in the receipt has to be model output - posted outside that call and
not one of the bot's own notices. A notice and the "thinking: …" placeholder stay
in the receipt as evidence, with their text, but they are not an answer. The
runtime sets ``bot._turn_observer`` itself; ``bot.py`` never does.

Eligibility to run is the absence of a record, so the record directory *is* the
ledger: a request that has one never runs again, and wiping that directory makes
the requests still in the request directory runnable again. Nothing here promises
otherwise.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import discord

from response_observability import NOTICE_SEND, TURN_INPUT
from smoke_protocol import (
    REPLY_FETCH_LIMIT,
    TERMINAL_STATUSES,
    SmokeProtocolError,
    SmokeRecord,
    SmokeRequest,
    SmokeSettings,
    compose_notice,
    iso_now,
    parse_request,
    read_json_object,
    request_files,
    runtime_state_path,
    status_path,
    write_json_atomic,
)

if TYPE_CHECKING:
    from bot import DameCurieBot

logger = logging.getLogger(__name__)

# How long a cancelled turn is given to actually stop before the runtime says so.
CLEANUP_SECONDS = 5.0

# The whole optional reply readback, not each fetch: it only enriches a record
# that is already terminal.
READBACK_SECONDS = 5.0


def sent_message_id(payload: object) -> str:
    """The created message id from a raw HTTP send result.

    ``HTTPClient.request`` returns the message payload itself and ``Messageable``
    builds the message from it (abc.py:2038 ``data = await
    state.http.send_message(...)``, 2040 ``state.create_message(data=data)``,
    http.py:1197 ``int(data['id'])``). The id is a dict item: reading it as an
    attribute records nothing at all, for every send, text or multipart.
    """
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("id") or "")


@dataclass
class _Turn:
    """One injected input as the observer sees it.

    ``delivered`` holds only acknowledged message IDs observed for the target
    room; ``output`` is the subset not marked as notices and posted while a model
    completion stood. A lost send response cannot supply an ID here.
    ``model_ok`` is the latest own call, ``model_answered`` any of them.
    """

    input_id: str
    channel_id: str
    task: asyncio.Task | None = None
    returned: bool = False
    delivered: list[str] = field(default_factory=list)
    output: list[str] = field(default_factory=list)
    model_ok: bool = False
    model_answered: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)


class _TurnObserver:
    """The synchronous observer ``bot.py`` duck-types on ``bot._turn_observer``.

    ``bot._run_queued_reply`` calls ``start`` and ``finish`` on the turn's own
    task, ``record_delivery`` calls ``delivered`` from wherever a message was
    created, and the generation wrapper calls ``model_result``. Every method here
    is synchronous and non-blocking by contract: an await or a raise in any of
    them would land in the middle of a real reply.
    """

    def __init__(self) -> None:
        self._turns: dict[str, _Turn] = {}
        self.test_message_ids: set[str] = set()

    def open(self, input_id: str, channel_id: str) -> _Turn:
        """Register an input before it is injected, so no turn can outrun it."""
        turn = _Turn(input_id=input_id, channel_id=channel_id)
        self.test_message_ids.add(input_id)
        self._turns[input_id] = turn
        return turn

    def start(self, input_id: str, channel_id: str, task: object) -> object:
        """Mark the input this turn belongs to, inside the turn's own task."""
        token = TURN_INPUT.set(input_id)
        turn = self._turns.get(input_id)
        if turn is not None:
            turn.task = task
        return token

    def _own_turn(self, input_id: str) -> _Turn | None:
        """The open turn, only when its own task is the one calling.

        A background job the turn spawned inherits the input id, and its model call
        is not this answer.
        """
        turn = self._turns.get(input_id)
        if turn is None or turn.done.is_set():
            return None
        if turn.task is not asyncio.current_task():
            return None
        return turn

    def model_result(self, input_id: str, ok: bool) -> None:
        """Record how this input's own latest model call ended.

        Anything but text or a tool call leaves the turn with no model output, so
        what it posts next is a notice about that.
        """
        turn = self._own_turn(input_id)
        if turn is not None:
            turn.model_ok = bool(ok)
            if ok:
                turn.model_answered = True

    def delivered(
        self, input_id: str, channel_id: str, message_id: str, notice: bool = False
    ) -> None:
        """Record one real delivery into this input's own room, once.

        A message the turn posted somewhere else is not part of this receipt: the
        record is evidence for the target channel, and implying more than that
        would overstate what was verified.

        ``notice`` marks a bot notice or a progress placeholder, which are
        deliveries but never output. The same id can arrive twice - a placeholder
        posted as progress and later edited into the reply is reported again by the
        reply path - so an id first seen as progress joins the output then.
        """
        turn = self._turns.get(input_id)
        if turn is None or turn.done.is_set():
            return
        if str(channel_id) != turn.channel_id:
            return
        message_key = str(message_id or "")
        if not message_key:
            return
        self.test_message_ids.add(message_key)
        if message_key not in turn.delivered:
            turn.delivered.append(message_key)
        if notice:
            if message_key in turn.output:
                turn.output.remove(message_key)
        elif turn.model_ok and message_key not in turn.output:
            turn.output.append(message_key)

    def finish(self, input_id: str, channel_id: str, returned: bool, token) -> None:
        """Close the input: late deliveries can no longer join its result."""
        turn = self._turns.get(input_id)
        TURN_INPUT.reset(token)
        if turn is not None:
            turn.returned = bool(returned)
            turn.done.set()

    def discard(self, input_id: str) -> None:
        self._turns.pop(input_id, None)

    def outstanding(self) -> list[_Turn]:
        return list(self._turns.values())


class _NoticeInput:
    """The notice message, standing in as the turn's own input.

    Everything is delegated to the real ``Message`` the bot posted, so the turn
    sees real ids, a real channel and a working ``reply``. Only the author is
    replaced: the permission actor is the configured root operator, which is the
    one substitution the grant calls for, because the actor is not the author of
    the text and must not be claimed to be. ``__dict__`` is kept in the slots so
    the bot can still stash its own per-message bookkeeping on the input.

    ``notice_author`` names the account that really posted the notice, so memory,
    REM and fact extraction attribute the text to the bot that wrote it rather than
    to the operator whose authority the input carries. It is pinned when the proxy
    is built over the real notice and carried through ``_rebind_snapshot``, never
    re-read from a later snapshot: a snapshot can be rebuilt from this proxy, and
    then its author is the permission actor.
    """

    __slots__ = ("_message", "_author", "_notice_author", "__dict__")

    def __init__(self, message, author, notice_author=None) -> None:
        self._message = message
        self._author = author
        self._notice_author = (
            notice_author
            if notice_author is not None
            else getattr(message, "author", None)
        )

    @property
    def author(self):
        return self._author

    @property
    def notice_author(self):
        """The account that posted the real notice this input stands for."""
        return self._notice_author

    def _rebind_snapshot(self, message):
        """The same notice as a fresh fetch, same actor and same poster."""
        return _NoticeInput(message, self._author, self._notice_author)

    def __getattr__(self, name: str):
        return getattr(self._message, name)


class SmokeRuntime:
    """One pending request per poll, delivered to the real bot, recorded once."""

    def __init__(self, bot: DameCurieBot, settings: SmokeSettings) -> None:
        self.bot = bot
        self.settings = settings
        self._observer = _TurnObserver()
        self._poll: asyncio.Task | None = None
        self._stuck: asyncio.Task | None = None
        self._stuck_receipt: tuple[asyncio.Task, _Turn, SmokeRecord, Path] | None = None
        self._http = None
        self._http_send = None
        self._send_wrapper = None
        self._generate_wrapper = None
        self._generate_original = None
        self._observer_original = None
        self._cleanup_lock = asyncio.Lock()
        self._stop_lock = asyncio.Lock()
        self._started = False
        self._stop_requested = False
        self._poll_failure: str | None = None

    async def start(self) -> None:
        """Validate the mounts, then arm observation. A bad setup raises here.

        The environment variable already opted in, so a missing request mount or
        an unwritable status mount fails the bot's own start: a poll loop that
        cannot record results would deliver real operator input and lose it. Both
        directories must already exist - the operator prepares the mounts, and a
        runtime that created its own status directory would be writing its ledger
        somewhere ephemeral that disappears with the container.
        """
        if not self.settings.enabled:
            logger.info("Smoke runtime disabled in %s", self.settings.config_path)
            return
        self._stop_requested = False
        for name, directory in (
            ("requests", self.settings.requests_dir),
            ("status", self.settings.status_dir),
        ):
            if not directory.is_dir():
                raise SmokeProtocolError(f"{name} directory is missing")
        probe = self.settings.status_dir / f".write-probe-{id(self)}"
        write_json_atomic(probe, {"probe": iso_now()})
        probe.unlink()
        self._interrupt_stale()
        try:
            self._observe_sends()
            self._observe_generation()
        except Exception:
            self._unhook()
            raise
        self._observer_original = getattr(self.bot, "_turn_observer", None)
        self.bot._turn_observer = self._observer
        self._poll = asyncio.create_task(self._poll_loop(), name="smoke-poll")
        self._poll.add_done_callback(self._poll_stopped)
        self._started = True
        self._record_runtime_state("running")
        logger.info(
            "Smoke runtime armed: requests %s, status %s, channel %s",
            self.settings.requests_dir,
            self.settings.status_dir,
            self.settings.channel_id,
        )

    async def stop(self) -> None:
        """Stop polling, settle owned inputs, then restore installed hooks."""
        async with self._stop_lock:
            if not self.settings.enabled or not self._started:
                return
            self._stop_requested = True
            poll = self._poll
            poll_settled = True
            if poll is asyncio.current_task():
                poll_settled = False
            elif poll is not None:
                if not poll.done() and not poll.cancelling():
                    poll.cancel()
                if not poll.done():
                    poll_settled = await self._wait_for_settle(poll)
                if poll_settled and self._poll is poll:
                    self._poll = None
            inputs_settled = await self._cleanup_owned_inputs(poll_settled=poll_settled)
            if poll_settled and inputs_settled:
                self._started = False
                if self._poll_failure is None:
                    self._record_runtime_state("stopped")
            elif self._poll_failure is None:
                self._record_runtime_state("stop_unconfirmed")

    async def _cleanup_owned_inputs(self, *, poll_settled: bool = True) -> bool:
        """Cancel exact owned inputs; retain hooks until their settlement is known."""
        async with self._cleanup_lock:
            settled = True
            for turn in self._observer.outstanding():
                removed, registered = self._cancel_input(turn.channel_id, turn.input_id)
                retained = self._stuck_receipt
                task = turn.task or registered
                if task is None and retained is not None and retained[1] is turn:
                    task = retained[0]
                if task is None:
                    confirmed = removed or turn.done.is_set()
                else:
                    confirmed = await self._wait_for_settle(task)
                if not poll_settled and turn.task is None:
                    confirmed = False  # injection can still resume and submit
                if confirmed:
                    if retained is not None and retained[1] is turn:
                        self._reconcile_settled_input(retained)
                        if self._stuck is task:
                            self._stuck = None
                    else:
                        self._observer.discard(turn.input_id)
                else:
                    settled = False
            if settled:
                self._unhook()
            return settled

    def _reconcile_settled_input(
        self, receipt: tuple[asyncio.Task, _Turn, SmokeRecord, Path]
    ) -> None:
        """Refresh the retained receipt once its exact cancelled task is done."""
        _, turn, record, record_path = receipt
        record.returned = turn.returned
        record.delivered_ids = list(turn.delivered)
        record.failure = record.failure.removesuffix("; owned input settlement is unconfirmed")
        record.write(record_path)
        self._observer.discard(turn.input_id)
        self._stuck_receipt = None

    def _unhook(self) -> None:
        """Restore only the hooks still owned by this runtime."""
        if self._http is not None and self._http_send is not None:
            if self._http.send_message is self._send_wrapper:
                self._http.send_message = self._http_send
        self._http = None
        self._http_send = None
        self._send_wrapper = None
        if self._generate_wrapper is not None:
            if self.bot.__dict__.get("_generate_response") is self._generate_wrapper:
                if self._generate_original is None:
                    del self.bot._generate_response
                else:
                    self.bot._generate_response = self._generate_original
            self._generate_wrapper = None
            self._generate_original = None
        if self.bot.__dict__.get("_turn_observer") is self._observer:
            self.bot._turn_observer = self._observer_original
        self._observer_original = None

    # ---- setup ------------------------------------------------------------

    def _interrupt_stale(self) -> None:
        """Close out requests a previous process left non-terminal.

        What such a request already did is unknown, so it is never run again: a
        record exists only after a process accepted it, and that absence is also
        what makes a request eligible, so a restart cannot replay one.
        """
        for path in sorted(self.settings.status_dir.glob("*.json")):
            record = SmokeRecord.from_json(read_json_object(path, "record"))
            if record.notice_id:
                self._observer.test_message_ids.add(record.notice_id)
            self._observer.test_message_ids.update(record.delivered_ids)
            if record.status in TERMINAL_STATUSES:
                continue
            record.status = "interrupted"
            record.failure = (
                "the previous process exited with this request non-terminal; "
                "it was never re-run"
            )
            record.write(path)
            logger.warning("Smoke request %s interrupted", path.stem)

    def _observe_sends(self) -> None:
        """Report every real create, whatever path made it.

        ``record_delivery`` sees the main reply path, the message tool and edits;
        file uploads and plugin posts bypass it. ``send_message`` is wrapped in
        place and its result returned untouched, so what is reported is exactly
        what the SDK returned.
        """
        http = getattr(self.bot, "http", None)
        if http is None:
            raise SmokeProtocolError(
                "bot.http is unavailable; deliveries cannot be observed"
            )
        original = http.send_message
        observer = self._observer

        async def observed_send(channel_id, *args, **kwargs):
            payload = await original(channel_id, *args, **kwargs)
            input_id = TURN_INPUT.get()
            if input_id:
                observer.delivered(
                    input_id,
                    str(channel_id),
                    sent_message_id(payload),
                    NOTICE_SEND.get(),
                )
            return payload

        http.send_message = observed_send
        self._http = http
        self._http_send = original
        self._send_wrapper = observed_send

    def _observe_generation(self) -> None:
        """Report whether this turn's model call produced anything.

        ``bot._generate_response`` is what the reply path awaits for the answer
        and each follow-up, and the one place that tells a turn the model answered
        from a turn a gate or an error answered. The result is a ``ProviderResult``
        (a ``str`` subclass: text is ``str(result)``, calls are
        ``result.tool_calls``), returned untouched, installed on the instance and
        removed by ``stop()``.
        """
        original = getattr(self.bot, "_generate_response", None)
        if not callable(original):
            raise SmokeProtocolError(
                "bot._generate_response is unavailable; whether a turn produced "
                "model output cannot be observed"
            )
        observer = self._observer

        async def observed_generate(messages, **kwargs):
            input_id = TURN_INPUT.get()
            # Pessimistic until this call proves otherwise: what the turn posts
            # while a call fails, or comes back empty, is a notice about that.
            observer.model_result(input_id, False)
            result = await original(messages, **kwargs)
            text = bool(result) and bool(str(result).strip())
            tool_calls = getattr(result, "tool_calls", None)
            observer.model_result(input_id, text or bool(tool_calls))
            return result

        self._generate_original = self.bot.__dict__.get("_generate_response")
        self.bot._generate_response = observed_generate
        self._generate_wrapper = observed_generate

    def _record_runtime_state(self, status: str, failure_type: str = "") -> None:
        """Publish advisory health without claiming worker liveness."""
        payload = {"status": status, "observed_at": iso_now()}
        if failure_type:
            payload["failure_type"] = failure_type
        try:
            write_json_atomic(runtime_state_path(self.settings), payload)
        except OSError as exc:
            logger.error(
                "Smoke runtime health unavailable (%s)", type(exc).__name__
            )

    def _poll_stopped(self, task: asyncio.Task) -> None:
        """Report only an exception that escaped fatal cleanup."""
        if not task.cancelled():
            failure = task.exception()
            if failure is not None:
                logger.error(
                    "Smoke poll cleanup escaped (%s)", type(failure).__name__
                )

    async def _poll_failed(self, exc: Exception) -> None:
        """Fail closed after a fatal poll error, then remove runtime hooks."""
        self._poll_failure = type(exc).__name__
        if self._poll is asyncio.current_task():
            self._poll = None
        logger.error("Smoke poll failed (%s); runtime unavailable", self._poll_failure)
        self._record_runtime_state("failed", self._poll_failure)
        inputs_settled = await self._cleanup_owned_inputs()
        self._stop_requested = True
        self._started = not inputs_settled

    # ---- polling ----------------------------------------------------------

    async def _poll_loop(self) -> None:
        """Poll one request per interval; fatal errors fail-stop the runtime."""
        TURN_INPUT.set("")  # this task is nobody's turn; its posts are not replies
        try:
            while True:
                await asyncio.sleep(self.settings.poll_seconds)
                if self._stop_requested:
                    return
                if self._stuck is not None:
                    if not self._stuck.done():
                        continue
                    receipt = self._stuck_receipt
                    if receipt is not None:
                        if not receipt[0].done():
                            continue
                        self._reconcile_settled_input(receipt)
                    self._stuck = None
                path = self._next_request()
                if path is None:
                    continue
                await self.bot.wait_until_ready()
                if self._stop_requested:
                    return
                await self._handle(path)
                if self._stop_requested:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._poll_failed(exc)

    def _next_request(self) -> Path | None:
        """The oldest request with no record yet, or None.

        Eligibility is the absence of a record, never a set of finished ids in
        memory: a completed request cannot run again, however many arrive behind
        it, and nothing has to be capped or evicted. A status mount that went away
        is refused rather than read as "nothing is done".
        """
        if not self.settings.status_dir.is_dir():
            raise SmokeProtocolError("status directory disappeared")
        for path in request_files(self.settings):
            if not status_path(self.settings, path.stem).exists():
                return path
        return None

    async def _handle(self, path: Path) -> None:
        """One request, from accepted to a terminal record.

        A request the operator deleted before it could be read was withdrawn: no
        record, and the poll loop carries on. Everything else a request can fail at
        is recorded below while status storage is writable; a failed record write
        escapes to the poller's fatal-cleanup boundary.
        """
        request_id = path.stem
        record_path = status_path(self.settings, request_id)
        record = SmokeRecord(
            request_id=request_id, status="accepted", created_at=iso_now()
        )
        turn: _Turn | None = None
        deadline = None
        settled = False
        notice_started = False
        injection_returned = False
        try:
            try:
                raw = read_json_object(path, "request")
            except FileNotFoundError:
                # Withdrawn between discovery and this read: nothing has been
                # accepted for it, so it leaves no record at all. A file that is
                # there but unreadable or malformed falls through to the record
                # below, as it always did.
                return
            request = parse_request(raw, request_id)
            record.created_at = request.created_at
            record.thread_id = request.thread_id
            record.channel_id = request.thread_id or str(self.settings.channel_id)
            record.write(record_path)
            # One deadline for the whole request. Resolving the target, fetching
            # the operator and posting the notice can stall too, and a deadline
            # that only started at the turn would leave those unbounded.
            deadline = asyncio.timeout(request.deadline_seconds)
            async with deadline:
                channel = await self._target_channel(request)
                if self._stop_requested:
                    raise asyncio.CancelledError
                operator = await self._operator()
                if self._stop_requested:
                    raise asyncio.CancelledError
                operator_name = self.settings.operator_name or str(
                    getattr(operator, "display_name", "") or ""
                )
                notice_text = compose_notice(
                    request,
                    operator_name=operator_name,
                    operator_id=self.settings.operator_id,
                    bot_id=int(self.bot.user.id),
                )
                notice_started = True
                notice = await channel.send(notice_text)
                input_id = str(notice.id)
                record.notice_id = input_id
                record.status = "running"
                record.write(record_path)
                if self._stop_requested:
                    raise asyncio.CancelledError
                turn = self._observer.open(input_id, str(channel.id))
                await self.bot._on_message_impl(_NoticeInput(notice, operator))
                injection_returned = True
                if self._stop_requested:
                    raise asyncio.CancelledError
                await turn.done.wait()
            # Normal exit means the observed turn closed; errors and cancellation
            # take their separate recording paths below.
            record.returned = turn.returned
            record.delivered_ids = list(turn.delivered)
            if not turn.returned:
                record.status = "failed"
                record.failure = (
                    "the turn did not return; it raised or was cancelled; IDs record "
                    "confirmed messages only; unacknowledged sends, if any, may "
                    "still have reached Discord"
                )
            elif not record.delivered_ids:
                record.status = "failed"
                record.failure = (
                    "the turn returned with no confirmed delivery ID for a visible reply; "
                    "unacknowledged sends, if any, may still have reached Discord"
                )
            elif turn.output:
                record.status = "completed"
            elif turn.model_answered:
                record.status = "failed"
                record.failure = (
                    "the turn's model call completed but published no reply this "
                    "record could see: the messages in it are progress or notices, "
                    "or the answer was handed to a background edit that had not "
                    "landed; reply_text shows what the channel has"
                )
            else:
                # Notices and the placeholder stay in the receipt: they were
                # really posted, but nothing in them proves a model completion.
                record.status = "failed"
                record.failure = (
                    "the turn's model call did not complete: the messages it "
                    "posted are a bot notice (a sleep gate, a public error) or a "
                    "progress message, not an answer"
                )
            # The outcome reaches disk before the optional readback: a turn that
            # really delivered stays completed even if the readback stalls, fails,
            # or the process stops while it runs.
            record.write(record_path)
            settled = True
            self._observer.discard(turn.input_id)
            if record.delivered_ids:
                # Also when the failure delivered something: that text is what
                # the operator reads to see why the turn was not a pass.
                record.reply_text, record.reply_readback = await self._reply_text(
                    channel, record.delivered_ids
                )
                record.reply_verified = False
                record.write(record_path)
        except (Exception, asyncio.CancelledError) as exc:
            cancelled = isinstance(exc, asyncio.CancelledError)
            if settled:
                # Optional readback cannot rewrite an already terminal outcome.
                if cancelled:
                    raise
                logger.error(
                    "Smoke request %s was recorded before a readback error (%s)",
                    request_id, type(exc).__name__,
                )
                return
            expired = isinstance(exc, TimeoutError) and deadline is not None and deadline.expired()
            if cancelled:
                record.status = "interrupted"
                record.failure = "the smoke runtime stopped while this request was in flight"
            elif expired:
                record.status = "timeout"
                record.failure = "the deadline expired before the bot's message handler was invoked"
            elif isinstance(exc, TimeoutError):
                record.status = "failed"
                record.failure = "an upstream operation timed out"
            elif isinstance(exc, SmokeProtocolError) and turn is None:
                record.status = "rejected"
                record.failure = str(exc)
            else:
                record.status = "failed"
                record.failure = f"{type(exc).__name__}: request processing failed"
            if turn is None:
                if notice_started and not record.notice_id:
                    record.failure += "; notice send started but delivery is unconfirmed"
                record.write(record_path)
            else:
                removed, registered = self._cancel_input(turn.channel_id, turn.input_id)
                task = turn.task or registered
                if expired:
                    if turn.task is not None:
                        record.failure = (
                            "the turn exceeded its deadline; only this input was cancelled; "
                            "already-started sends cannot be retracted"
                        )
                    elif registered is not None:
                        record.failure = "the registered reply task was cancelled before its turn started"
                    elif removed:
                        record.failure = "the input was still waiting in the reply queue and was removed unexecuted"
                    elif injection_returned:
                        record.failure = (
                            "no turn was dispatched for the notice within the deadline; "
                            "the bot's own gates or reply queue dropped it"
                        )
                    else:
                        record.failure = "the notice's dispatch and owned input settlement are unconfirmed"
                record.failure += (
                    "; IDs record confirmed messages only; unacknowledged sends, if "
                    "any, may still have reached Discord"
                )
                failure = record.failure
                record.failure += "; owned input settlement is unconfirmed"
                record.returned = turn.returned
                record.delivered_ids = list(turn.delivered)
                record.write(record_path)
                if task is not None:
                    self._stuck_receipt = (task, turn, record, record_path)
                try:
                    if task is None:
                        confirmed = removed or turn.done.is_set() or injection_returned
                    else:
                        confirmed = await self._wait_for_settle(task)
                finally:
                    record.returned = turn.returned
                    record.delivered_ids = list(turn.delivered)
                    record.write(record_path)
                if confirmed:
                    record.failure = failure
                elif task is None:
                    self._stop_requested = True
                    logger.error(
                        "Smoke request %s stopped polling: its owned input "
                        "settlement is unconfirmed and there was no registered task "
                        "to settle (%s)",
                        request_id,
                        record.status,
                    )
                    self._record_runtime_state("stop_unconfirmed")
                record.write(record_path)
                if confirmed:
                    self._stuck_receipt = None
                    self._observer.discard(turn.input_id)
            if cancelled:
                raise
            if isinstance(exc, TimeoutError) and not expired:
                logger.error("Smoke request %s failed during an upstream timeout", request_id)
            elif not isinstance(exc, SmokeProtocolError):
                logger.error("Smoke request %s failed (%s)", request_id, type(exc).__name__)

    # ---- one request ------------------------------------------------------

    async def _operator(self):
        """The configured permission actor, as a real SDK user.

        The client's own object is preferred over anything invented here, because
        the turn attributes memory and permissions to a real account. The id must
        be an integer, and the actor must not be the bot itself: the bot never
        answers its own message.
        """
        user = self.bot.get_user(self.settings.operator_id)
        if user is None:
            user = await self.bot.fetch_user(self.settings.operator_id)
        if user is None or not isinstance(getattr(user, "id", None), int):
            raise SmokeProtocolError("the configured operator is not a real user id")
        if int(user.id) == int(self.bot.user.id):
            raise SmokeProtocolError(
                "the configured operator is the bot itself; the bot never "
                "answers its own message"
            )
        return user

    async def _target_channel(self, request: SmokeRequest):
        """The approved channel, or a bot-owned thread inside it. Never a DM.

        These scope checks are the only ones here: allowlists, blacklists and the
        rest belong to the bot, which sees the injected input itself.
        """
        channel_id = int(request.thread_id) if request.thread_id else None
        if channel_id is None:
            channel_id = self.settings.channel_id
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            channel = await self.bot.fetch_channel(channel_id)
        if request.thread_id:
            if not isinstance(channel, discord.Thread):
                raise SmokeProtocolError("the requested target is not a thread")
            if str(channel.parent_id) != str(self.settings.channel_id):
                raise SmokeProtocolError(
                    "the thread is not inside the approved smoke channel"
                )
            # ``Thread.owner_id`` is the thread's creator (threads.py:141 slot,
            # 180 int from the payload), which is what "bot-owned" means and what
            # also covers a standalone thread. An owner that cannot be read is out
            # of scope: nothing here is assumed.
            owner_id = getattr(channel, "owner_id", None)
            if not isinstance(owner_id, int) or owner_id != int(self.bot.user.id):
                raise SmokeProtocolError("the thread was not started by the bot")
        if isinstance(channel, discord.DMChannel) or (
            getattr(channel, "guild", None) is None
        ):
            raise SmokeProtocolError(
                "refusing a direct message; the smoke channel must be a guild channel"
            )
        return channel

    async def _wait_for_settle(self, task: asyncio.Task | None) -> bool:
        """Wait up to ``CLEANUP_SECONDS`` for a cancelled task to actually stop.

        An unregistered task is not settlement evidence. A live task that does not
        stop blocks new smoke requests until it is really gone.
        """
        if task is None:
            return False
        if task.done():
            return True
        await asyncio.wait({task}, timeout=CLEANUP_SECONDS)
        if task.done():
            return True
        self._stuck = task
        logger.warning(
            "Smoke runtime: a cancelled task had not stopped after %gs",
            CLEANUP_SECONDS,
        )
        return False

    async def _reply_text(
        self, channel, delivered: list[str]
    ) -> tuple[str, list[str]]:
        """What the delivered messages said, fetched by their exact ids.

        Capped in count and in time - the whole readback gets ``READBACK_SECONDS``,
        not each fetch - because it only enriches a record that is already
        terminal, and it must never hold a request open. Text the harness did not
        fetch itself is text it cannot stand behind, so an id it cannot read is
        recorded as exactly that and never turns a delivery into a failed turn.
        The catch is narrow on purpose: the SDK's own HTTP error and ``OSError``,
        which already covers a fetch that ran out of budget.
        """
        parts = []
        unreadable = []
        expires = asyncio.get_running_loop().time() + READBACK_SECONDS
        for message_id in delivered[:REPLY_FETCH_LIMIT]:
            remaining = expires - asyncio.get_running_loop().time()
            if remaining <= 0:
                unreadable.append(f"{message_id} (readback budget spent)")
                continue
            try:
                async with asyncio.timeout(remaining):
                    message = await channel.fetch_message(int(message_id))
            except (discord.HTTPException, OSError) as exc:
                unreadable.append(f"{message_id} ({type(exc).__name__})")
                continue
            parts.append(str(getattr(message, "content", "") or ""))
        return "\n---\n".join(parts), unreadable

    def _cancel_input(self, channel_id: str, input_id: str) -> tuple[bool, asyncio.Task | None]:
        """Cancel exactly this input and retain its registered task for settlement."""
        queue = getattr(self.bot, "_reply_queue", None)
        if queue is None:
            return False, None
        return queue.cancel_message_with_task(channel_id, input_id)

