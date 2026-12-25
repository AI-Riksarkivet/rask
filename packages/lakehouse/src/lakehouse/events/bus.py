"""The lakehouse's one seam to NATS JetStream: a process's connection, `publish_event`, and the reading of streams.

The process connects as the bus user the chart names and presents its pod's ServiceAccount token on each connect. The
connection is kept by a loop that nothing waits for, so a service starts and serves while the bus is away: a publish then
fails at once, and the event stays where its caller staged it.
"""

import asyncio
import contextlib
import json
import logging
import random
import ssl
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from time import perf_counter
from typing import TYPE_CHECKING, Final, Self

from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.errors import Error as NatsError
from nats.js.api import Header, PubAck
from nats.js.errors import NotFoundError
from opentelemetry import trace
from opentelemetry.trace import Link, Span, SpanKind
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from lakehouse.events.bus_delivery import Delivery, being_cancelled, envelope_of
from lakehouse.events.bus_metrics import create_delivery_series, record_delivery, record_processing, record_publish, record_pull_failed, record_refusal
from lakehouse.events.cloud_events import STRUCTURED_CONTENT_TYPE, TRACE_ATTRIBUTES, CloudEvent, trace_context
from lakehouse.governed.projected_token import read_token_file
from lakehouse.process.correlation import continuing, current_trace_context
from lakehouse.process.health import Dependency
from lakehouse.process.lifecycle import closed_quietly
from lakehouse.process.spans import mark_failed


if TYPE_CHECKING:
    from nats.js import JetStreamContext

    from lakehouse.process.own_threads import ThreadSet
    from lakehouse.process.supervision import Supervisor


log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

#: The size past which an envelope is published and logged as large.
WARN_PAYLOAD_BYTES: Final = 64 * 1024
#: The size past which an envelope is refused, just under JetStream's default `max_payload` of about 1 MiB.
MAX_PAYLOAD_BYTES: Final = 900 * 1024

#: The prefix of a bus user's reply subjects, before the user's name.
_INBOX_PREFIX: Final = "_INBOX_"
#: How long before a session ends it is asked for again: this share of its length, within these bounds. Asking late costs
#: the least when the signer is away, since a session given up early is lost.
_RENEW_SHARE: Final = 0.1
_RENEW_MARGIN_SECONDS: tuple[float, float] = (5.0, 30.0)
#: How long after a session is asked for again a publish waits for the connection to be back.
_RENEWED_WITHIN_SECONDS: Final = 2.0

#: How long nats-py reconnects by itself: this many attempts at each server, this far apart. Then the client closes for
#: good, and the loop opens another.
_RECONNECT_ATTEMPTS: Final = 10
_RECONNECT_WAIT_SECONDS: Final = 2
_CONNECT_TIMEOUT_SECONDS: Final = 2
#: A node that dies without closing its connection is noticed within 30 s; nats-py's defaults take six minutes. Another is
#: dialled up to 30 s later, since nats-py 2.17.0 first waits for the dead one to end TLS, for as long as asyncio allows.
_PING_INTERVAL_SECONDS: Final = 10
_MAX_OUTSTANDING_PINGS: Final = 2
#: The bus's refusal of a subscription, in the lower case nats-py gives the server's text.
_SUBSCRIPTION_REFUSED: Final = "permissions violation for subscription"
#: How many different faults are logged for one outage.
_FAULTS_SAID: Final = 16
#: How long a closing connection waits for the bus to take what was sent, and then for its socket to close.
_CLOSE_SECONDS: Final = 3
#: Marks a disconnection as already logged for this outage.
_DISCONNECTED: Final = "disconnected"
#: The bounds of the random wait between two failed connections, which keeps replicas from asking the bus in step.
_PAUSE_SECONDS: tuple[float, float] = (2.0, 15.0)

_MESSAGING: Final = frozendict({"messaging.system": "nats", "messaging.operation.name": "publish"})
_PROCESSING: Final = frozendict({"messaging.system": "nats", "messaging.operation.name": "process"})
#: The most of an envelope's id a span carries, since its publisher chose it.
_MAX_ID_CHARS: Final = 200

#: How long a follow waits after the bus refused a read.
_PULL_SECONDS: Final = 5.0
#: How often a follow waiting for the next connection looks again while the closed one is still held.
_NEXT_CONNECTION_SECONDS: Final = 0.5
#: How long a readiness read waits for a process's first connection. The health watch gives a read five seconds in all.
_FIRST_CONNECTION_SECONDS: Final = 2.0
#: How long past a pull's own wait the bus has to end it before it is judged gone.
_PULL_ANSWERED_WITHIN_SECONDS: Final = 10.0
#: The status that ends a pull whose wait ran out with no message.
_PULL_EXPIRED: Final = "408"
#: What the reply subject of every delivery begins with. A status has no reply subject.
_ACK_PREFIX: Final = "$JS.ACK."
#: How often a followed subject that held nothing new is read again, and the most messages one read asks for.
_FOLLOW_EVERY_SECONDS: Final = 1.0
_FOLLOW_BATCH: Final = 100
#: The most bytes one batched read asks for; the next read takes up after it. Keep it well under nats-py's pending limit
#: on a subscription (64 MiB), past which messages are dropped.
_BATCH_MAX_BYTES: Final = 8 * 1024 * 1024
#: How long a batched read waits for each answer.
_BATCH_ANSWERED_WITHIN_SECONDS: Final = 5.0
#: The statuses that end a batched read: its end, and nothing held from the sequence asked.
_END_OF_BATCH: Final = "204"
_NOTHING_FOUND: Final = "404"
#: The headers the bus writes on each message of a batched read: its sequence, the one before it in the batch, and its
#: subject.
_SEQUENCE: Final = "Nats-Sequence"
_LAST_SEQUENCE: Final = "Nats-Last-Sequence"
_SUBJECT: Final = "Nats-Subject"
#: JetStream's error code for a read that found no message, as opposed to no stream.
_NO_MESSAGE_FOUND: Final = 10037

#: What a followed subject's messages are handed to, one at a time.
type Follow = Callable[[Delivery], Awaitable[None]]


class Reach(BaseModel):
    """How far a stream's sequences go for a reader of one subject."""

    model_config = ConfigDict(frozen=True)

    #: The sequence of the subject's last message, or the stream's own last sequence where it holds none.
    end: int
    #: The stream's first sequence where the subject holds no message: one past the last sequence of a stream that has
    #: removed every message, since it keeps its sequences. None while the subject holds one.
    emptied_to: int | None = None


class StreamPage(BaseModel):
    """What a stream holds on a subject after a place in it."""

    model_config = ConfigDict(frozen=True)

    #: The messages after the place, in the stream's order.
    messages: list[Delivery]
    #: The sequence of the last message the stream holds on the subject, or the last sequence the stream reached where it
    #: holds none.
    end: int
    #: Whether a message after the place may be gone: retention removed what followed it, or the stream was made again and
    #: ends before it. An empty page whose `end` lies past the place is no gap while the subject holds a message, since a
    #: lagging replica answers so.
    gap: bool

    @staticmethod
    def first_place(after: int, end: int, limit: int, *, oldest: bool = False) -> int | None:
        """The sequence a read after `after` begins behind, or `None` when `after` is past the subject's `end`.

        A new reader (`after` 0) gets the last `limit` messages, or the oldest the stream holds when `oldest` is set.
        """
        if after > end:
            return None
        if after > 0 or oldest:
            return after
        return max(0, end - limit)

    @classmethod
    def of(cls, after: int, reach: Reach, messages: list[Delivery]) -> StreamPage:
        """The page of a read after `after` that found `messages` on a subject reaching `reach`."""
        first = messages[0].sequence if messages else reach.emptied_to
        gap = after > reach.end or (after > 0 and first is not None and first > after + 1)
        return cls(messages=messages, end=max(reach.end, messages[-1].sequence if messages else 0), gap=gap)

    def begun_after(self, after: int) -> int:
        """The place of a reader that asked for what follows `after` and has read none of the page yet.

        That is `after`, or the stream's end when what followed is gone and nothing stands after it.
        """
        return self.end if self.gap and not self.messages else after


class BusUnavailableError(RuntimeError):
    """The bus did not take a publish or answer a read. The event is not delivered."""


class MessageIdTakenError(BusUnavailableError):
    """The stream holds another event under this event's id, so this one is not delivered.

    No publish under the id succeeds until the stream's duplicate window has passed. Other events are not affected.
    """


class BusSettings(BaseSettings):
    """Where the bus is, and the user this process connects as."""

    model_config = SettingsConfigDict(extra="ignore")

    #: One NATS URL, or several separated by commas. Empty for a stack with no bus.
    url: str = Field(default="", alias="RASK_BUS_URL")
    #: The bus user, one subject token, which also ends its inbox prefix.
    user: str = Field(default="", alias="RASK_BUS_USER", pattern=r"^([a-z0-9][a-z0-9-]{0,242})?$")
    #: The file holding this pod's ServiceAccount token for the bus's audience.
    token_file: str = Field(default="", alias="RASK_BUS_TOKEN_FILE")
    #: The CA bundle the bus's certificate chains to; empty for the system's trust store.
    ca_file: str = Field(default="", alias="RASK_BUS_CA_FILE")
    #: How long a session lasts before the bus ends it. It must equal the signer's own setting.
    session_seconds: int = Field(default=300, ge=20, alias="RASK_BUS_SESSION_SECONDS")

    @model_validator(mode="after")
    def _a_bus_names_who_connects(self) -> Self:
        if self.url and not self.user:
            raise ValueError("RASK_BUS_URL names a bus and RASK_BUS_USER names no user to connect to it as")
        if self.url and not self.token_file:
            raise ValueError("RASK_BUS_URL names a bus and RASK_BUS_TOKEN_FILE names no token to present to it")
        return self

    @property
    def inbox_prefix(self) -> str:
        """The prefix of this user's reply subjects. The bus grants it to this user alone."""
        return f"{_INBOX_PREFIX}{self.user}"

    @property
    def renew_after_seconds(self) -> float:
        """How long into a session it is asked for again."""
        low, high = _RENEW_MARGIN_SECONDS
        return self.session_seconds - min(max(self.session_seconds * _RENEW_SHARE, low), high)

    def token(self) -> str:
        """The pod's token as the file holds it now.

        Raises:
            OSError: The file is not there to read, or holds no token.
        """
        try:
            return read_token_file(self.token_file)
        except (PermissionError, UnicodeError) as exc:
            # nats-py 2.17.0 tries again on an OSError that is no PermissionError, and on its own errors. On any other its
            # reconnecting ends without a callback, and the process stays off the bus.
            raise OSError(f"the token file could not be read: {exc}") from exc

    @property
    def servers(self) -> list[str]:
        """Each server's address."""
        return [server.strip() for server in self.url.split(",") if server.strip()]

    @property
    def encrypted(self) -> bool:
        """Whether every server's address is `tls://`."""
        return all(server.startswith("tls://") for server in self.servers)

    def trust(self) -> ssl.SSLContext | None:
        """What the bus's certificate is verified against; `None` for a bus dialled in plaintext.

        Raises:
            OSError: The CA bundle is not there to read.
            ssl.SSLError: It holds no certificate.
        """
        if self.ca_file:
            return ssl.create_default_context(cafile=self.ca_file)
        return ssl.create_default_context() if self.encrypted else None


class _Session(BaseModel):
    """What one client tells the loop that keeps it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    #: Set once the client has closed for good.
    ended: asyncio.Event = Field(default_factory=asyncio.Event)
    #: When the bus last took the client's connect, on the event loop's clock.
    began: float = 0.0


async def _open(settings: BusSettings, session: _Session, *, said: set[str], threads: ThreadSet) -> Client:
    """Connect to the bus as `settings.user`, and return the client once the bus has granted that user's inbox.

    Args:
        settings: Where the bus is, who connects and what it presents.
        session: Told when the bus takes a connect of this client, and when the client has closed for good.
        said: The faults already logged for this outage; new ones are added.
        threads: The threads the CA bundle is read on.

    Raises:
        nats.errors.Error: No server took the connection, or the bus refused the token.
        OSError: The same, from the socket; or the token or the CA bundle is not there to read.
        BusUnavailableError: The bus grants the user no inbox of its own.
    """
    unheard: list[str] = []

    async def errored(exc: Exception) -> None:
        # Called for each failed attempt, seconds apart, so each text is logged once per outage.
        text = f"{type(exc).__name__}: {exc}"[:300]
        if _SUBSCRIPTION_REFUSED in text.lower():
            unheard.append(text)
        if text not in said and len(said) < _FAULTS_SAID:
            said.add(text)
            log.warning("bus_error", extra={"user": settings.user, "error": text})

    async def disconnected() -> None:
        # nats-py also calls this for a client it closes after a failed attempt.
        if _DISCONNECTED not in said:
            said.add(_DISCONNECTED)
            log.warning("bus_disconnected", extra={"user": settings.user})

    async def reconnected() -> None:
        session.began = asyncio.get_running_loop().time()
        said.clear()
        log.info("bus_reconnected", extra={"user": settings.user})

    async def ended() -> None:
        session.ended.set()

    client = Client()
    async with AsyncExitStack() as failed:
        # Releases the socket and tasks of a connect that failed or was cancelled. It must not raise: an error here would
        # replace a cancellation, and the loop would never end.
        failed.push_async_callback(_released, client)
        trust = await threads.run(settings.trust)
        await client.connect(
            servers=settings.servers,
            # The function and not its value: nats-py calls it on every reconnect, when the kubelet may have replaced the
            # token.
            token=settings.token,
            tls=trust,
            # Without this nats-py reads the server's greeting in the clear, where anyone on the path can write it. The server
            # needs `handshake_first` too.
            tls_handshake_first=settings.encrypted,
            name=settings.user,
            inbox_prefix=settings.inbox_prefix,
            allow_reconnect=True,
            max_reconnect_attempts=_RECONNECT_ATTEMPTS,
            reconnect_time_wait=_RECONNECT_WAIT_SECONDS,
            connect_timeout=_CONNECT_TIMEOUT_SECONDS,
            ping_interval=_PING_INTERVAL_SECONDS,
            max_outstanding_pings=_MAX_OUTSTANDING_PINGS,
            error_cb=errored,
            disconnected_cb=disconnected,
            reconnected_cb=reconnected,
            closed_cb=ended,
        )
        await _require_own_inbox(client, settings, unheard)
        failed.pop_all()
    session.began = asyncio.get_running_loop().time()
    return client


async def _require_own_inbox(client: Client, settings: BusSettings, unheard: list[str]) -> None:
    """Raise `BusUnavailableError` when the bus refuses the user its inbox, a refusal the client reports in `unheard`."""
    # Without an inbox the connection looks healthy and every publish waits out its timeout. Two flushes, because nats-py
    # 2.17.0 sends a flush's ping ahead of what is still buffered: only the second one follows the subscription.
    inbox = await client.subscribe(f"{settings.inbox_prefix}.>")
    await client.flush(timeout=_CONNECT_TIMEOUT_SECONDS)
    await client.flush(timeout=_CONNECT_TIMEOUT_SECONDS)
    await inbox.unsubscribe()
    if unheard:
        raise BusUnavailableError(f"the bus grants the user {settings.user} no inbox of its own ({settings.inbox_prefix}.>)")


async def _ended_within(session: _Session, due: float) -> None:
    """Wait up to `due` seconds for `session` to end."""
    with suppress(TimeoutError):
        async with asyncio.timeout(due):
            await session.ended.wait()


def is_dialling(client: Client) -> bool:
    """Whether `client` is making a connection."""
    # nats-py 2.17.0 is reconnecting until the socket is open, and connecting from then until the bus answers the sign-in.
    return client.is_reconnecting or client.is_connecting


async def _released(client: Client) -> None:
    """Close a client whose opening failed. Bounded, since a process that stops must not wait 30 s for a silent peer to end TLS."""
    with suppress(TimeoutError):
        async with asyncio.timeout(_CLOSE_SECONDS):
            await closed_quietly(client.close)


class Bus:
    """This process's one connection to the bus."""

    def __init__(self, settings: BusSettings, threads: ThreadSet) -> None:
        self._settings = settings
        self._threads = threads
        self._client: Client | None = None
        #: Whether this outage's failure to connect has been logged.
        self._reported = False
        #: The bus's own faults logged during this outage.
        self._said: set[str] = set()
        #: Set while a connection is held.
        self._held = asyncio.Event()
        #: Until when, on the event loop's clock, a publish waits for a renewed connection.
        self._renewed_by = 0.0

    async def keep_connected(self) -> None:
        """Hold a connection until cancelled, opening another whenever the one held has closed for good.

        A session is asked for again shortly before it ends, since a publish waits for a renewal and fails while nats-py
        2.17.0 reconnects from an expired one. nats-py closes for good once its attempts are used up, and when the bus ends
        a session early. A bus that is away is tried again after a random pause and logged once per outage.
        """
        while True:
            session = _Session()
            client = await self._opened(session)
            if client is None:
                await asyncio.sleep(random.uniform(*_PAUSE_SECONDS))  # noqa: S311 - spreads replicas, guards nothing
                continue
            self._client = client
            self._reported = False
            self._said.clear()
            self._held.set()
            log.info("bus_connected", extra={"user": self._settings.user})
            await self._kept(client, session)
            self._held.clear()
            log.warning("bus_connection_ended", extra={"user": self._settings.user})

    async def _kept(self, client: Client, session: _Session) -> None:
        """Wait until `client` has closed for good, having it reconnect each time its session nears its end."""
        clock = asyncio.get_running_loop()
        while not session.ended.is_set():
            due = session.began + self._settings.renew_after_seconds - clock.time()
            if due > 0:
                await _ended_within(session, due)
                continue
            # Set now, so a slow reconnect is not asked for again on every turn; the reconnect sets the true start.
            session.began = clock.time()
            # Keeps the client's own drop from being logged as a disconnection.
            self._said.add(_DISCONNECTED)
            self._renewed_by = clock.time() + _RENEWED_WITHIN_SECONDS
            log.info("bus_session_renewing", extra={"user": self._settings.user})
            await client.force_reconnect()

    async def _opened(self, session: _Session) -> Client | None:
        """A connected client, or `None` when the bus gave no connection."""
        try:
            return await _open(self._settings, session, said=self._said, threads=self._threads)
        except (NatsError, OSError) as exc:
            self._report(f"{type(exc).__name__}: {exc}"[:300])
        except Exception as exc:  # noqa: BLE001 - the reconnect loop must outlive any connect fault; no exc_info, as the text and trace may hold the token
            self._report(type(exc).__name__)
        return None

    def _report(self, error: str) -> None:
        """Log once per outage why no connection was opened."""
        if not self._reported:
            log.warning("bus_not_connected", extra={"user": self._settings.user, "error": error})
        self._reported = True

    @property
    def connected(self) -> bool:
        """Whether a connection is held that is neither reconnecting nor closed."""
        return self._connected() is not None

    async def answering(self) -> None:
        """Raise unless the connection is up.

        Waits a short while for the process's first connection, or for one renewing its session, since neither is an
        outage.

        Raises:
            ConnectionError: No connection is held, or the one held is reconnecting or closed.
        """
        if self._client is None:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_FIRST_CONNECTION_SECONDS):
                    await self._held.wait()
        await self._renewed()
        if not self.connected:
            raise ConnectionError("this process is not connected to the bus")

    def _connected(self) -> Client | None:
        client = self._client
        return client if client is not None and client.is_connected else None

    async def _renewed(self) -> None:
        """Wait for a connection that is renewing its session. Any other reconnect is not waited for."""
        clock = asyncio.get_running_loop()
        # nats-py has no event for a reconnect in progress, so its flags are polled.
        while (client := self._client) is not None and is_dialling(client) and clock.time() < self._renewed_by:  # noqa: ASYNC110
            await asyncio.sleep(0.02)

    async def _up(self) -> Client | None:
        """The connection when it is up, after waiting for a renewal."""
        await self._renewed()
        return self._connected()

    async def send(self, topic: str, body: bytes, *, message_id: str, timeout: float) -> None:  # noqa: ASYNC109 - the wait is nats-py's own, handed this bound
        """Publish `body` on `topic` under `message_id` and wait up to `timeout` seconds for the acknowledgement.

        Raises:
            BusUnavailableError: No connection is up, or the bus refused the publish.
            MessageIdTakenError: The stream holds another message under the id.
            TimeoutError: The bus did not acknowledge in time.
        """
        client = await self._up()
        if client is None:
            # nats-py would buffer the publish while reconnecting, and send it after the caller was told it failed.
            raise BusUnavailableError(f"this process is not connected to the bus: {message_id} was not published on {topic}")
        stream = client.jetstream()
        try:
            acknowledged = await stream.publish(
                topic, body, timeout=timeout, headers={Header.MSG_ID.value: message_id, "Content-Type": STRUCTURED_CONTENT_TYPE}
            )
            # Any publisher on the topic can store a message under this id first. The stream then drops this event and
            # still acknowledges it, so a duplicate counts as delivered only when the stored message carries the event.
            if acknowledged.duplicate:
                carried = await _stored_carries(stream, acknowledged, body)
                if carried is None:
                    raise BusUnavailableError(f"the bus no longer holds the message it kept under the id of {message_id} on {topic}: not known delivered")
                if not carried:
                    raise MessageIdTakenError(f"the bus holds another message under the id of {message_id} on {topic}: the event is not delivered")
        except TimeoutError:
            raise
        except NatsError as exc:
            raise BusUnavailableError(f"the bus did not take {message_id} on {topic}: {type(exc).__name__}: {exc}"[:500]) from exc

    async def read(self, stream: str, subject: str, *, after: int, limit: int, oldest: bool = False) -> StreamPage:
        """At most `limit` messages `stream` holds on `subject` after the sequence `after`.

        From `after` 0 these are the last `limit` messages, or the first the stream still holds when `oldest` is set. A
        page may end early; the next one, after its last message, reads the rest.

        Raises:
            BusUnavailableError: No connection is up, or the bus did not answer the read.
        """
        client = await self._up()
        if client is None:
            raise BusUnavailableError(f"this process is not connected to the bus: {subject} was not read")
        try:
            # The end comes from the stream's leader. A replica may lag, and an end behind the reader's place would look
            # like a stream made again.
            reach = await _reach_of(client, stream, subject)
            place = StreamPage.first_place(after, reach.end, limit, oldest=oldest)
            messages = [] if place is None or place >= reach.end else await _stored_from(client, stream, subject, first=place + 1, limit=limit)
        except NatsError as exc:
            raise BusUnavailableError(f"the bus did not answer the read of {subject}: {type(exc).__name__}: {exc}"[:500]) from exc
        return StreamPage.of(after, reach, messages)

    async def follow(self, stream: str, subject: str, handle: Follow) -> None:
        """Hand every message published on `subject` from now on to `handle`, one at a time and in order, until cancelled.

        The stream is read by sequence and the bus keeps no consumer, so every process that follows sees every message.
        After an outage it takes up behind the last message handed on. A message whose handling raises is logged and
        counted, and is not handed on again. A stream that was made again is followed from its first message.
        """
        create_delivery_series(subject, ["taken", "failed"])
        last: int | None = None
        client: Client | None = None
        while True:
            client = await self._connection(after=client)
            last = await self._followed(client, _Followed(stream=stream, subject=subject, last=last), handle)

    async def _connection(self, *, after: Client | None) -> Client:
        """The connection held now, once it is open and another than `after`."""
        while True:
            await self._held.wait()
            client = self._client
            if client is not None and client is not after and not client.is_closed:
                return client
            await asyncio.sleep(_NEXT_CONNECTION_SECONDS)

    async def _followed(self, client: Client, following: _Followed, handle: Follow) -> int | None:
        """Follow on `client` until it has closed for good, and return the place to take up from."""
        last = following.last
        said = ""
        while not client.is_closed:
            try:
                if last is None:
                    last = await _end_of(client, following.stream, following.subject)
                stored = await _stored_from(client, following.stream, following.subject, first=last + 1, limit=_FOLLOW_BATCH)
            except NatsError as exc:
                said = _said_once(said, exc, "bus_follow_failed", subject=following.subject)
                record_pull_failed(following.subject)
                await asyncio.sleep(_PULL_SECONDS)
                continue
            said = ""
            if not stored:
                last = await _place_on(client, following, last)
                await asyncio.sleep(_FOLLOW_EVERY_SECONDS)
                continue
            for delivery in stored:
                last = delivery.sequence
                await _handed_on(delivery, handle)
        return last

    async def close(self) -> None:
        """Close the connection, waiting up to `_CLOSE_SECONDS` for what was sent and as long again for the socket.

        A connection that is not up is closed as it is: every publish was acknowledged or failed before its caller went
        on.
        """
        client, self._client = self._client, None
        if client is None:
            return
        # Keeps this process's own closing from being logged as a disconnection.
        self._said.add(_DISCONNECTED)
        try:
            if client.is_connected:
                await client.flush(timeout=_CLOSE_SECONDS)
        except (NatsError, OSError) as exc:
            log.warning("bus_closed_unflushed", extra={"user": self._settings.user, "error": f"{type(exc).__name__}: {exc}"[:300]})
        finally:
            try:
                async with asyncio.timeout(_CLOSE_SECONDS):
                    await client.close()
            except TimeoutError:
                log.warning("bus_close_abandoned", extra={"user": self._settings.user})


class _Followed(BaseModel):
    """A subject a process follows, and the last sequence it handed on (`None` until the stream's end has been read)."""

    model_config = ConfigDict(frozen=True)

    stream: str
    subject: str
    last: int | None


async def _end_of(client: Client, stream: str, subject: str) -> int:
    """The sequence of the last message on `subject`; 0 for none, or for a stream the bus does not hold."""
    try:
        return (await client.jetstream().get_last_msg(stream, subject)).seq or 0
    except NotFoundError:
        return 0


async def _place_on(client: Client, following: _Followed, last: int) -> int:
    """Where a follow that found nothing after `last` stands: at `last`, or at 0 when the stream was made again.

    A stream made again numbers its messages from 1, and a follower kept at its old place would miss every message until
    the numbers passed it. A read the bus does not answer, or a stream it does not hold, leaves the place as it is.
    """
    try:
        end = (await client.jetstream().get_last_msg(following.stream, following.subject)).seq or 0
    except NotFoundError as exc:
        if exc.err_code != _NO_MESSAGE_FOUND:
            return last
        return 0
    except NatsError:
        return last
    if end >= last:
        return last
    log.warning("bus_follow_began_again", extra={"subject": following.subject, "stream": following.stream, "was_after": last, "holds_to": end})
    return 0


class PullEndedError(NatsError):
    """The bus ended a pull with a status other than finding nothing."""


async def pull(client: Client, stream: str, consumer: str, *, wait: float, answered_within: float = _PULL_ANSWERED_WITHIN_SECONDS) -> Msg | None:
    """The next message of the durable `consumer`, or `None` when none came within `wait` seconds.

    A bus that says nothing for `answered_within` seconds past the wait is judged gone, and the pull also answers `None`.

    Raises:
        PullEndedError: The bus ended the pull with a status other than finding nothing.
        NatsError: The connection took neither the subscription nor the request.
    """
    inbox = client.new_inbox()
    subscription = await client.subscribe(inbox)
    try:
        request = {"batch": 1, "expires": int(wait * 1_000_000_000)}
        await client.publish(f"$JS.API.CONSUMER.MSG.NEXT.{stream}.{consumer}", json.dumps(request).encode(), reply=inbox)
        try:
            # Read until the bus ends the pull. It counts the wait from the request's arrival, so a client that stopped at
            # `wait` could miss a message sent just then, which would return only after the ack wait, a delivery short.
            answer = await subscription.next_msg(timeout=wait + answered_within)
        except TimeoutError:
            return None
    finally:
        await closed_quietly(subscription.unsubscribe)
    # The reply subject tells a message from a status, because the bus writes it. Headers do not: a stored message carries
    # its publisher's, which may include `Status`.
    if answer.reply.startswith(_ACK_PREFIX):
        return answer
    headers = answer.headers or {}
    if headers.get(Header.STATUS) == _PULL_EXPIRED:
        return None
    # nats-py keeps line breaks in the status text.
    said = " ".join(f"{headers.get(Header.STATUS)} {headers.get(Header.DESCRIPTION, '')}".split())
    raise PullEndedError(f"the bus ended a pull on {stream}/{consumer} with {said}"[:300])


def _said_once(said: str, exc: NatsError, event: str, **named: str) -> str:
    """Log `exc` under `event` unless its text is `said`; the text, to pass as `said` next."""
    text = f"{type(exc).__name__}: {exc}"[:300]
    if text != said:
        log.warning(event, extra={**named, "error": text})
    return text


@contextmanager
def processing(subject: str, envelope: Mapping[str, object], *, consumer: str | None = None) -> Generator[Span]:
    """Handle one delivery as a CONSUMER span of the trace it was published under, and record how long it took.

    The span does not record an exception the handling raises; the handler reports it.

    Args:
        subject: The subject the message was published on.
        envelope: The envelope the message carries, or an empty mapping for a body that is none.
        consumer: The durable consumer the delivery was taken from; `None` for a followed subject.
    """
    started = perf_counter()
    attributes = {**_PROCESSING, "messaging.destination.name": subject}
    if consumer is not None:
        attributes["messaging.consumer.group.name"] = consumer
    # Only a string id is rendered. `str` of a deeply nested one raises, which would end the loop that took the delivery,
    # and the bus would hand the message to the next replica.
    named = {"messaging.message.id": message_id[:_MAX_ID_CHARS]} if isinstance(message_id := envelope.get("id"), str) else {}
    with tracer.start_as_current_span(
        f"process {subject}",
        context=trace_context(envelope),
        kind=SpanKind.CONSUMER,
        attributes={**attributes, **named},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        finally:
            record_processing(attributes, perf_counter() - started)


async def _handed_on(delivery: Delivery, handle: Follow) -> None:
    """Hand one followed message to `handle`, logging and counting a failure."""
    outcome = "taken"
    with processing(delivery.subject, delivery.envelope() or {}) as span:
        try:
            await handle(delivery)
        except (Exception, asyncio.CancelledError) as exc:
            # A failure loses this message and must not lose the ones behind it. Only a cancellation asked of this task is
            # the process stopping.
            if isinstance(exc, asyncio.CancelledError) and being_cancelled():
                raise
            mark_failed(span, type(exc))
            log.exception("bus_followed_message_not_handled", extra={"subject": delivery.subject, "sequence": delivery.sequence})
            outcome = "failed"
    record_delivery(delivery.subject, outcome)


async def _reach_of(client: Client, stream: str, subject: str) -> Reach:
    """How far `stream` reaches on `subject`, as the stream's leader answers.

    For a subject with no message the stream's own state says it: a reader at that sequence has missed nothing, however
    long ago the last message aged out.

    Raises:
        NatsError: The bus did not answer, or holds no such stream.
    """
    try:
        return Reach(end=(await client.jetstream().get_last_msg(stream, subject)).seq or 0)
    except NotFoundError as exc:
        if exc.err_code != _NO_MESSAGE_FOUND:
            raise
    state = (await client.jetstream().stream_info(stream)).state
    return Reach(end=state.last_seq, emptied_to=state.first_seq)


class BatchEndedError(NatsError):
    """The bus ended a batched read with a status other than its end or finding nothing."""


async def _stored_from(client: Client, stream: str, subject: str, *, first: int, limit: int) -> list[Delivery]:
    """At most `limit` messages on `subject` from sequence `first` on, in order, in one batched direct read.

    The batch may end early; read again after its last message.

    Raises:
        BatchEndedError: The bus ended the batch with another status, such as `503` when no server answers for the stream.
        NatsError: The connection took neither the subscription nor the request, or an answer did not come in time.
    """
    inbox = client.new_inbox()
    subscription = await client.subscribe(inbox)
    messages: list[Delivery] = []
    try:
        request = {"seq": first, "next_by_subj": subject, "batch": limit, "max_bytes": _BATCH_MAX_BYTES}
        await client.publish(f"$JS.API.DIRECT.GET.{stream}", json.dumps(request).encode(), reply=inbox)
        while True:
            answer = await subscription.next_msg(timeout=_BATCH_ANSWERED_WITHIN_SECONDS)
            headers = answer.headers or {}
            # The bus writes the sequence headers after the publisher's own, so they are its word, and it writes none on a
            # status. A `Status` header proves nothing, since a publisher can send one.
            sequence = headers.get(_SEQUENCE)
            if sequence is None:
                _require_an_end(headers, stream=stream, subject=subject)
                return messages
            # nats-py dropped the answer before this one.
            if int(headers.get(_LAST_SEQUENCE, "-1")) != (messages[-1].sequence if messages else 0):
                return messages
            messages.append(Delivery(subject=headers.get(_SUBJECT) or subject, body=answer.data, sequence=int(sequence), attempt=1))
    finally:
        await closed_quietly(subscription.unsubscribe)


def _require_an_end(headers: Mapping[str, str], *, stream: str, subject: str) -> None:
    """Raise `BatchEndedError` unless the status is the batch's end or finding nothing."""
    status = headers.get(Header.STATUS)
    if status in (_END_OF_BATCH, _NOTHING_FOUND):
        return
    said = " ".join(f"{status} {headers.get(Header.DESCRIPTION, '')}".split())
    raise BatchEndedError(f"the bus ended a read of {subject} on {stream} with {said}"[:300])


async def _stored_carries(stream: JetStreamContext, acknowledged: PubAck, body: bytes) -> bool | None:
    """Whether the message the stream kept carries the same event as `body`; `None` when the stream no longer holds it.

    Only the events are compared, because each publish carries a trace of its own.
    """
    try:
        stored = await stream.get_msg(acknowledged.stream, acknowledged.seq)
    except NotFoundError:
        return None
    kept = _event(stored.data or b"")
    return kept is not None and kept == _event(body)


def _event(body: bytes) -> str | None:
    """The event an envelope carries, as JSON with sorted keys, or `None` for bytes that are no envelope."""
    envelope = envelope_of(body)
    if envelope is None or "data" not in envelope:
        return None
    # Compared as text: Python holds `1`, `1.0` and `true` equal, and a signature over one does not verify over another.
    return json.dumps(envelope["data"], sort_keys=True, separators=(",", ":"))


def _trace_attributes() -> dict[str, str]:
    """The current trace context as envelope attributes; empty outside a span."""
    return {field: value for field, value in current_trace_context().items() if field in TRACE_ATTRIBUTES}


def _body(envelope: CloudEvent, topic: str) -> bytes:
    """`envelope` as the bytes the bus carries, with the publish's own trace context in place of the one it was staged with.

    Raises:
        ValueError: The envelope is past `MAX_PAYLOAD_BYTES`. The refusal is counted.
    """
    attributes = {name: value for name, value in envelope.as_wire().items() if name not in TRACE_ATTRIBUTES}
    body = json.dumps(attributes | _trace_attributes()).encode()
    if len(body) > MAX_PAYLOAD_BYTES:
        record_refusal(topic, "oversize")
        raise ValueError(
            f"event payload is {len(body)} bytes (> {MAX_PAYLOAD_BYTES}): events carry POINTERS, never data "
            f"(claim-check invariant, docs/DATA-CONTRACT.md) — topic {topic}"
        )
    if len(body) > WARN_PAYLOAD_BYTES:
        log.warning("bus_publish_payload_large", extra={"bytes": len(body), "topic": topic})
    return body


async def publish_event(bus: Bus, envelope: CloudEvent, *, topic: str, timeout_seconds: float) -> None:
    """Publish `envelope` on `topic`. Every event the lakehouse publishes goes through here.

    Publishing one event twice inside the stream's duplicate window stores it once.

    Args:
        bus: This process's connection to the bus.
        envelope: The event in its envelope. The publish continues the trace the envelope names, if any.
        topic: The NATS subject. It labels the telemetry, so never pass a value from a payload.
        timeout_seconds: How long the bus has to acknowledge the publish.

    Raises:
        ValueError: The envelope is past `MAX_PAYLOAD_BYTES`. Nothing was sent.
        TimeoutError: The bus did not acknowledge in time. The event may be stored.
        BusUnavailableError: No connection is up, the bus refused the publish, or it holds another message under the
            event's id.
    """
    started = perf_counter()
    attributes = {**_MESSAGING, "messaging.destination.name": topic}
    # The span joins the trace of the request the event was made for. The sender's own trace, such as a relay's tick, is
    # kept as a link.
    sender = trace.get_current_span().get_span_context()
    links = [Link(sender)] if envelope.traceparent is not None and sender.is_valid else None
    with (
        continuing(envelope.traceparent, envelope.tracestate),
        tracer.start_as_current_span(
            f"publish {topic}",
            kind=SpanKind.PRODUCER,
            attributes={**attributes, "messaging.message.id": envelope.id},
            links=links,
            record_exception=False,
            set_status_on_exception=False,
        ) as span,
    ):
        try:
            body = _body(envelope, topic)
            async with asyncio.timeout(timeout_seconds):
                await bus.send(topic, body, message_id=envelope.id, timeout=timeout_seconds)
        except Exception as exc:
            mark_failed(span, type(exc))
            record_publish(attributes, perf_counter() - started, failure=type(exc).__name__)
            raise
        record_publish(attributes, perf_counter() - started, failure=None)


@asynccontextmanager
async def bus_session(loops: Supervisor, settings: BusSettings | None = None) -> AsyncGenerator[Bus | None]:
    """This process's connection to the bus for the length of the block; `None` when no bus is configured.

    The block starts at once, connected or not: a loop of `loops` connects behind it.
    """
    resolved = settings or BusSettings()
    if not resolved.url:
        yield None
        return
    bus = Bus(resolved, loops.threads)
    keeping = loops.keep("bus-connection", bus.keep_connected)
    try:
        yield bus
    finally:
        # The loop ends before the connection closes, or it would open another.
        keeping.cancel()
        try:
            # `gather`, because awaiting the task under `suppress(CancelledError)` would also swallow a cancellation of
            # this task.
            await asyncio.gather(keeping, return_exceptions=True)
        finally:
            await bus.close()


def bus_dependency(bus: Bus | None) -> list[Dependency]:
    """The bus as a health dependency; empty when no bus is configured.

    It is reported and never fails readiness, because a service serves without the bus and what it owes is kept as rows.
    """
    return [Dependency(name="bus", read=bus.answering, required=False)] if bus is not None else []


__all__ = [
    "MAX_PAYLOAD_BYTES",
    "WARN_PAYLOAD_BYTES",
    "Bus",
    "BusSettings",
    "BusUnavailableError",
    "Follow",
    "MessageIdTakenError",
    "PullEndedError",
    "StreamPage",
    "bus_dependency",
    "bus_session",
    "is_dialling",
    "processing",
    "publish_event",
    "pull",
]
