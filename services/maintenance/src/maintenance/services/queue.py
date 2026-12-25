"""Maintenance's connection to its work queue on NATS JetStream: the tasks, the schedules and the claims on tables.

The chart's stream Job declares the streams, consumers and claims bucket; this module creates none of them.

A commit holds a follow-up for its table, on a subject beside the table's schedule, so a burst of commits makes one pass
and the schedule a pass wrote stands.
"""

import asyncio
import json
import logging
import ssl
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Literal

import nats
from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.errors import Error as NatsError
from nats.js.errors import (
    APIError,
    BucketNotFoundError,
    KeyDeletedError,
    KeyNotFoundError,
    KeyWrongLastSequenceError,
    NoStreamResponseError,
    NotFoundError,
)
from opentelemetry import propagate
from pydantic import BaseModel, Field, ValidationError

from lakehouse.events.bus import BusSettings, is_dialling, pull
from lakehouse.process.supervision import EndProcess, Supervisor, end_process
from maintenance.services.queue_wire import CLAIMS_BUCKET, INBOX_PREFIX, SCHEDULES_STREAM, TASKS_STREAM, HeldKind, Task


if TYPE_CHECKING:
    from nats.js import JetStreamContext
    from nats.js.kv import KeyValue


log = logging.getLogger(__name__)

#: JetStream's error codes for a publish that expects an empty subject and finds a message there (nats-server 2.15.2). A
#: replicated stream answers 10164 while another publish on the subject is still being agreed.
_HELD_ALREADY: Final = frozenset({10071, 10164})
_EXPECT_NOTHING: Final = frozendict({"Nats-Expected-Last-Subject-Sequence": "0"})
#: Seconds a JetStream API request is waited for.
API_TIMEOUT: Final = 10.0
_RECONNECTED_WITHIN_SECONDS: Final = 2.0
#: Together these notice a node that died without closing its connection within 30 s; nats-py's defaults take six minutes.
#: nats-py 2.17.0 then waits up to 30 s for that node to end TLS before it dials another. That can outlast the 60 s ack wait,
#: and a worker whose pass is running then ends, so that its task moves to another.
_PING_INTERVAL: Final = 10.0
_MAX_OUTSTANDING_PINGS: Final = 2


class QueueUnavailableError(RuntimeError):
    """The bus refused or did not answer a request. Safe to ask again."""


class QueueUnreachableError(QueueUnavailableError):
    """The bus did not answer at all, which may pass. A refusal is an answer, and the next would be the same."""


class ClaimsBucketMissingError(RuntimeError):
    """The claims bucket is not on the bus, so no pass can claim its table.

    Do not retry: only the chart's stream Job creates it. The worker ends instead.
    """


class _ApiRefusal(BaseModel):
    """The error a JetStream API answer carries when it refuses a request."""

    error: dict[str, object] | None = None


class _SubjectsState(BaseModel):
    subjects: dict[str, int] = Field(default_factory=dict)


class _SubjectsPage(BaseModel):
    """One page of a stream's subjects, and how many match in all."""

    state: _SubjectsState = Field(default_factory=_SubjectsState)
    total: int = 0


class StreamState(BaseModel):
    """How many messages a stream holds, and when its oldest was stored (year 1 while it holds none)."""

    messages: int = 0
    first_ts: datetime | None = None

    def oldest_seconds(self, now: datetime) -> float:
        """The age of the oldest message at `now`, or 0 while the stream holds none."""
        if not self.messages or self.first_ts is None:
            return 0.0
        return max((now - self.first_ts).total_seconds(), 0.0)


class _StreamInfo(BaseModel):
    state: StreamState = Field(default_factory=StreamState)


class ConsumerState(BaseModel):
    """What a durable consumer still has to deliver, or to have acknowledged."""

    #: Required, so an answer without it is a failed read. Read as 0, it would hide a backlog from the alert.
    num_pending: int
    num_ack_pending: int = 0
    num_redelivered: int = 0


def _carried() -> dict[str, str]:
    """The caller's trace context as message headers."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier


def at_schedule(at: datetime) -> str:
    """The `@at` schedule for `at`, in UTC, rounded up to a whole second.

    Rounded down, it would fire before `at`, and a task that holds itself until `at` would hold itself again at once, over
    and over, until the clock passed it.
    """
    utc = at.astimezone(UTC)
    held = utc.replace(microsecond=0) + (timedelta(seconds=1) if utc.microsecond else timedelta(0))
    return f"@at {held.strftime('%Y-%m-%dT%H:%M:%SZ')}"


async def _standing(claims: KeyValue, key: str, token: str) -> int | None:
    """The revision of the claim on `key` when it holds `token`, or `None` when it is another's or there is none."""
    try:
        entry = await claims.get(key)
    except KeyNotFoundError, KeyDeletedError:
        return None
    return entry.revision if entry.value == token.encode() else None


class TaskQueue:
    """The worker's own connection to the bus, and everything it asks of its queue over it."""

    def __init__(self, client: Client, closing: asyncio.Event, renewing: asyncio.Task[None]) -> None:
        self._client = client
        self._closing = closing
        self._renewing = renewing
        self._js: JetStreamContext = client.jetstream()
        self._claims: KeyValue | None = None

    @classmethod
    async def connect(cls, url: str, presenting: BusSettings, *, name: str, loops: Supervisor, end: EndProcess = end_process) -> TaskQueue:
        """Connect as the bus user `name` with this pod's token, and keep reconnecting through any outage.

        The bus ends each session after `presenting.session_seconds`. A loop reconnects the same client shortly before, so
        the tasks it holds and its subscriptions carry over. nats-py 2.17.0 also reconnects the client by itself from a
        session that ran out. When the bus ends one early, as when it withdraws the user's key, nats-py closes the client
        for good, and the process is ended so that it starts again.

        Args:
            url: The bus.
            presenting: The token to present, the CA the bus is verified against, and how long a session lasts.
            name: The bus user to connect as.
            loops: Keeps the loop that renews the session; if that loop ends, the process does.
            end: Ends the process.

        Raises:
            OSError: The CA bundle could not be read. A token that cannot be read is logged and tried again.
        """
        tls = presenting.trust()
        closing = asyncio.Event()
        clock = asyncio.get_running_loop()
        began = clock.time()
        held: Client | None = None
        # nats-py reports every failed attempt, two seconds apart; an outage is logged once.
        away = False

        async def errored(exc: Exception) -> None:
            nonlocal away
            if tls is not None and presenting.ca_file and isinstance(exc, ssl.SSLCertVerificationError):
                # The bus's CA may have been replaced. nats-py dials with this same context for as long as the process runs,
                # and a context takes no CA away: the one before stays trusted until the process ends.
                with suppress(OSError):
                    tls.load_verify_locations(cafile=presenting.ca_file)
            if held is None or not held.is_connected:
                if away:
                    return
                away = True
            log.warning("maintenance_bus_error", extra={"error": f"{type(exc).__name__}: {exc}"[:300]})

        async def reconnected() -> None:
            nonlocal began, away
            began = clock.time()
            away = False

        async def closed() -> None:
            if not closing.is_set():
                end("maintenance_bus_closed")

        client = await nats.connect(
            servers=[url],
            token=presenting.token,
            tls=tls,
            tls_handshake_first=url.startswith("tls://"),
            name=name,
            max_reconnect_attempts=-1,
            reconnect_time_wait=2,
            ping_interval=_PING_INTERVAL,
            max_outstanding_pings=_MAX_OUTSTANDING_PINGS,
            inbox_prefix=INBOX_PREFIX,
            error_cb=errored,
            reconnected_cb=reconnected,
            closed_cb=closed,
        )
        held = client
        away = False
        began = clock.time()

        async def renew() -> None:
            nonlocal began
            while True:
                due = began + presenting.renew_after_seconds - clock.time()
                if due > 0:
                    await asyncio.sleep(due)
                    continue
                # Counted from now, so a slow reconnect is not asked for again on every turn.
                began = clock.time()
                await client.force_reconnect()

        return cls(client, closing, loops.keep("maintenance-bus-session", renew))

    async def enqueue(self, task: Task, *, carried: Mapping[str, str] | None = None) -> bool:
        """Put `task` on the queue, or return `False` when the same task is already queued or running.

        Args:
            task: The task.
            carried: Trace headers to send in place of the caller's own.

        Raises:
            QueueUnavailableError: The bus refused the publish for another reason, or did not answer it.
        """
        try:
            headers = {**_EXPECT_NOTHING, **(_carried() if carried is None else carried)}
            await self._js.publish(task.subject("task"), task.model_dump_json().encode(), stream=TASKS_STREAM, headers=headers)
        except APIError as exc:
            if exc.err_code in _HELD_ALREADY:
                return False
            raise QueueUnavailableError(f"the queue refused {task.subject('task')}: {exc}") from exc
        except (NatsError, TimeoutError) as exc:
            raise QueueUnreachableError(f"the bus did not take {task.subject('task')}: {exc}") from exc
        return True

    async def told(self, msg: Msg, said: bytes, *, within: float) -> bool:
        """Send `said` (a heartbeat, ack, nak or term) for the delivery `msg`; whether the bus answered in `within` seconds.

        An answer alone does not prove the task is still this worker's: the bus also answers for a delivery it has since
        given to another. Only an unbroken run of answers, each within the ack wait the one before restarted, proves it.
        """
        try:
            await self._client.request(msg.reply, said, timeout=within)
        except NatsError, TimeoutError:
            return False
        return True

    async def claim(self, key: str, token: str, *, within: float) -> int | None:
        """Claim `key` for the worker holding `token`, and return the claim's revision, or `None` while another holds it.

        A claim ages out one ack wait after its last renewal. Safe to ask again when an answer was lost: a claim already
        holding `token` is returned.

        Raises:
            ClaimsBucketMissingError: The claims bucket is gone from the bus.
            QueueUnavailableError: The bus did not answer within `within` seconds.
        """
        try:
            claims = await self._bucket()
            return await asyncio.wait_for(self._create(claims, key, token), within)
        except NoStreamResponseError as exc:
            # Either the bucket is gone or its stream has no leader right now; only the first is for good.
            await self._require_claims_stream()
            raise QueueUnavailableError(f"no stream answered the claim on {key}: {exc}") from exc
        except (NatsError, TimeoutError) as exc:
            raise QueueUnavailableError(f"the bus did not answer the claim on {key}: {exc}") from exc

    async def _require_claims_stream(self) -> None:
        """Raise when the bus answers that it holds no claims bucket. A lookup it does not answer decides nothing.

        Raises:
            ClaimsBucketMissingError: The bus holds no claims bucket.
        """
        try:
            await asyncio.wait_for(self._js.stream_info(f"KV_{CLAIMS_BUCKET}"), API_TIMEOUT)
        except NotFoundError as exc:
            raise ClaimsBucketMissingError(f"the bus holds no {CLAIMS_BUCKET} bucket; the chart's stream Job declares it") from exc
        except NatsError, TimeoutError:
            return

    async def renew(self, key: str, token: str, revision: int, *, within: float) -> int | None:
        """Renew this worker's claim on `key` and return its new revision, or `None` when the claim is no longer its own.

        On `None` another worker may already hold the table. Safe to ask again when an answer was lost.

        Raises:
            QueueUnavailableError: The bus did not answer within `within` seconds.
        """
        try:
            claims = await self._bucket()
            return await asyncio.wait_for(self._update(claims, key, token, revision=revision), within)
        except (NatsError, TimeoutError) as exc:
            raise QueueUnavailableError(f"the bus did not answer the renewal of the claim on {key}: {exc}") from exc

    @staticmethod
    async def _create(claims: KeyValue, key: str, token: str) -> int | None:
        try:
            return await claims.create(key, token.encode())
        except KeyWrongLastSequenceError:
            return await _standing(claims, key, token)

    @staticmethod
    async def _update(claims: KeyValue, key: str, token: str, *, revision: int) -> int | None:
        try:
            return await claims.update(key, token.encode(), last=revision)
        except KeyWrongLastSequenceError:
            return await _standing(claims, key, token)

    async def release(self, key: str, token: str, revision: int) -> None:
        """Give up the claim on `key` if it is still this worker's. One the bus does not answer for ages out by itself."""
        try:
            claims = await self._bucket()
            await asyncio.wait_for(self._delete(claims, key, token, revision=revision), API_TIMEOUT)
        except (NatsError, TimeoutError) as exc:
            log.warning("maintenance_claim_kept", extra={"key": key, "error": f"{type(exc).__name__}: {exc}"[:300]})

    @staticmethod
    async def _delete(claims: KeyValue, key: str, token: str, *, revision: int) -> None:
        try:
            await claims.delete(key, last=revision)
        except APIError as exc:
            if exc.err_code not in _HELD_ALREADY:
                raise
            # A renewal whose answer was lost moved the revision on; the claim is still this worker's.
            if (standing := await _standing(claims, key, token)) is not None:
                await claims.delete(key, last=standing)

    async def bind_claims(self) -> None:
        """Look the claims bucket up, so a worker without one never takes a task.

        Raises:
            ClaimsBucketMissingError: The bus holds no such bucket.
            QueueUnavailableError: The bus did not answer.
        """
        try:
            await asyncio.wait_for(self._bucket(), API_TIMEOUT)
        except (NatsError, TimeoutError) as exc:
            raise QueueUnavailableError(f"the bus did not answer the claims bucket's lookup: {exc}") from exc

    async def _bucket(self) -> KeyValue:
        """The claims bucket, looked up once.

        Raises:
            ClaimsBucketMissingError: The bus holds no such bucket.
        """
        if self._claims is None:
            try:
                self._claims = await self._js.key_value(CLAIMS_BUCKET)
            except BucketNotFoundError as exc:
                raise ClaimsBucketMissingError(f"the bus holds no {CLAIMS_BUCKET} bucket; the chart's stream Job declares it") from exc
        return self._claims

    async def schedule_at(self, task: Task, at: datetime) -> None:
        """Queue `task` at `at`, replacing the schedule it had. A time already past fires at once."""
        await self._hold(task, at_schedule(at), held=task.subject("schedule"), fires=task.subject("due"))

    async def schedule_every(self, task: Task, cadence: str) -> None:
        """Queue `task` at every firing of `cadence`, replacing the schedule it had.

        Args:
            task: The task.
            cadence: `@hourly`, `@every 30m`, or a six-field cron expression.
        """
        await self._hold(task, cadence, held=task.subject("schedule"), fires=task.subject("due"))

    async def schedule_first(self, task: Task, at: datetime) -> bool:
        """Queue `task` at `at`, or return `False` and leave the schedule it already has.

        Raises:
            QueueUnavailableError: The bus refused the schedule for another reason, or did not answer it.
        """
        return await self._hold_unless_held(task, at_schedule(at), held=task.subject("schedule"), fires=task.subject("due"))

    async def follow_up(self, task: Task, at: datetime) -> bool:
        """Hold a pass after a commit until `at`, or return `False` when one is held already, which covers this commit too.

        The task's own schedule is left as it is.

        Raises:
            QueueUnavailableError: The bus refused the follow-up for another reason, or did not answer it.
        """
        return await self._hold_unless_held(task, at_schedule(at), held=task.follow_up_subject("schedule"), fires=task.follow_up_subject("due"))

    async def _hold(self, task: Task, when: str, *, held: str, fires: str) -> None:
        """Publish `task` on `held` as a schedule that fires into `fires` at `when`, replacing what `held` holds.

        Raises:
            QueueUnavailableError: The bus refused the schedule, or did not answer it.
        """
        try:
            await self._publish_schedule(task, {"Nats-Schedule": when, "Nats-Schedule-Target": fires}, held=held)
        except APIError as exc:
            raise QueueUnavailableError(f"the queue refused {held}: {exc}") from exc

    async def _hold_unless_held(self, task: Task, when: str, *, held: str, fires: str) -> bool:
        """As `_hold`, but return `False` and leave what `held` holds when it holds a message.

        Raises:
            QueueUnavailableError: The bus refused the schedule for another reason, or did not answer it.
        """
        try:
            await self._publish_schedule(task, {"Nats-Schedule": when, "Nats-Schedule-Target": fires, **_EXPECT_NOTHING}, held=held)
        except APIError as exc:
            if exc.err_code in _HELD_ALREADY:
                return False
            raise QueueUnavailableError(f"the queue refused {held}: {exc}") from exc
        return True

    async def _publish_schedule(self, task: Task, schedule: Mapping[str, str], *, held: str) -> None:
        """Publish `task` on `held` under the `schedule` headers.

        Raises:
            APIError: The bus refused the schedule; its code says why.
            QueueUnreachableError: The bus did not answer.
        """
        try:
            await self._js.publish(held, task.model_dump_json().encode(), stream=SCHEDULES_STREAM, headers={**schedule, **_carried()})
        except APIError:
            raise
        except (NatsError, TimeoutError) as exc:
            raise QueueUnreachableError(f"the bus did not take {held}: {exc}") from exc

    async def held(self, area: Literal["task", "schedule"], kind: HeldKind) -> set[str]:
        """The uuid of every `kind` task that is queued (`task`) or scheduled (`schedule`).

        A one-time schedule is gone from the stream once it fires. Follow-ups are not counted as schedules.

        Raises:
            QueueUnavailableError: The bus refused the read, or did not answer it.
        """
        stream = TASKS_STREAM if area == "task" else SCHEDULES_STREAM
        prefix = f"maintenance.{area}.{kind}."
        found: set[str] = set()
        # One answer names at most 100,000 subjects (nats-server 2.15.2).
        while True:
            page = await self._api(f"$JS.API.STREAM.INFO.{stream}", {"subjects_filter": f"{prefix}*", "offset": len(found)}, _SubjectsPage)
            before = len(found)
            found |= {subject.removeprefix(prefix) for subject in page.state.subjects}
            if not page.state.subjects or len(found) >= page.total:
                return found
            if len(found) == before:
                # The next page would be asked for at the same offset, for ever.
                raise QueueUnavailableError(f"the bus answered {stream}'s subjects with a page that adds nothing to the {before} read of {page.total}")

    async def stream_state(self, stream: str) -> StreamState:
        """What `stream` holds now.

        Raises:
            QueueUnavailableError: The bus refused the read, or did not answer it.
        """
        return (await self._api(f"$JS.API.STREAM.INFO.{stream}", {}, _StreamInfo)).state

    async def consumer_state(self, stream: str, durable: str) -> ConsumerState:
        """What the durable consumer `durable` of `stream` has outstanding now.

        Raises:
            QueueUnavailableError: The bus refused the read, or did not answer it.
        """
        return await self._api(f"$JS.API.CONSUMER.INFO.{stream}.{durable}", {}, ConsumerState)

    async def pulled(self, stream: str, consumer: str, *, wait: float, answered_within: float) -> Msg | None:
        """Pull one message from the durable `consumer` of `stream`, or `None` when the bus has none within `wait` seconds.

        Raises:
            NatsError: The bus ended the pull for another reason, or did not take it.
        """
        return await pull(self._client, stream, consumer, wait=wait, answered_within=answered_within)

    async def _api[M: BaseModel](self, subject: str, body: dict[str, object], answer: type[M]) -> M:
        """Send one JetStream API request and read its answer as `answer`.

        Raises:
            QueueUnavailableError: The bus refused, did not answer, or answered something else.
        """
        try:
            reply = await self._client.request(subject, json.dumps(body).encode(), timeout=API_TIMEOUT)
        except (NatsError, TimeoutError) as exc:
            raise QueueUnreachableError(f"the bus did not answer {subject}: {exc}") from exc
        try:
            refusal = _ApiRefusal.model_validate_json(reply.data)
            read = answer.model_validate_json(reply.data)
        except ValidationError as exc:
            raise QueueUnavailableError(f"the bus answered {subject} with something that is not its answer: {exc}"[:500]) from exc
        if refusal.error:
            raise QueueUnavailableError(f"the bus refused {subject}: {refusal.error}")
        return read

    async def answering(self) -> None:
        """Raise unless the connection to the bus is up.

        A reconnect is waited for up to `_RECONNECTED_WITHIN_SECONDS`, since renewing the session is one.

        Raises:
            QueueUnavailableError: The connection is still down after the wait.
        """
        clock = asyncio.get_running_loop()
        until = clock.time() + _RECONNECTED_WITHIN_SECONDS
        # nats-py raises no event for a reconnect in progress, so its flags are polled.
        while is_dialling(self._client) and clock.time() < until:  # noqa: ASYNC110
            await asyncio.sleep(0.02)
        if not self._client.is_connected:
            raise QueueUnavailableError("the connection to the bus is not up")

    async def close(self) -> None:
        """Send the acknowledgements and publishes in flight, then close the connection. Never raises for a bus that is away."""
        self._closing.set()
        self._renewing.cancel()
        await asyncio.gather(self._renewing, return_exceptions=True)
        try:
            await self._client.drain()
        except NatsError as exc:
            # Raising here would hide the error that ended the caller's block.
            log.warning("maintenance_queue_closed_undrained", extra={"error": f"{type(exc).__name__}: {exc}"[:300]})
            await self._client.close()
