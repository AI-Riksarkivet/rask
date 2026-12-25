"""The rules one replica works maintenance's queue by: when a task is acknowledged, tried again or ended (ADR 0198 §2).

No two passes of one table may run at once. A pass is a thread nothing can stop, so a replica that can no longer tell
whether its task is still its own ends its process.
"""

import asyncio
import json
import logging
import random
import secrets
from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Final, Literal, NoReturn

from lance_namespace import ServiceUnavailableError
from nats.aio.msg import Msg
from nats.errors import Error as NatsError
from opentelemetry import propagate, trace
from opentelemetry.trace import Link, SpanKind
from pydantic import BaseModel, ConfigDict, ValidationError

from lakehouse.process.spans import mark_failed
from lakehouse.process.supervision import FLUSH_SECONDS, EndProcess, end_process, is_panic
from lakehouse.process.turns import loop_turn, turn_failed
from maintenance.core.metrics import (
    ArrivalOutcome,
    record_arrival_settled,
    record_pass_overran,
    record_schedule_not_queued,
    record_store_event_settled,
    record_task_completed,
    record_task_duration,
    record_task_ended,
    record_task_redelivered,
    record_task_retried,
    record_task_wait,
)
from maintenance.services.queue import API_TIMEOUT, QueueUnavailableError, TaskQueue
from maintenance.services.queue_wire import (
    ARRIVALS_CONSUMER,
    ARRIVALS_STREAM,
    DUE_CONSUMER,
    SCHEDULES_STREAM,
    STORE_EVENTS_CONSUMER,
    STORE_EVENTS_STREAM,
    TASK_CONSUMER,
    TASKS_STREAM,
    Task,
)


log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

#: How many seconds one pull waits on an empty queue.
_FETCH_TIMEOUT: Final = 5.0
#: The kinds whose task has a schedule of its own.
_SCHEDULED_KINDS: Final = frozenset({"table", "trash", "orphans"})
#: The kinds that repair the estate from a drift report, and the one claim they share, so they never run at once.
_RECONCILING_KINDS: Final = frozenset({"audit", "scan"})
_RECONCILE_CLAIM: Final = "reconcile"
#: The bound on the delay after a failed delivery: the first, doubled with each delivery up to the ceiling.
_RETRY_FIRST: Final = 15.0
_RETRY_CEILING: Final = 900.0
#: How many seconds a fired follow-up waits for the task holding its table before it asks again.
_FOLLOW_UP_RETRY: Final = 60.0
#: A pass running this many times its bound is taken to be hung, and the replica ends itself.
_HUNG_FACTOR: Final = 2
#: How many seconds before its lease runs out a worker the bus does not answer gives up its task. It must flush its
#: telemetry and be gone in that time.
_VOUCH_MARGIN: Final = 1.0
#: The part of `_VOUCH_MARGIN` kept free after the flush, so the process is gone before another replica gets the task.
_EXIT_RESERVE: Final = 0.5
#: How many seconds pass before the bus is asked again for an answer it did not give.
_VOUCH_RETRY: Final = 1.0


def _carried_by(headers: Mapping[str, str]) -> dict[str, str]:
    """The trace context among `headers`: a fired schedule keeps its held message's headers (nats-server 2.15.2)."""
    return {field: headers[field] for field in propagate.get_global_textmap().fields if field in headers}


def _queued_under(msg: Msg) -> list[Link]:
    """A link to the span `msg`'s task was queued under; none when its headers carry no context.

    A pass queues its table's next pass from inside its own span, so as a parent it would chain every pass of a table
    into one endless trace.
    """
    queued = trace.get_current_span(propagate.extract(msg.headers or {})).get_span_context()
    return [Link(queued)] if queued.is_valid else []


def _record_delivery(task: Task, msg: Msg) -> None:
    """Record how long `task` waited on the queue at its first delivery, and count any later one as a redelivery.

    The message's timestamp is when the stream stored it, so the wait includes any time it was held back (nats-server
    2.15.2). It is the bus's clock and the delivery's is this replica's, so a difference below zero counts as none.
    """
    if (msg.metadata.num_delivered or 1) > 1:
        record_task_redelivered(kind=task.kind)
        return
    record_task_wait(kind=task.kind, seconds=max((datetime.now(UTC) - msg.metadata.timestamp).total_seconds(), 0.0))


def _parsed(msg: Msg) -> Task | None:
    try:
        return Task.model_validate_json(msg.data)
    except ValidationError:
        log.error("maintenance_task_unreadable", extra={"subject": msg.subject})
        return None


#: 15 s doubled six times passes the ceiling, so no more doublings are computed.
_RETRY_DOUBLINGS: Final = 6


def redelivery_delay(delivered: int) -> float:
    """How many seconds pass before the next try after the `delivered`-th failed delivery.

    Drawn at random beneath a bound that doubles with each delivery, so tasks that failed together on one outage do not
    all come back in the same second.
    """
    bound = min(_RETRY_FIRST * 2 ** min(max(delivered - 1, 0), _RETRY_DOUBLINGS), _RETRY_CEILING)
    return random.uniform(0.0, bound)  # noqa: S311 — spreads retries, guards nothing


def _claim_key(task: Task) -> str:
    """The key of the claim a pass of `task` takes.

    A table's orphan check takes the table's own claim, since beside the table's pass it would see a cleanup half done.
    """
    if task.kind in _RECONCILING_KINDS:
        return _RECONCILE_CLAIM
    if task.kind == "orphans":
        return Task(kind="table", uuid=task.uuid).subject("task").removeprefix("maintenance.task.")
    return task.subject("task").removeprefix("maintenance.task.")


def _nak(delay: float) -> bytes:
    """The bytes that ask JetStream to deliver a message again after `delay` seconds."""
    return Msg.Ack.Nak + b" " + json.dumps({"delay": int(delay * 1_000_000_000)}).encode()


class _Lease(BaseModel):
    """How long a running task is this worker's: one ack wait from the last heartbeat the bus answered."""

    #: On this process's monotonic clock.
    until: float
    #: The revision of the claim this pass holds on its table; 0 until it holds one.
    claim: int = 0
    #: What this pass writes as its claim, so it knows the claim as its own when the bus's answer was lost.
    token: str = ""


#: How a hint that was not acknowledged was settled.
type _Unhandled = Literal["retried", "unreadable", "ended"]


class _Said(BaseModel):
    """The log events of one hint lane."""

    model_config = ConfigDict(frozen=True)

    ended: str
    unreadable: str
    retried: str


_STORE_EVENT_SAID: Final = _Said(
    ended="maintenance_store_event_ended",
    unreadable="maintenance_store_event_unreadable",
    retried="maintenance_store_event_retried",
)
_ARRIVAL_SAID: Final = _Said(
    ended="maintenance_arrival_ended",
    unreadable="maintenance_arrival_unreadable",
    retried="maintenance_arrival_retried",
)


class _HintLane[OutcomeT]:
    """One consumer of hints, and how each of its messages is handled, counted and logged."""

    def __init__(
        self,
        *,
        stream: str,
        consumer: str,
        said: _Said,
        handle: Callable[[bytes], Awaitable[OutcomeT]],
        settled: Callable[[OutcomeT | _Unhandled], None],
    ) -> None:
        self.stream = stream
        self.consumer = consumer
        self.said = said
        self.handle = handle
        self.settled = settled


class Worker:
    """What one replica runs: one task at a time off the queue, every fired schedule moved onto it, and the hint lanes.

    A task is acknowledged when its run returns, tried again after a growing delay when it fails, and ended on its last
    delivery. While it runs, two things keep a second pass of its table out:

    - The lease. A heartbeat every `heartbeat_seconds` restarts the consumer's ack wait (`ack_wait_seconds`), after which
      JetStream hands the task to another replica. A worker the bus stops answering ends its process before then.
    - The claim on the table, which outlives the lease. It covers an acknowledgement the network held back and JetStream
      applied after the lease ran out.

    The consumer must allow one delivery more than `max_deliver`. Only a task whose worker died on every delivery reaches
    it, and it is ended without running, after `lost` is called: JetStream keeps a work-queue task that ran out of
    deliveries, and the table could never be queued again (nats-server 2.15.2).

    A loop logs an error of the bus and asks again. It ends on any other error, which should end the process.
    """

    def __init__(
        self,
        queue: TaskQueue,
        *,
        run: Callable[[Task], Awaitable[None]],
        ready: Callable[[], bool],
        heartbeat_seconds: float,
        ack_wait_seconds: float,
        max_deliver: int,
        max_pass_seconds: float,
        retry_ended_seconds: float,
        store_events: Callable[[bytes], Awaitable[int]] | None = None,
        arrivals: Callable[[bytes], Awaitable[ArrivalOutcome]] | None = None,
        end: EndProcess = end_process,
        max_seconds_by_kind: Mapping[str, float] | None = None,
        lost: Callable[[Task], Awaitable[None]] | None = None,
    ) -> None:
        self._queue = queue
        self._exit = end
        self._ending = False
        self._retry_ended = retry_ended_seconds
        self._run = run
        self._lost = lost
        self._store_events = store_events
        self._arrivals = arrivals
        self._ready = ready
        self._heartbeat = heartbeat_seconds
        self._ack_wait = ack_wait_seconds
        if ack_wait_seconds - heartbeat_seconds <= _VOUCH_MARGIN:
            raise ValueError(f"a heartbeat every {heartbeat_seconds} s leaves no time to vouch for a task inside an ack wait of {ack_wait_seconds} s")
        #: The lease of the running pass; `None` between passes.
        self._pass_lease: _Lease | None = None
        self._max_deliver = max_deliver
        self._max_pass = max_pass_seconds
        self._max_by_kind = dict(max_seconds_by_kind or {})
        self._stopping = asyncio.Event()

    def _end_process(self, event: str, *, held_until: float, **extra: object) -> NoReturn:
        """End the process before `held_until`, when another replica may start on the task.

        `_ending` is set first, so `_keep_alive` does not take the exit for a heartbeat that failed.
        """
        self._ending = True
        self._exit(event, flush_seconds=max(0.0, min(FLUSH_SECONDS, held_until - monotonic() - _EXIT_RESERVE)), **extra)

    def stop(self) -> None:
        """Ask every loop to end once it has finished what it is doing."""
        self._stopping.set()

    def stopping(self) -> bool:
        """Whether the worker has been asked to stop."""
        return self._stopping.is_set()

    async def drain(self, loops: Collection[asyncio.Task[None]], seconds: float) -> None:
        """Stop, give `loops` `seconds` to finish, and cancel those that have not.

        If a pass still runs then, the process ends: with its heartbeat gone, another replica would get its task.
        """
        self.stop()
        _, unfinished = await asyncio.wait(loops, timeout=seconds)
        if self._pass_lease is not None:
            self._end_process("maintenance_drain_outrun", held_until=self._pass_lease.until, seconds=seconds)
        for loop in unfinished:
            loop.cancel()
        # The caller closes the connection next, so no loop may still be using it.
        await asyncio.gather(*unfinished, return_exceptions=True)

    async def pause(self, seconds: float) -> None:
        """Wait `seconds`, or less if the worker is asked to stop meanwhile."""
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)
        except TimeoutError:
            return

    async def run_tasks(self) -> None:
        """Run one task at a time until `stop`, taking none while `ready` answers no.

        Each pull needs a subscription of its own. On a shared one, a pull that a reconnect held back could be answered
        while a pass runs, and its task would wait in the client until its ack wait had run out and another replica had
        it. The lease can therefore count from the message's arrival.
        """
        while not self._stopping.is_set():
            if not self._ready():
                await self.pause(_FETCH_TIMEOUT)
                continue
            msg = await self._next(TASKS_STREAM, TASK_CONSUMER)
            if msg is None:
                continue
            received = monotonic()
            await self._safely(self._hand_on(msg, received) if self._hands_on(msg) else self._handle(msg, received), msg)

    async def _next(self, stream: str, consumer: str) -> Msg | None:
        """The next message on `consumer`; `None` when none came in time, or after a pause when the bus refused the pull."""
        try:
            return await self._queue.pulled(stream, consumer, wait=_FETCH_TIMEOUT, answered_within=API_TIMEOUT)
        except NatsError as exc:
            log.warning("maintenance_fetch_failed", extra={"consumer": consumer, "error": f"{type(exc).__name__}: {exc}"[:300]})
            await self.pause(_FETCH_TIMEOUT)
            return None

    def _hands_on(self, msg: Msg) -> bool:
        """Whether to give `msg` back because the worker is stopping.

        Not on its last delivery: JetStream would then never deliver the task again, and keep it on the queue.
        """
        return self._stopping.is_set() and (msg.metadata.num_delivered or 1) < self._max_deliver

    async def _hand_on(self, msg: Msg, received: float) -> None:
        """Give a task back at once, for another replica to run."""
        if (task := _parsed(msg)) is not None:
            _record_delivery(task, msg)
        await self._tell(msg, _nak(0), _Lease(until=received + self._ack_wait))

    async def _handle(self, msg: Msg, received: float) -> None:
        lease = _Lease(until=received + self._ack_wait)
        task = _parsed(msg)
        if task is None:
            await self._tell(msg, Msg.Ack.Term, lease)
            record_task_ended(kind="unreadable")
            return
        _record_delivery(task, msg)
        if (delivered := msg.metadata.num_delivered or 1) > self._max_deliver:
            if self._lost is not None:
                with loop_turn():
                    await self._lost(task)
            await self._end(msg, task, lease, deliveries=delivered, error="every delivery outlived its worker")
            return
        beating = asyncio.create_task(self._keep_alive(msg, task, lease))
        try:
            if not await self._claim(task, lease):
                await self._give_back(msg, task, lease, delivered=delivered)
                return
            self._pass_lease = lease
            claimed = monotonic()
            try:
                await self._traced(msg, task, final=delivered >= self._max_deliver)
            except BaseException as exc:
                # A panic in a native library is a BaseException, and fails the task as an Exception does. Any other
                # BaseException is a request to stop.
                if not (isinstance(exc, Exception) or is_panic(exc)):
                    raise
                await self._retry_or_end(msg, task, exc, lease=lease)
                return
            await self._tell(msg, Msg.Ack.Ack, lease)
            record_task_duration(kind=task.kind, seconds=monotonic() - claimed)
        finally:
            self._pass_lease = None
            # The heartbeat ends before the release, since a renewal in flight would change the revision being released.
            beating.cancel()
            await asyncio.gather(beating, return_exceptions=True)
            if lease.claim:
                await self._queue.release(_claim_key(task), lease.token, lease.claim)
        record_task_completed(kind=task.kind)

    async def _traced(self, msg: Msg, task: Task, *, final: bool) -> None:
        """Run `task` in a trace of its own, whose span is an error only when the run fails on its `final` delivery."""
        attributes = {
            "messaging.system": "nats",
            "messaging.operation.name": "process",
            "messaging.operation.type": "process",
            "messaging.destination.name": TASKS_STREAM,
            "maintenance.task.kind": task.kind,
            "maintenance.task.uuid": task.uuid,
            "maintenance.task.delivery": msg.metadata.num_delivered or 1,
        }
        name = f"process maintenance.task.{task.kind}"
        with tracer.start_as_current_span(
            name, kind=SpanKind.CONSUMER, links=_queued_under(msg), attributes=attributes, record_exception=False, set_status_on_exception=False
        ) as span:
            try:
                await self._run(task)
            except BaseException as exc:
                if final and (isinstance(exc, Exception) or is_panic(exc)):
                    mark_failed(span, type(exc))
                raise

    async def _claim(self, task: Task, lease: _Lease) -> bool:
        """Claim `task`'s table for this pass; `False` when another's claim still stands after one ack wait.

        A worker that died leaves its claim standing for one ack wait after its last renewal. A bus that does not answer
        is asked again for as long as the heartbeat keeps the task.

        Raises:
            ClaimsBucketMissingError: The bus holds no claims bucket.
        """
        key = _claim_key(task)
        lease.token = secrets.token_hex(16)
        until = monotonic() + self._ack_wait
        while True:
            try:
                revision = await self._queue.claim(key, lease.token, within=self._heartbeat)
            except QueueUnavailableError as exc:
                log.warning("maintenance_claim_unanswered", extra={"key": key, "error": str(exc)[:300]})
            else:
                if revision is not None:
                    lease.claim = revision
                    return True
                if monotonic() >= until:
                    log.info("maintenance_claim_held", extra={"key": key})
                    return False
            await asyncio.sleep(_VOUCH_RETRY)

    async def _give_back(self, msg: Msg, task: Task, lease: _Lease, *, delivered: int) -> None:
        """Give back a task whose table another pass holds, to come again after its retry delay.

        On its last delivery it is ended, without counting as a failure, and scheduled anew if its kind has a schedule.
        """
        if delivered < self._max_deliver:
            await self._tell(msg, _nak(redelivery_delay(delivered)), lease)
            return
        log.warning("maintenance_task_given_up_to_its_claim", extra={"subject": msg.subject, "deliveries": delivered})
        await self._tell(msg, Msg.Ack.Term, lease)
        if task.kind not in _SCHEDULED_KINDS:
            return
        try:
            await self._queue.schedule_at(task, datetime.now(UTC) + timedelta(seconds=_FOLLOW_UP_RETRY))
        except QueueUnavailableError as exc:
            log.warning("maintenance_task_end_unscheduled", extra={"subject": msg.subject, "error": str(exc)[:300]})

    async def _keep_alive(self, msg: Msg, task: Task, lease: _Lease) -> None:
        """Renew `lease` until cancelled; end the process if the renewing itself fails, or the pass is hung."""
        try:
            await self._beat(msg, task, lease)
        except Exception as exc:
            if self._ending:
                raise
            self._end_process("maintenance_heartbeat_ended", held_until=lease.until, subject=msg.subject, error=f"{type(exc).__name__}: {exc}"[:300])

    async def _beat(self, msg: Msg, task: Task, lease: _Lease) -> NoReturn:
        started = monotonic()
        bound = self._max_by_kind.get(task.kind, self._max_pass)
        warned = False
        while True:
            sent = await self._tell(msg, Msg.Ack.Progress, lease)
            if lease.claim:
                sent = min(sent, await self._renew(task, lease))
            lease.until = sent + self._ack_wait
            await asyncio.sleep(self._heartbeat)
            ran = monotonic() - started
            if not warned and ran > bound:
                warned = True
                record_pass_overran(kind=task.kind)
                log.error("maintenance_task_overran", extra={"subject": msg.subject, "seconds": round(ran)})
            if ran > _HUNG_FACTOR * bound:
                self._end_process("maintenance_task_hung", held_until=lease.until, subject=msg.subject, seconds=round(ran))

    async def _tell(self, msg: Msg, said: bytes, lease: _Lease) -> float:
        """Send `said` (a heartbeat, ack, nak or term) about `msg` until JetStream answers, and return when that one was sent.

        The process ends if none is answered before `lease` runs out. The client holds an unsent ack through a bus cut
        and would send it afterwards, when the task may be another replica's.
        """
        while (left := lease.until - monotonic()) > _VOUCH_MARGIN:
            sent = monotonic()
            if await self._queue.told(msg, said, within=min(self._heartbeat, left - _VOUCH_MARGIN)):
                return sent
            log.warning(
                "maintenance_bus_unanswered",
                extra={"subject": msg.subject, "said": said.split(b" ")[0].decode(), "seconds_left": round(lease.until - monotonic(), 1)},
            )
            await asyncio.sleep(min(_VOUCH_RETRY, max(lease.until - monotonic() - _VOUCH_MARGIN, 0.0)))
        return self._end_process("maintenance_task_lost", held_until=lease.until, subject=msg.subject)

    async def _renew(self, task: Task, lease: _Lease) -> float:
        """Renew this pass's claim until the bus answers, and return when that renewal was sent.

        The process ends if the claim is no longer this worker's, or if no renewal is answered before `lease` runs out.
        """
        key = _claim_key(task)
        while (left := lease.until - monotonic()) > _VOUCH_MARGIN:
            sent = monotonic()
            try:
                revision = await self._queue.renew(key, lease.token, lease.claim, within=min(self._heartbeat, left - _VOUCH_MARGIN))
            except QueueUnavailableError as exc:
                log.warning("maintenance_claim_unanswered", extra={"key": key, "error": str(exc)[:300]})
                await asyncio.sleep(min(_VOUCH_RETRY, max(lease.until - monotonic() - _VOUCH_MARGIN, 0.0)))
                continue
            if revision is None:
                # Another pass may hold the table already, so no time is left to flush telemetry.
                self._end_process("maintenance_claim_lost", held_until=monotonic(), key=key)
            lease.claim = revision
            return sent
        return self._end_process("maintenance_task_lost", held_until=lease.until, key=key)

    async def _retry_or_end(self, msg: Msg, task: Task, exc: BaseException, *, lease: _Lease) -> None:
        """Give a failed task back to be tried after a delay, or end it on its last delivery."""
        delivered = msg.metadata.num_delivered or 1
        error = f"{type(exc).__name__}: {exc}"[:300]
        if delivered >= self._max_deliver:
            await self._end(msg, task, lease, deliveries=delivered, error=error, cause=exc)
            return
        log.warning("maintenance_task_retried", exc_info=exc, extra={"subject": msg.subject, "deliveries": delivered, "error": error})
        record_task_retried(kind=task.kind)
        await self._tell(msg, _nak(redelivery_delay(delivered)), lease)

    async def _end(self, msg: Msg, task: Task, lease: _Lease, *, deliveries: int, error: str, cause: BaseException | None = None) -> None:
        """End `task` as failed, and schedule its next try `retry_ended_seconds` from now if its kind has a schedule.

        Unscheduled, it would be queued again by the next hourly audit, even when it kills its worker every time.
        """
        log.error("maintenance_task_ended", exc_info=cause, extra={"subject": msg.subject, "deliveries": deliveries, "error": error})
        record_task_ended(kind=task.kind)
        await self._tell(msg, Msg.Ack.Term, lease)
        if task.kind not in _SCHEDULED_KINDS:
            return
        try:
            await self._queue.schedule_at(task.ended(), datetime.now(UTC) + timedelta(seconds=self._retry_ended))
        except QueueUnavailableError as exc:
            log.warning("maintenance_task_end_unscheduled", extra={"subject": msg.subject, "error": str(exc)[:300]})

    async def run_due(self) -> None:
        """Move each fired schedule onto the queue until `stop`.

        One for a table that already has a task is dropped, since that task's pass schedules the next. A follow-up waits
        instead: the running pass may have read the table before the commit it follows.
        """
        while not self._stopping.is_set():
            msg = await self._next(SCHEDULES_STREAM, DUE_CONSUMER)
            if msg is not None:
                await self._safely(self._move(msg), msg)

    async def run_store_events(self) -> None:
        """Hand each of the store's change events to `store_events`, which answers how many tables it scheduled, until `stop`."""
        handle = self._store_events
        if handle is None:
            await self._stopping.wait()
            return

        async def held(body: bytes) -> Literal["held", "ignored"]:
            return "held" if await handle(body) > 0 else "ignored"

        await self._run_hints(
            _HintLane(
                stream=STORE_EVENTS_STREAM,
                consumer=STORE_EVENTS_CONSUMER,
                said=_STORE_EVENT_SAID,
                handle=held,
                settled=lambda outcome: record_store_event_settled(outcome=outcome),
            )
        )

    async def run_arrivals(self) -> None:
        """Hand each commit announcement to `arrivals`, which answers the outcome it is counted under, until `stop`."""
        handle = self._arrivals
        if handle is None:
            await self._stopping.wait()
            return
        await self._run_hints(
            _HintLane(
                stream=ARRIVALS_STREAM,
                consumer=ARRIVALS_CONSUMER,
                said=_ARRIVAL_SAID,
                handle=handle,
                settled=lambda outcome: record_arrival_settled(outcome=outcome),
            )
        )

    async def _run_hints[OutcomeT](self, lane: _HintLane[OutcomeT]) -> None:
        """Handle `lane`'s messages one at a time until `stop`.

        One is pulled at a time: a second would wait unread until its ack wait ran out, and go to another replica too.
        A hint only makes a table's pass due sooner, and the table's recheck comes anyway, so losing one is safe. The
        handling settles it by what it raises:

        - `ValueError`: the body is no hint of this lane, and it is ended at once.
        - `OSError`, `QueueUnavailableError` or `ServiceUnavailableError`: it is tried again after a growing delay, and
          ended on its last delivery.
        - Anything else ends the loop.
        """
        while not self._stopping.is_set():
            msg = await self._next(lane.stream, lane.consumer)
            if msg is not None:
                await self._safely(self._on_hint(msg, lane), msg)

    async def _on_hint[OutcomeT](self, msg: Msg, lane: _HintLane[OutcomeT]) -> None:
        delivered = msg.metadata.num_delivered or 1
        if delivered > self._max_deliver:
            log.error(lane.said.ended, extra={"subject": msg.subject, "deliveries": delivered, "error": "every delivery outlived its worker"})
            await msg.term()
            lane.settled("ended")
            return
        try:
            outcome = await lane.handle(msg.data)
        except ValueError as exc:
            log.error(lane.said.unreadable, extra={"subject": msg.subject, "error": str(exc)[:300]})
            await msg.term()
            lane.settled("unreadable")
            return
        except (OSError, QueueUnavailableError, ServiceUnavailableError) as exc:
            await self._retry_or_end_hint(msg, lane, exc, delivered=delivered)
            return
        await msg.ack()
        lane.settled(outcome)

    async def _retry_or_end_hint[OutcomeT](
        self, msg: Msg, lane: _HintLane[OutcomeT], exc: OSError | QueueUnavailableError | ServiceUnavailableError, *, delivered: int
    ) -> None:
        error = f"{type(exc).__name__}: {exc}"[:300]
        if delivered >= self._max_deliver:
            log.error(lane.said.ended, extra={"subject": msg.subject, "deliveries": delivered, "error": error})
            await msg.term()
            lane.settled("ended")
            return
        log.warning(lane.said.retried, extra={"subject": msg.subject, "deliveries": delivered, "error": error})
        await msg.nak(delay=redelivery_delay(delivered))
        lane.settled("retried")

    async def _safely(self, handling: Awaitable[None], msg: Msg) -> None:
        """Run one message's handling; an answer the bus refused is logged, and the message comes again after its ack wait."""
        try:
            await handling
        except NatsError as exc:
            log.warning("maintenance_message_unsettled", extra={"subject": msg.subject, "error": f"{type(exc).__name__}: {exc}"[:300]})

    @loop_turn()
    async def _move(self, msg: Msg) -> None:
        task = _parsed(msg)
        if task is None:
            await msg.term()
            return
        try:
            queued = await self._queue.enqueue(task, carried=_carried_by(msg.headers or {}))
        except QueueUnavailableError as exc:
            log.warning("maintenance_due_not_queued", extra={"subject": msg.subject, "error": f"{type(exc).__name__}: {exc}"[:300]})
            record_schedule_not_queued()
            turn_failed(type(exc))
            await msg.nak(delay=redelivery_delay(msg.metadata.num_delivered or 1))
            return
        if not queued and msg.subject == task.follow_up_subject("due"):
            await msg.nak(delay=_FOLLOW_UP_RETRY)
            return
        await msg.ack()
