"""A process publishes to the bus as itself: one connection as its own bus user, and each event once under its own id.

The broker's client is a double with nats-py's signatures, so nothing here shows what a real broker accepts; the
`nats-auth` lane does that.
"""

import asyncio
import contextlib
import json
import logging
import ssl
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any, NoReturn, cast
from unittest.mock import MagicMock, call, create_autospec

import pytest
import pytest_asyncio
from nats.aio.client import Client
from nats.errors import FlushTimeoutError, NoServersError
from nats.js import JetStreamContext
from nats.js.api import PubAck, RawStreamMsg, StreamConfig, StreamInfo, StreamState
from nats.js.errors import NoStreamResponseError, NotFoundError
from opentelemetry import context, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import HistogramDataPoint, InMemoryMetricReader, NumberDataPoint
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import NonRecordingSpan, SpanContext, StatusCode, TraceFlags, TraceState

from lakehouse.events import bus, bus_metrics
from lakehouse.events.bus_delivery import Delivery
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.process.correlation import continuing
from lakehouse.process.own_threads import ThreadSet
from lakehouse.process.supervision import EndProcess, Supervisor
from tests.bus_double import DEEPEST_BODY
from tests.loopback_bus import loopback_bus, tls_of
from tests.traces import trace_id_of


#: The W3C Trace Context specification's own example.
TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
TOPIC = "lineage.events.v1"

type Points = Callable[[str], list[tuple[dict[str, object], int]]]


def _client(*, stored_as: int = 7) -> MagicMock:
    """A connected client as nats-py's own class specifies it, whose stream stores each publish at `stored_as`."""
    client = create_autospec(Client, instance=True)
    client.is_connected = True
    client.is_reconnecting = client.is_connecting = False
    stream = create_autospec(JetStreamContext, instance=True)
    stream.publish.return_value = PubAck(stream="LINEAGE", seq=stored_as)
    client.jetstream.return_value = stream
    return client


class _Opened:
    """One connection the seam opened, and the way its client tells the seam it has closed for good."""

    def __init__(self, session: Any) -> None:
        self._session = session

    async def ended(self) -> None:
        self._session.ended.set()


class _Broker:
    """Answers each connection the seam opens with the next outcome a test queued: a client, or the failure to raise."""

    def __init__(self) -> None:
        self._outcomes: list[MagicMock | Exception] = []
        self.opened: list[_Opened] = []

    def will(self, *outcomes: MagicMock | Exception) -> None:
        """Answer the next opens with `outcomes`, in order."""
        self._outcomes.extend(outcomes)

    async def open(self, settings: bus.BusSettings, session: Any, *, said: set[str], threads: ThreadSet) -> Client:
        del settings, said, threads
        session.began = asyncio.get_running_loop().time()
        self.opened.append(_Opened(session))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def _until(holds: Callable[[], bool], *, within: float = 5.0) -> None:
    deadline = time.monotonic() + within
    while not holds():
        assert time.monotonic() < deadline, "the bus session did not get there in time"
        await asyncio.sleep(0.005)


@pytest.fixture
def as_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """This process is the bus user `catalog`; yields the file its token for the bus is read from."""
    token = tmp_path / "bus-token"
    token.write_text("the-pods-token\n")
    monkeypatch.setenv("RASK_BUS_URL", "nats://bus.test:4222")
    monkeypatch.setenv("RASK_BUS_USER", "catalog")
    monkeypatch.setenv("RASK_BUS_TOKEN_FILE", str(token))
    monkeypatch.setattr(bus, "_PAUSE_SECONDS", (0.0, 0.0))
    return token


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> _Broker:
    """Where the seam opens its connections for the length of the test."""
    standing = _Broker()
    monkeypatch.setattr(bus, "_open", standing.open)
    return standing


@pytest_asyncio.fixture
async def connected(broker: _Broker, as_catalog: Path) -> AsyncIterator[tuple[bus.Bus, MagicMock]]:
    """A session connected as `catalog`, and the client it holds."""
    del as_catalog
    client = _client()
    broker.will(client)
    async with Supervisor() as loops, bus.bus_session(loops) as session:
        assert session is not None
        await _until(lambda: session.connected)
        yield session, client


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> Iterator[Points]:
    """What the bus's instruments recorded, by instrument name: each point's attributes and how often it was recorded.

    The module holds its instruments from the process's meter, so they are swapped for ones of the same names under a
    provider this test reads.
    """
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("lance.bus")
    monkeypatch.setattr(bus_metrics, "_refused", meter.create_counter("bus.publish.refused", unit="{event}"))
    monkeypatch.setattr(bus_metrics, "_duration", meter.create_histogram("messaging.client.operation.duration", unit="s"))
    monkeypatch.setattr(bus_metrics, "_deliveries", meter.create_counter("bus.deliveries", unit="{message}"))
    monkeypatch.setattr(bus_metrics, "_pulls_failed", meter.create_counter("bus.pulls.failed", unit="{pull}"))

    def points(name: str) -> list[tuple[dict[str, object], int]]:
        data = reader.get_metrics_data()
        found: list[tuple[dict[str, object], int]] = []
        for resource in data.resource_metrics if data is not None else ():
            for scope in resource.scope_metrics:
                for metric in (metric for metric in scope.metrics if metric.name == name):
                    for point in metric.data.data_points:
                        if isinstance(point, HistogramDataPoint):
                            found.append((dict(point.attributes or {}), point.count))
                        elif isinstance(point, NumberDataPoint):
                            found.append((dict(point.attributes or {}), int(point.value)))
        return found

    yield points
    provider.shutdown()


def _envelope(**data: Any) -> CloudEvent:
    return CloudEvent(id="e1", source="rask/test", type="rask.test.v1", data=data)


def _envelope_of(size: int) -> CloudEvent:
    """An envelope of exactly `size` bytes once a publish has added a `traceparent`, which is of one length whatever the span."""
    empty = len(json.dumps(_envelope(blob="").as_wire() | {"traceparent": TRACEPARENT}).encode())
    return _envelope(blob="x" * (size - empty))


def _sent(client: MagicMock) -> list[dict[str, Any]]:
    """Each message the client was handed: its subject, its headers and its body as the envelope it is."""
    return [
        {"subject": call.args[0], "headers": call.kwargs["headers"], "within": call.kwargs["timeout"], "envelope": json.loads(call.args[1])}
        for call in client.jetstream.return_value.publish.await_args_list
    ]


@pytest.mark.parametrize(
    ("size", "published", "warned", "refused"),
    [
        pytest.param(bus.WARN_PAYLOAD_BYTES, 1, [], [], id="at-the-soft-cap"),
        pytest.param(bus.WARN_PAYLOAD_BYTES + 1, 1, ["bus_publish_payload_large"], [], id="past-the-soft-cap"),
        pytest.param(bus.MAX_PAYLOAD_BYTES, 1, ["bus_publish_payload_large"], [], id="at-the-hard-cap"),
        pytest.param(bus.MAX_PAYLOAD_BYTES + 1, 0, [], [({"lance.bus.topic": TOPIC, "lance.bus.reason": "oversize"}, 1)], id="past-the-hard-cap"),
    ],
)
@pytest.mark.asyncio
async def test_an_envelope_is_held_to_the_claim_check_sizes(
    connected: tuple[bus.Bus, MagicMock],
    measured: Points,
    caplog: pytest.LogCaptureFixture,
    size: int,
    published: int,
    warned: list[str],
    refused: list[tuple[dict[str, object], int]],
) -> None:
    """Past the soft cap an envelope goes out and is logged; past the hard cap it is not sent, and a counter says so."""
    session, client = connected

    with caplog.at_level(logging.WARNING, logger=bus.__name__), contextlib.suppress(ValueError), continuing(TRACEPARENT):
        await bus.publish_event(session, _envelope_of(size), topic=TOPIC, timeout_seconds=5)

    assert (len(_sent(client)), [record.message for record in caplog.records], measured("bus.publish.refused")) == (published, warned, refused)


@pytest.mark.asyncio
async def test_a_publish_inside_a_span_carries_its_trace_context_in_the_envelope(connected: tuple[bus.Bus, MagicMock]) -> None:
    """CloudEvents' tracing extension names the two attributes added. The span id is not compared: it is the publish's own
    under an SDK tracer provider and the caller's under the no-op one."""
    session, client = connected
    envelope = _envelope(run="r1")
    span = SpanContext(
        trace_id=0x0AF7651916CD43DD8448EB211C80319C,
        span_id=0xB7AD6B7169203331,
        is_remote=False,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
        trace_state=TraceState([("vendor", "1")]),
    )
    token = context.attach(trace.set_span_in_context(NonRecordingSpan(span)))

    try:
        await bus.publish_event(session, envelope, topic=TOPIC, timeout_seconds=5)
    finally:
        context.detach(token)

    [sent] = [sent["envelope"] for sent in _sent(client)]
    assert ({key: value for key, value in sent.items() if key != "traceparent"}, trace_id_of(sent["traceparent"])) == (
        envelope.as_wire() | {"tracestate": "vendor=1"},
        trace_id_of(TRACEPARENT),
    )


@pytest.mark.asyncio
async def test_a_bus_that_does_not_acknowledge_a_publish_in_time_raises_a_timeout(connected: tuple[bus.Bus, MagicMock]) -> None:
    session, client = connected

    async def never(*_args: object, **_kwargs: object) -> PubAck:
        await asyncio.sleep(60)
        raise AssertionError("unreachable")

    client.jetstream.return_value.publish.side_effect = never

    with pytest.raises(TimeoutError):
        await bus.publish_event(session, _envelope(run="r1"), topic=TOPIC, timeout_seconds=0.05)


@pytest.mark.asyncio
async def test_a_publish_the_bus_refuses_is_not_delivered_and_keeps_its_cause(connected: tuple[bus.Bus, MagicMock]) -> None:
    """nats-py raises this when no stream captures the topic."""
    session, client = connected
    client.jetstream.return_value.publish.side_effect = NoStreamResponseError()

    with pytest.raises(bus.BusUnavailableError, match=TOPIC) as refused:
        await bus.publish_event(session, _envelope(run="r1"), topic=TOPIC, timeout_seconds=5)

    assert isinstance(refused.value.__cause__, NoStreamResponseError)


@pytest.mark.parametrize(
    "stored",
    [
        pytest.param(RawStreamMsg(seq=41, data=json.dumps(_envelope(run="r1", attempt=1.0).as_wire()).encode()), id="its-number-spelt-as-a-float"),
        pytest.param(RawStreamMsg(seq=41, data=b'["an", "array"]'), id="json-that-is-no-envelope"),
        pytest.param(RawStreamMsg(seq=41, data=DEEPEST_BODY), id="bytes-nested-deeper-than-a-parser-reads"),
        pytest.param(NotFoundError(), id="nothing-stored-at-that-sequence"),
    ],
)
@pytest.mark.asyncio
async def test_a_duplicate_acknowledgement_is_believed_only_for_a_stored_copy_of_the_event_as_it_was_signed(
    connected: tuple[bus.Bus, MagicMock], stored: RawStreamMsg | Exception
) -> None:
    """The message at the acknowledged sequence is compared as written, because a signature over `1` does not verify over
    `1.0`, which two parsed documents would call equal."""
    session, client = connected
    stream = client.jetstream.return_value
    stream.publish.return_value = PubAck(stream="LINEAGE", seq=41, duplicate=True)
    stream.get_msg.side_effect = [stored]

    with pytest.raises(bus.BusUnavailableError, match="e1"):
        await bus.publish_event(session, _envelope(run="r1", attempt=1), topic=TOPIC, timeout_seconds=5)


@pytest.mark.parametrize(
    ("refusal", "ended"),
    [
        pytest.param(None, {}, id="delivered"),
        pytest.param(NoStreamResponseError(), {"error.type": "BusUnavailableError"}, id="not-delivered"),
    ],
)
@pytest.mark.asyncio
async def test_each_publish_is_timed_under_its_topic_and_how_it_ended(
    connected: tuple[bus.Bus, MagicMock], measured: Points, monkeypatch: pytest.MonkeyPatch, refusal: Exception | None, ended: dict[str, str]
) -> None:
    """Its span names a failure by class alone: the error's text names the event, and a span leaves the process."""
    session, client = connected
    client.jetstream.return_value.publish.side_effect = refusal
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(bus, "tracer", provider.get_tracer("test"))

    with contextlib.suppress(bus.BusUnavailableError):
        await bus.publish_event(session, _envelope(run="r1"), topic=TOPIC, timeout_seconds=5)

    assert measured("messaging.client.operation.duration") == [
        ({"messaging.system": "nats", "messaging.operation.name": "publish", "messaging.destination.name": TOPIC} | ended, 1)
    ]
    (span,) = exporter.get_finished_spans()
    failure = ended.get("error.type")
    assert (span.status.status_code, span.status.description, (span.attributes or {}).get("error.type")) == (
        StatusCode.UNSET if failure is None else StatusCode.ERROR,
        failure,
        failure,
    )


@pytest.mark.parametrize(
    ("after", "gap"),
    [
        pytest.param(7105, False, id="a-reader-at-its-end-missed-nothing"),
        pytest.param(7100, True, id="a-reader-before-it-missed-what-was-removed"),
        pytest.param(9000, True, id="a-place-past-its-end-is-another-streams"),
    ],
)
@pytest.mark.asyncio
async def test_a_stream_emptied_by_its_age_limit_answers_a_reader_by_the_sequences_it_reached(
    connected: tuple[bus.Bus, MagicMock], monkeypatch: pytest.MonkeyPatch, after: int, gap: bool
) -> None:
    """The stream keeps its sequence numbers when it removes its messages, so a follower that had read them all lost nothing."""
    session, client = connected
    stream = client.jetstream.return_value
    stream.get_last_msg.side_effect = NotFoundError(code=404, err_code=10037, description="no message found")
    state = StreamState(messages=0, bytes=0, first_seq=7106, last_seq=7105, consumer_count=0)
    stream.stream_info.return_value = StreamInfo(config=StreamConfig(name="LINEAGE"), state=state)

    async def nothing_stored(*_args: object, **_kwargs: object) -> list[Delivery]:
        return []

    monkeypatch.setattr(bus, "_stored_from", nothing_stored)

    page = await session.read("LINEAGE", TOPIC, after=after, limit=5)

    assert (page.gap, page.end, page.messages) == (gap, 7105, [])


@pytest.mark.asyncio
async def test_a_follow_whose_reads_the_bus_refuses_counts_each_on_series_it_created_at_zero(
    connected: tuple[bus.Bus, MagicMock], measured: Points, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A follow creates no stream, so a missing one shows only as refused reads. An alert reads a counter's increase, so each
    series must exist at 0 before the first of them."""
    session, client = connected
    client.is_closed = False
    asked, answered = asyncio.Event(), asyncio.Event()

    async def refused_once_answered(*_args: object, **_kwargs: object) -> NoReturn:
        asked.set()
        await answered.wait()
        raise NoServersError

    client.jetstream.return_value.get_last_msg.side_effect = refused_once_answered
    monkeypatch.setattr(bus, "_PULL_SECONDS", 0.01)
    refused = {"lance.bus.consumer": TOPIC}

    async def never_handed(_delivery: Delivery) -> None:
        raise AssertionError("a refused read handed the follow a message")

    following = asyncio.create_task(session.follow("LINEAGE", TOPIC, never_handed))
    await asyncio.wait_for(asked.wait(), 5)
    before_an_answer = measured("bus.pulls.failed")
    answered.set()
    await _until(lambda: any(count >= 2 for labels, count in measured("bus.pulls.failed") if labels == refused))
    following.cancel()
    await asyncio.gather(following, return_exceptions=True)

    assert before_an_answer == [(refused, 0)]
    assert sorted((labels["lance.bus.outcome"], count) for labels, count in measured("bus.deliveries")) == [("failed", 0), ("taken", 0)]


@pytest.mark.parametrize(
    ("said", "failure", "logged"),
    [
        pytest.param(
            ConnectionRefusedError("no server at bus.test"),
            NoServersError(),
            ["bus_error", "bus_disconnected", "bus_not_connected"],
            id="no-server-takes-the-connection",
        ),
        pytest.param(None, ValueError("raised by no client code"), ["bus_disconnected", "bus_not_connected"], id="a-fault-outside-the-clients-own-errors"),
    ],
)
@pytest.mark.asyncio
async def test_a_connection_that_cannot_be_opened_is_tried_again_and_each_fault_reported_once(
    monkeypatch: pytest.MonkeyPatch,
    as_catalog: Path,
    caplog: pytest.LogCaptureFixture,
    said: Exception | None,
    failure: Exception,
    logged: list[str],
) -> None:
    """Two attempts fail and the third connects: the process stays up, each thing said on every attempt is logged once, and
    the session's own close at the end is not logged as a disconnection."""
    del as_catalog
    outcomes: list[Exception | None] = [failure, failure, None]
    clients: list[MagicMock] = []

    def client() -> MagicMock:
        made = _client()
        outcome = outcomes[len(clients)]

        async def connect(**options: Any) -> None:
            # nats-py tells of every client it closes, one whose connect failed included.
            made.close.side_effect = options["disconnected_cb"]
            if outcome is not None:
                if said is not None:
                    await options["error_cb"](said)
                raise outcome

        made.connect.side_effect = connect
        clients.append(made)
        return made

    monkeypatch.setattr(bus, "Client", client)
    ended: list[str] = []

    with caplog.at_level(logging.WARNING, logger=bus.__name__):
        # A loop that ends would end the process: recorded here, so that it fails this test and not the run.
        async with Supervisor(end=cast(EndProcess, lambda event, **_: ended.append(event))) as loops, bus.bus_session(loops) as session:
            assert session is not None
            await _until(lambda: session.connected)

    assert (ended, len(clients), [record.message for record in caplog.records]) == ([], 3, logged)


@pytest.mark.parametrize(
    "not_there_yet", [pytest.param(Path.unlink, id="no-file"), pytest.param(lambda file: file.write_text("\n"), id="a-file-holding-no-token")]
)
@pytest.mark.asyncio
async def test_each_connect_presents_the_token_the_pod_holds_then_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, as_catalog: Path, caplog: pytest.LogCaptureFixture, not_there_yet: Callable[[Path], object]
) -> None:
    """A pod whose token is not written yet is tried again, and presents the one the kubelet has written by then."""
    not_there_yet(as_catalog)
    presented: list[dict[str, Any]] = []

    def client() -> MagicMock:
        made = _client()

        async def connect(**options: Any) -> None:
            presented.append({"token": options["token"](), **{name: options.get(name) for name in ("name", "inbox_prefix", "user_credentials", "tls")}})

        made.connect.side_effect = connect
        return made

    monkeypatch.setattr(bus, "Client", client)

    with caplog.at_level(logging.WARNING, logger=bus.__name__):
        async with Supervisor() as loops, bus.bus_session(loops) as session:
            assert session is not None
            await _until(lambda: [record.message for record in caplog.records] == ["bus_not_connected"])
            as_catalog.write_text("the-token-the-kubelet-wrote-next\n")
            await _until(lambda: session.connected)

    assert presented == [
        {"token": "the-token-the-kubelet-wrote-next", "name": "catalog", "inbox_prefix": "_INBOX_catalog", "user_credentials": None, "tls": None}
    ]


@pytest.mark.asyncio
async def test_a_bus_dialled_over_tls_is_sent_nothing_until_it_has_proved_itself(
    monkeypatch: pytest.MonkeyPatch, as_catalog: Path, own_threads: ThreadSet
) -> None:
    """The server greets in plaintext at a `tls://` address and keeps the socket open, as one standing in the path would: the
    pod's token never leaves the process, and the client gives up by itself."""
    monkeypatch.setattr(bus, "_RECONNECT_ATTEMPTS", 1)
    monkeypatch.setattr(bus, "_RECONNECT_WAIT_SECONDS", 0.05)
    trusted_on: list[int] = []
    trust = bus.BusSettings.trust

    def trusted(self: bus.BusSettings) -> ssl.SSLContext | None:
        trusted_on.append(threading.get_ident())
        return trust(self)

    monkeypatch.setattr(bus.BusSettings, "trust", trusted)
    async with loopback_bus(None) as server:
        settings = bus.BusSettings.model_validate({"RASK_BUS_URL": server.url, "RASK_BUS_USER": "catalog", "RASK_BUS_TOKEN_FILE": str(as_catalog)})
        with pytest.raises(NoServersError):
            async with asyncio.timeout(20):
                await bus._open(settings, bus._Session(), said=set(), threads=own_threads)

    assert (server.taken, server.signed_in, b"the-pods-token" in server.received) == (2, 0, False)
    assert server.received[:1] == b"\x16", "the client did not open with a TLS handshake"  # RFC 8446's record type 22
    assert trusted_on and threading.get_ident() not in trusted_on, "the bus's trust store was read on the event loop"


@pytest.mark.asyncio
async def test_a_process_whose_client_gave_up_on_a_failed_handshake_connects_again(monkeypatch: pytest.MonkeyPatch, as_catalog: Path, tmp_path: Path) -> None:
    """Every reconnect of the client ends in a failed handshake, the last one included, as after the bus's CA was replaced.
    The process must open another client without a restart."""
    del as_catalog
    monkeypatch.setattr(bus, "_RECONNECT_ATTEMPTS", 1)
    monkeypatch.setattr(bus, "_RECONNECT_WAIT_SECONDS", 0.05)
    tls, ca = tls_of(tmp_path, "bus-ca")
    ca_file = tmp_path / "ca.crt"
    ca_file.write_bytes(ca)
    monkeypatch.setenv("RASK_BUS_CA_FILE", str(ca_file))
    async with loopback_bus(tls) as server:
        monkeypatch.setenv("RASK_BUS_URL", server.url)
        async with Supervisor() as loops, bus.bus_session(loops) as session:
            assert session is not None
            await _until(lambda: session.connected)
            server.tls = None
            server.cut()
            # The client reconnects twice: once, and once more for its one attempt.
            await _until(lambda: server.taken >= 3)
            server.tls = tls

            with contextlib.suppress(AssertionError):
                await _until(lambda: session.connected, within=10)

            assert session.connected, "the process never opened another client after the one it held gave up"


@pytest.mark.parametrize(
    "fault",
    [
        pytest.param(PermissionError(13, "Permission denied"), id="a-file-it-may-not-read"),
        pytest.param(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), id="bytes-that-are-no-text"),
    ],
)
@pytest.mark.asyncio
async def test_a_process_that_cannot_read_its_token_as_it_reconnects_connects_once_it_can(
    monkeypatch: pytest.MonkeyPatch, as_catalog: Path, tmp_path: Path, fault: Exception
) -> None:
    monkeypatch.setattr(bus, "_RECONNECT_WAIT_SECONDS", 0.05)
    tls, ca = tls_of(tmp_path, "bus-ca")
    ca_file = tmp_path / "ca.crt"
    ca_file.write_bytes(ca)
    monkeypatch.setenv("RASK_BUS_CA_FILE", str(ca_file))
    refused: list[str] = []

    def unreadable(path: str) -> NoReturn:
        refused.append(path)
        raise fault

    async with loopback_bus(tls) as server:
        monkeypatch.setenv("RASK_BUS_URL", server.url)
        async with Supervisor() as loops, bus.bus_session(loops) as session:
            assert session is not None
            await _until(lambda: session.connected)
            with monkeypatch.context() as locked:
                # Patched and not a mode of 0, which does not keep root from reading the file.
                locked.setattr(bus, "read_token_file", unreadable)
                server.cut()
                await _until(lambda: str(as_catalog) in refused)

            with contextlib.suppress(AssertionError):
                await _until(lambda: session.connected)

            assert session.connected, "the process never connected again after one reconnect that could not read its token"


@pytest.mark.asyncio
async def test_a_publish_and_a_readiness_read_wait_for_a_session_being_asked_for_again(
    monkeypatch: pytest.MonkeyPatch, as_catalog: Path, tmp_path: Path
) -> None:
    """The bus asks its signer before it answers a sign-in. Neither call that meets a renewal in that time may fail."""
    del as_catalog
    monkeypatch.setenv("RASK_BUS_SESSION_SECONDS", "20")
    monkeypatch.setattr(bus, "_RENEW_MARGIN_SECONDS", (19.9, 19.9))
    monkeypatch.setattr(bus, "_RECONNECT_WAIT_SECONDS", 0.05)
    tls, ca = tls_of(tmp_path, "bus-ca")
    ca_file = tmp_path / "ca.crt"
    ca_file.write_bytes(ca)
    monkeypatch.setenv("RASK_BUS_CA_FILE", str(ca_file))
    async with loopback_bus(tls) as server:
        monkeypatch.setenv("RASK_BUS_URL", server.url)
        async with Supervisor() as loops, bus.bus_session(loops) as session:
            assert session is not None
            await _until(lambda: session.connected)
            signed_in = server.signed_in
            server.answering.clear()
            await _until(lambda: server.signed_in > signed_in)
            monkeypatch.setattr(bus, "_RENEW_MARGIN_SECONDS", (5.0, 5.0))  # no second renewal

            asked = asyncio.create_task(session.answering())
            published = asyncio.create_task(bus.publish_event(session, _envelope(run="r1"), topic=TOPIC, timeout_seconds=5))
            failed, _ = await asyncio.wait({asked, published}, timeout=0.1)
            assert failed == set(), "a call did not wait for the bus to answer the sign-in"

            server.answering.set()
            await asked
            # The server acknowledges no publish, so its arrival is what shows that it was sent.
            await _until(lambda: f"HPUB {TOPIC} ".encode() in server.received)
            published.cancel()


@pytest.mark.asyncio
async def test_a_readiness_read_taken_as_the_process_boots_waits_for_its_first_connection(broker: _Broker, as_catalog: Path) -> None:
    del as_catalog
    broker.will(_client())

    async with Supervisor() as loops, bus.bus_session(loops) as session:
        assert session is not None
        await session.answering()

        assert session.connected


@pytest.mark.asyncio
async def test_a_process_whose_connection_is_not_up_says_so_and_publishes_nothing(broker: _Broker, as_catalog: Path) -> None:
    del as_catalog
    broker.will(*[NoServersError() for _ in range(10_000)])

    async with Supervisor() as loops, bus.bus_session(loops) as session:
        assert session is not None
        await _until(lambda: len(broker.opened) > 0)
        with pytest.raises(ConnectionError, match="not connected"):
            await session.answering()
        with pytest.raises(bus.BusUnavailableError, match="not connected"):
            await bus.publish_event(session, _envelope(run="r1"), topic=TOPIC, timeout_seconds=5)


@pytest.mark.parametrize(
    ("up", "flushed", "flushes"),
    [
        pytest.param(True, None, [call(timeout=3)], id="the-bus-takes-what-was-sent"),
        pytest.param(True, FlushTimeoutError(), [call(timeout=3)], id="the-bus-does-not-answer"),
        pytest.param(True, ConnectionResetError(), [call(timeout=3)], id="the-socket-is-gone"),
        pytest.param(False, None, [], id="the-connection-is-not-up"),
    ],
)
@pytest.mark.asyncio
async def test_a_session_that_ends_closes_its_connection_within_a_bound_and_opens_no_other(
    broker: _Broker, as_catalog: Path, up: bool, flushed: Exception | None, flushes: list[Any]
) -> None:
    """On close nats-py calls the closed callback, which must not be read as the bus ending the session."""
    del as_catalog
    client = _client()
    broker.will(client)
    client.flush.side_effect = flushed

    async def closed() -> None:
        await broker.opened[0].ended()

    client.close.side_effect = closed

    async with Supervisor() as loops, bus.bus_session(loops) as session:
        assert session is not None
        await _until(lambda: session.connected)
        client.is_connected = up

    assert (client.flush.await_args_list, client.close.await_count, len(broker.opened)) == (flushes, 1, 1)


@pytest.mark.parametrize("lands", [pytest.param("as-its-loop-ends", id="as-its-loop-ends"), pytest.param("as-it-flushes", id="as-it-flushes")])
@pytest.mark.asyncio
async def test_a_session_cancelled_as_it_ends_still_closes_its_connection(broker: _Broker, as_catalog: Path, lands: str) -> None:
    del as_catalog
    client = _client()
    broker.will(client)
    flushing = asyncio.Event()

    async def flush(**_bound: object) -> None:
        flushing.set()
        await asyncio.sleep(60)

    if lands == "as-it-flushes":
        client.flush.side_effect = flush

    async def hold_and_leave() -> None:
        async with Supervisor() as loops, bus.bus_session(loops) as session:
            assert session is not None
            await _until(lambda: session.connected)
            if lands == "as-its-loop-ends":
                asyncio.get_running_loop().call_soon(leaving.cancel)

    leaving = asyncio.create_task(hold_and_leave())
    if lands == "as-it-flushes":
        await flushing.wait()
        leaving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaving

    assert client.close.await_count == 1


@pytest.mark.asyncio
async def test_a_session_that_ends_leaves_a_connection_whose_socket_is_never_let_go(
    monkeypatch: pytest.MonkeyPatch, broker: _Broker, as_catalog: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """nats-py closes by waiting for the socket's buffer to empty, which never happens when the peer died without closing."""
    del as_catalog
    monkeypatch.setattr(bus, "_CLOSE_SECONDS", 0.05)
    client = _client()
    broker.will(client)

    async def never() -> None:
        await asyncio.sleep(60)

    client.close.side_effect = never

    with caplog.at_level(logging.WARNING, logger=bus.__name__):
        async with asyncio.timeout(5), Supervisor() as loops, bus.bus_session(loops) as session:
            assert session is not None
            await _until(lambda: session.connected)

    assert [record.message for record in caplog.records] == ["bus_close_abandoned"]


@pytest.mark.asyncio
async def test_a_session_that_ends_while_it_connects_ends_whatever_releasing_the_connection_raises(
    monkeypatch: pytest.MonkeyPatch, as_catalog: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An error raised while releasing the socket must not replace the cancellation: the loop would take it for one more failed
    attempt and never end."""
    del as_catalog
    client = create_autospec(Client, instance=True)
    connecting = asyncio.Event()

    async def connect(**_options: object) -> None:
        connecting.set()
        await asyncio.sleep(60)

    client.connect.side_effect = connect
    client.close.side_effect = OSError("the socket was already gone")
    monkeypatch.setattr(bus, "Client", lambda: client)

    with caplog.at_level(logging.DEBUG, logger="lakehouse.process.lifecycle"):
        async with asyncio.timeout(5), Supervisor() as loops, bus.bus_session(loops) as session:
            assert session is not None
            await connecting.wait()

    assert client.close.await_count == 1
    failed = [r for r in caplog.records if r.name == "lakehouse.process.lifecycle" and r.getMessage() == "client_close_failed"]
    assert [(r.levelno, isinstance(r.exc_info, tuple) and isinstance(r.exc_info[1], OSError)) for r in failed] == [(logging.DEBUG, True)]


@pytest.mark.asyncio
async def test_a_process_the_chart_names_no_bus_holds_no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RASK_BUS_URL", raising=False)
    monkeypatch.delenv("RASK_BUS_USER", raising=False)

    async with Supervisor() as loops, bus.bus_session(loops) as session:
        held = session

    assert held is None


@pytest.mark.parametrize(
    ("user", "token_file", "names"),
    [
        pytest.param("", "/var/run/token", "RASK_BUS_USER", id="no-user"),
        pytest.param("Catalog_1", "/var/run/token", "RASK_BUS_USER", id="a-user-that-is-no-subject-token"),
        pytest.param("catalog", "", "RASK_BUS_TOKEN_FILE", id="no-token-to-present"),
    ],
)
def test_a_bus_named_without_who_connects_to_it_is_refused_at_start(monkeypatch: pytest.MonkeyPatch, user: str, token_file: str, names: str) -> None:
    """A half-configured bus must not read as a process that publishes nowhere, so the settings themselves refuse it."""
    monkeypatch.setenv("RASK_BUS_URL", "nats://bus.test:4222")
    monkeypatch.setenv("RASK_BUS_USER", user)
    monkeypatch.setenv("RASK_BUS_TOKEN_FILE", token_file)

    with pytest.raises(ValueError, match=names):
        bus.BusSettings()
