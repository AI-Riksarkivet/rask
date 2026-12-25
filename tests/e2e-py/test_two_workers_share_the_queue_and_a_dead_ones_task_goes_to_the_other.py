"""Maintenance's workers share one queue on a real bus, and never run two passes over one table at once.

The tests kill workers, cut their connections and end their sessions. Each worker has only the rights that the chart
grants it, and only the work of a task is replaced, by code that records who ran it and waits for the test.
"""

import asyncio
import base64
import inspect
import json
import logging
import os
import sys
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any, Final, NoReturn, cast
from uuid import NAMESPACE_URL, uuid5

import pytest
import pytest_asyncio
from measured_metrics import Measured
from nats.aio.msg import Msg
from nats_auth_rig import (
    RENDER_ARGS,
    VALUES_ENV,
    Client,
    Link,
    Permissions,
    Pod,
    Rig,
    Tools,
    Violation,
    client_calls,
    secrets_in,
    stream_job_script,
    violations,
)
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from pydantic import BaseModel, SecretStr

from lakehouse.database import Database, DatabaseSettings, open_database
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.events.lineage_events import LANCE_FACET, DatasetUuids
from lakehouse.process.supervision import EndProcess, Supervisor, end_process
from lakehouse.storage import store_session
from lakehouse.storage.credential import S3KeyPair
from maintenance.core.config import DATABASE_APPLICATION_NAME, MaintenanceSettings
from maintenance.core.lineage_emit import NoopEmitter
from maintenance.core.metrics import ArrivalOutcome
from maintenance.services import queue_worker as worker_queue
from maintenance.services import tasks
from maintenance.services.arrival import Arrivals
from maintenance.services.queue import ClaimsBucketMissingError, TaskQueue
from maintenance.services.queue_sampler import ARRIVALS_SAMPLED, SAMPLED_CONSUMERS, sample_queue
from maintenance.services.queue_wire import (
    ARRIVALS_CONSUMER,
    ARRIVALS_STREAM,
    CLAIMS_BUCKET,
    INBOX_PREFIX,
    SCHEDULES_STREAM,
    STORE_EVENTS_STREAM,
    TASK_CONSUMER,
    TASKS_STREAM,
    Task,
    TaskKind,
)
from maintenance.services.queue_worker import Worker
from maintenance.services.store_events import StoreEvents
from tests import seeding
from tests.chart.chart_render import DEFAULT_ARGS, render
from tests.database_credentials import CredentialIssuer
from tests.dataset_uuid_stamp import with_dataset_uuids
from tests.postgres_fixtures import pool_settings
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


pytestmark = pytest.mark.nats_auth

REPO = Path(__file__).resolve().parents[2]
_WORKER = "maintenance-worker"
#: Announces each commit on `lineage.events.v1`.
_CATALOG = "catalog"
#: Publishes each object write on `store.events`.
_STORE = "object-store"
#: The test's own user, for reading and arranging the bus.
_RIG = "rask-test-rig"
#: Longer than the module runs, so that no session ends in a test that is not about sessions.
_LONG_SESSION = 3600
#: The shortest session `BusSettings` accepts. A worker renews it 5 s before its end.
_SHORT_SESSION = 20
#: Long enough to cover both the renewal and the end of a short session.
_SIGNERS_AWAY = 15.0
_RIG_GRANTS = Permissions(publish=("$JS.API.>", "$JS.ACK.>", "maintenance.due.>"), subscribe=("_INBOX.>", "$JS.API.CONSUMER.MSG.NEXT.>", f"{INBOX_PREFIX}.>"))
#: Seconds without a heartbeat after which the bus gives a task to another worker, and seconds between heartbeats. The wait
#: is short so that a dead worker's task moves while the test runs.
_ACK_WAIT = 4
_HEARTBEAT = 1
#: A follow-up that finds its table busy is tried again after 60 s. This leaves room for that and for the pass.
_FOLLOW_UP_WAIT = 75.0
#: How many times a task may be delivered to run. The consumer allows one delivery more, on which a worker ends the task.
_MAX_DELIVER = 2
#: The exit code of a worker that ends itself because it can no longer be sure of its hold on a task.
_HUNG_EXIT = 70
_DOOMED_DRAIN = 1.0
#: How far into a worker's 5 s wait for work its task is put. It is no less than the ack wait, so that a worker which
#: counted its hold from the start of the wait would lose the task before its first heartbeat.
_LATE_IN_PULL = 4.0
#: How long a worker waits at the server for a task, as in `maintenance.services.queue_worker`.
_FETCH_SECONDS = 5.0
#: How long the link delays what a worker sends. It must stay below the heartbeat.
_PULL_TRANSIT = 0.3
#: A worker in a process of its own. It prints the task it runs and holds it until `finish` on its stdin, or until the
#: process ends. Its log records go to a collector that never answers, so that a worker which waited for them to be sent
#: would end too late.
_DOOMED = f"""
import asyncio, logging, socket, sys
from lakehouse.events.bus import BusSettings
from lakehouse.process.supervision import Supervisor
from opentelemetry._logs import set_logger_provider
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_worker import Worker

silent = socket.socket()
silent.bind(("127.0.0.1", 0))
silent.listen()
provider = LoggerProvider()
collector = f"http://127.0.0.1:{{silent.getsockname()[1]}}/v1/logs"
provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(endpoint=collector, timeout=60)))
set_logger_provider(provider)
logging.getLogger().addHandler(LoggingHandler(logger_provider=provider))
# Its warnings also reach stderr, so a worker that ends itself says why where the test's failure shows it.
said = logging.StreamHandler(sys.stderr)
said.setLevel(logging.WARNING)
logging.getLogger().addHandler(said)

async def main(url: str, max_pass: float) -> None:
    queue = await TaskQueue.connect(url, BusSettings(), name="maintenance-worker", loops=Supervisor())

    finish = asyncio.Event()

    async def run(task) -> None:
        print("running", task.uuid, flush=True)
        await finish.wait()
        finish.clear()

    worker = Worker(
        queue, run=run, ready=lambda: True, heartbeat_seconds={_HEARTBEAT}, ack_wait_seconds={_ACK_WAIT}, max_deliver={_MAX_DELIVER},
        max_pass_seconds=max_pass, retry_ended_seconds=3600,
    )
    loop = asyncio.get_running_loop()
    stop = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(stop), sys.stdin)
    pulling = asyncio.create_task(worker.run_tasks())
    while (line := (await stop.readline()).strip()) == b"finish":
        finish.set()
    await worker.drain([pulling], {_DOOMED_DRAIN})

asyncio.run(main(sys.argv[1], float(sys.argv[2])))
"""
#: A process that connects to the bus as a worker does, prints `connected` and keeps the connection.
_HOLDING = """
import asyncio, sys
from lakehouse.events.bus import BusSettings
from lakehouse.process.supervision import Supervisor
from maintenance.services.queue import TaskQueue

async def main(url: str) -> None:
    await TaskQueue.connect(url, BusSettings(), name="maintenance-worker", loops=Supervisor())
    print("connected", flush=True)
    await asyncio.sleep(3600)

asyncio.run(main(sys.argv[1]))
"""


#: The name of the table behind each uuid.
_TABLES: dict[str, str] = {}


def _uuid_of(table: str) -> str:
    """The uuid of the table named `table`, the same one every time."""
    minted = str(uuid5(NAMESPACE_URL, table))
    _TABLES[minted] = table
    return minted


def _table_of(task: Task) -> str:
    """The name of the table that `task` is about, or its uuid as it stands when this module did not name it."""
    return _TABLES.get(task.uuid, task.uuid)


class _Runs:
    """Which worker ran which table's task, in order.

    Attributes:
        held: The event that a table's run waits for before it ends.
        at_start: A function to call when a table's run starts.
        seen: What that function returned.
    """

    def __init__(self) -> None:
        self.ran: list[tuple[str, str]] = []
        self.held: dict[str, asyncio.Event] = {}
        self.at_start: dict[str, Callable[[], object]] = {}
        self.seen: dict[str, object] = {}

    def of(self, worker: str) -> Callable[[Task], Awaitable[None]]:
        async def run(task: Task) -> None:
            table = _table_of(task)
            if (probe := self.at_start.get(table)) is not None:
                self.seen[table] = probe()
            self.ran.append((worker, table))
            gate = self.held.get(table)
            await (gate.wait() if gate is not None else asyncio.sleep(1.0))

        return run

    def times(self, table: str) -> int:
        return sum(1 for _, ran in self.ran if ran == table)


class _Ended(Exception):  # noqa: N818 — a replica's end, raised where a worker ends its process
    """Raised where a worker would end its process, which here is the test's own."""


class _Replica:
    """One worker with a bus connection of its own, inside the test's process.

    Where the worker would end its process, its loops stop and the reason goes to `ended`.
    """

    def __init__(self, queue: TaskQueue, name: str, runs: _Runs, *, ready: Callable[[], bool], ended: list[str]) -> None:
        self.name = name
        self.ended = ended
        self._queue = queue
        self._worker = Worker(
            queue,
            run=runs.of(name),
            ready=ready,
            heartbeat_seconds=_HEARTBEAT,
            ack_wait_seconds=_ACK_WAIT,
            max_deliver=_MAX_DELIVER,
            max_pass_seconds=600,
            retry_ended_seconds=3600,
            end=self._end_process,
        )
        self._loops = [asyncio.create_task(self._worker.run_tasks()), asyncio.create_task(self._worker.run_due())]

    @classmethod
    async def start(cls, url: str, pod: Pod, name: str, runs: _Runs, *, ready: Callable[[], bool], session_seconds: int) -> _Replica:
        ended: list[str] = []

        def closed(event: str, **_: object) -> NoReturn:
            ended.append(event)
            raise _Ended(event)

        queue = await TaskQueue.connect(url, pod.settings(url, session_seconds), name=_WORKER, loops=Supervisor(end=closed), end=closed)
        return cls(queue, name, runs, ready=ready, ended=ended)

    def _end_process(self, event: str, **extra: object) -> NoReturn:
        self.ended.append(event)
        for loop in self._loops:
            loop.cancel()
        raise _Ended(event)

    def task_loop_failure(self) -> BaseException | None:
        """The error that ended the task loop, or `None` while it runs and after it was stopped."""
        tasks_loop = self._loops[0]
        return tasks_loop.exception() if tasks_loop.done() and not tasks_loop.cancelled() else None

    async def stop(self) -> None:
        self._worker.stop()
        for loop in self._loops:
            loop.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        await self._queue.close()


def _pods_environment(pod: Pod, session_seconds: int) -> dict[str, str]:
    """The environment for a worker's process, with the pod's bus settings in place of any that the test run has."""
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("RASK_BUS_")}
    return {**inherited, **pod.presenting(session_seconds)}


async def _doomed(url: str, pod: Pod, max_pass_seconds: float) -> asyncio.subprocess.Process:
    """Start a worker in a process of its own, with `max_pass_seconds` as the limit on a pass."""
    return await asyncio.create_subprocess_exec(
        *(sys.executable, "-c", _DOOMED, url, str(max_pass_seconds)),
        cwd=REPO,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env=_pods_environment(pod, _LONG_SESSION),
    )


async def _holding(url: str, pod: Pod, log: Path, session_seconds: int) -> asyncio.subprocess.Process:
    """Start a process that only holds a worker's connection to the bus, and that logs to `log`."""
    with log.open("wb") as logged:
        return await asyncio.create_subprocess_exec(
            *(sys.executable, "-c", _HOLDING, url),
            cwd=REPO,
            stdout=asyncio.subprocess.PIPE,
            stderr=logged,
            env=_pods_environment(pod, session_seconds),
        )


async def _said(process: asyncio.subprocess.Process) -> list[str]:
    """The words of the next line that `process` prints. Fails with the exit code when it ended without one."""
    assert process.stdout is not None
    line = await asyncio.wait_for(process.stdout.readline(), 60)
    if not line:
        raise AssertionError(f"the worker said nothing and ended with exit code {await asyncio.wait_for(process.wait(), 30)}")
    return line.decode().split()


async def _until(done: Callable[[], bool | Awaitable[bool]], seconds: float) -> bool:
    """Whether `done` came true within `seconds`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        outcome = done()
        if await outcome if inspect.isawaitable(outcome) else outcome:
            return True
        if loop.time() > deadline:
            return False
        await asyncio.sleep(0.2)


def _declare_the_queue(bus: Rig, home: Path) -> None:
    """Create the streams and consumers with the chart's own stream Job."""
    runs = bus.run_stream_job_until_done(stream_job_script(bus.docs, bus.url), home, 300.0)
    done = runs[-1]
    assert done.returncode == 0, (
        f"the stream Job exited {done.returncode} on each of {len(runs)} runs: {(done.stdout + done.stderr)[-800:]}\n{bus.broker.log_ends()}"
    )


def _the_bus(tmp_path: Path) -> Rig:
    """Start the bus with the chart's users and permissions, and with this module's short waits."""
    tools = Tools.from_env(os.environ)
    values = Path(os.environ.get(VALUES_ENV) or REPO / "chart" / "values.yaml")
    queue_values = (
        *("--set", f"maintenance.queue.ackWaitSeconds={_ACK_WAIT}", "--set", f"maintenance.queue.heartbeatSeconds={_HEARTBEAT}"),
        *("--set", f"maintenance.queue.maxDeliver={_MAX_DELIVER}"),
    )
    docs = render(*DEFAULT_ARGS, "-f", str(values), *RENDER_ARGS, *queue_values)
    bus = Rig(tools, docs, tmp_path / "rig", static={_RIG: _RIG_GRANTS}, session_seconds=_LONG_SESSION)
    issued = {"admin", _WORKER, _CATALOG} & set(bus.table.users) | {_STORE} & set(bus.static)
    assert issued == {"admin", _WORKER, _STORE, _CATALOG}, f"the render with {values} issues no {sorted({'admin', _WORKER, _STORE, _CATALOG} - issued)}"
    bus.start()
    return bus


def _replica_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bus: _Bus) -> tuple[MaintenanceSettings, Pod]:
    """The settings and the pod of a replica that is started as the service starts it.

    Its session on the object store is made up, because no test here reads an object.
    """
    (token := tmp_path / "token").write_text("a projected token")
    monkeypatch.setenv("MAINTENANCE_S3_WEB_IDENTITY_TOKEN_FILE", str(token))
    monkeypatch.setenv("MAINTENANCE_S3_STS_ENDPOINT", "http://store.example:9000")
    pod = bus.rig.pod(_WORKER)
    for name, value in pod.presenting(_LONG_SESSION).items():
        monkeypatch.setenv(name, value)
    settings = MaintenanceSettings.model_validate(
        {
            **{"s3_bucket": "b", "nats_url": bus.rig.url, "drain_seconds": 5},
            **{"task_heartbeat_seconds": _HEARTBEAT, "task_ack_wait_seconds": _ACK_WAIT, "task_max_deliver": _MAX_DELIVER},
        }
    )
    # The reader of store events signs its requests with this session.
    sessions = store_session.SessionCache()
    monkeypatch.setattr(store_session, "SESSIONS", sessions)
    identity = settings.web_identity
    assert identity is not None, "the service holds no web identity, so it would sign with no session"
    session = S3KeyPair(access_key_id="TESTSESSION", secret_access_key=SecretStr("test-only"), session_token=SecretStr("test-only"))
    sessions.keep(identity)  # the service does this at its start, before it holds a session
    sessions.hold(identity, session, asked_at=sessions.now(), lifetime_seconds=3600)
    return settings, pod


#: A database that does not exist. The tasks of these replicas do nothing, so only the drift counts' loop reads from it, and
#: a replica outlives a read that fails.
_NO_DATABASE: Final = DatabaseSettings.model_validate(
    {
        "database_host": "database.invalid",
        "database_name": "catalog",
        "database_credentials_dir": "/nonexistent",
        "database_role": "rask_maintenance",
    }
)


async def _start_replica(stack: AsyncExitStack, replica: tuple[MaintenanceSettings, Pod], bus: _Bus, *, end: EndProcess = end_process) -> TaskQueue:
    """Start a replica as the service starts it, run it until `stack` closes, and return its queue.

    It gets no secret store, so its pod's token is all it can sign in to the bus with.
    """
    settings, pod = replica
    database = open_database(_NO_DATABASE, application_name=DATABASE_APPLICATION_NAME)
    stack.push_async_callback(database.dispose)
    lane = await stack.enter_async_context(
        tasks.running_worker(settings, ready=lambda: True, emitter=NoopEmitter(), control=NoopControlEmitter(), secrets=None, database=database, end=end)
    )
    assert lane is not None, "the replica started with no bus"
    assert bus.rig.reviewer.reviews_of(pod.token_file.read_text()) >= 1, "the replica's queue did not present the token its pod was given"
    return lane


async def _runs_nothing(_task: Task, **_: object) -> None:
    return None


async def _raises(_worker: Worker) -> None:
    raise RuntimeError("a fault no loop handles")


async def _returns(_worker: Worker) -> None:
    return None


def _schedule_of(answer: dict[str, Any] | None) -> str | None:
    """The `Nats-Schedule` header in the answer to a `STREAM.MSG.GET`, or `None` when it found no message."""
    stored = (answer or {}).get("message")
    if not stored or not stored.get("hdrs"):
        return None
    for line in base64.b64decode(stored["hdrs"]).decode().split("\r\n"):
        name, _, value = line.partition(":")
        if name == "Nats-Schedule":
            return value.strip()
    return None


async def _is_held(read: Callable[[], Awaitable[datetime | None]]) -> bool:
    return await read() is not None


def _held_at(answer: dict[str, Any] | None) -> datetime | None:
    """When the `@at` schedule in the answer to a `STREAM.MSG.GET` fires, or `None` when it found no message."""
    schedule = _schedule_of(answer)
    return datetime.strptime(schedule.removeprefix("@at "), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC) if schedule else None


def _write_event(key: str, *, bucket: object = "b") -> bytes:
    """An S3 event about one object write. A `bucket` that is not a string takes the place of the whole bucket record."""
    named = {"name": bucket} if isinstance(bucket, str) else bucket
    return json.dumps({"Records": [{"eventName": "s3:ObjectCreated:Put", "s3": {"bucket": named, "object": {"key": key}}}]}).encode()


async def _never_run(task: Task) -> None:
    raise AssertionError(f"a store-event worker ran the task {task}")


async def _purge_the_claims(rig: Client, _monkeypatch: pytest.MonkeyPatch) -> None:
    purged = await rig.request("$JS.API.STREAM.PURGE.KV_MAINTENANCE_CLAIMS")
    assert purged is not None and purged.get("success") is True, f"the claims were not purged: {purged}"


async def _break_the_renewal(_rig: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fault(self: TaskQueue, key: str, token: str, revision: int, *, within: float) -> int | None:
        raise LookupError(f"a fault no heartbeat handles, renewing {key}")

    monkeypatch.setattr(TaskQueue, "renew", fault)


class _Bus:
    """The bus that the tests of this module share, and what it logged during the running test."""

    def __init__(self, rig: Rig, home: Path) -> None:
        self.rig, self.home = rig, home
        self.broker = rig.broker
        self._before: Counter[str] = Counter()

    async def queue(self, url: str | None = None, *, session_seconds: int = _LONG_SESSION) -> TaskQueue:
        """A worker's connection to the queue, signed in with the token of a pod of its own."""
        target = url or self.rig.url
        return await TaskQueue.connect(target, self.rig.pod(_WORKER).settings(target, session_seconds), name=_WORKER, loops=Supervisor())

    async def client(self, user: str, **kwargs: Any) -> Client:
        return await self.rig.client(user, **kwargs)

    async def observer(self) -> Client:
        return await self.rig.client(_RIG, answer_within=10.0)

    def declare(self) -> None:
        """Create the streams and consumers that are missing."""
        _declare_the_queue(self.rig, self.home)

    async def declare_afresh(self) -> None:
        """Delete the streams and the claims, and create them again empty, so that a test finds nothing of the last one."""
        rig = await self.observer()
        try:
            for stream in (TASKS_STREAM, SCHEDULES_STREAM, STORE_EVENTS_STREAM, f"KV_{CLAIMS_BUCKET}", ARRIVALS_STREAM):
                await rig.request(f"$JS.API.STREAM.DELETE.{stream}")
        finally:
            await rig.close()
        await asyncio.to_thread(self.declare)
        self._before = Counter(self.broker.log_text().splitlines())

    def logged_since(self) -> str:
        """What the servers logged since the running test began.

        Every line has its time to the microsecond, so a new line never equals an old one.
        """
        return "\n".join((Counter(self.broker.log_text().splitlines()) - self._before).elements())

    def refusals(self) -> list[Violation]:
        """The calls of a worker that the bus refused since the running test began."""
        return [v for v in violations(self.logged_since()) if self.rig.mint.user_of(v.user_key) == _WORKER]

    def granted(self) -> int:
        """How many sessions workers have been granted."""
        return sum(1 for d in self.rig.signers.decisions() if (d.event, d.user) == ("bus_session_granted", _WORKER))


@pytest.fixture(scope="module")
def bus(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Bus]:
    home = tmp_path_factory.mktemp("bus")
    rig = _the_bus(home)
    try:
        yield _Bus(rig, home)
    finally:
        rig.stop()


@pytest_asyncio.fixture
async def declared(bus: _Bus) -> AsyncIterator[_Bus]:
    """The bus with an empty queue. The test fails if the bus refuses a worker any call."""
    await bus.declare_afresh()
    yield bus
    assert bus.refusals() == [], "the broker refused the worker a call the chart must grant"


class _Pulls:
    """Every request for work that a worker sends: its subject, its reply inbox, and when it was seen."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str, float]] = []

    async def record(self, msg: Msg) -> None:
        self.seen.append((msg.subject, msg.reply, asyncio.get_running_loop().time()))

    async def next_after(self, count: int, seconds: float) -> float:
        """When the first request after the `count`-th was seen, waiting up to `seconds` for it."""
        assert await _until(lambda: len(self.seen) > count, seconds), "no worker pulled"
        return self.seen[count][2]


class _Fleet:
    """The workers and connections that one test starts. All are stopped at its end."""

    def __init__(self, bus: _Bus) -> None:
        self.bus = bus
        self.replicas: list[_Replica] = []
        self.processes: list[asyncio.subprocess.Process] = []
        self.queues: list[TaskQueue] = []
        self.clients: list[Client] = []
        self.links: list[Link] = []
        #: Loops the test runs itself, cancelled first.
        self.on_stop: list[asyncio.Task[None]] = []

    async def lane(self) -> TaskQueue:
        """A connection to the queue that runs no worker. A test puts its tasks on the queue through it."""
        queue = await self.bus.queue()
        self.queues.append(queue)
        return queue

    async def start(
        self, name: str, runs: _Runs, *, ready: Callable[[], bool] = lambda: True, url: str | None = None, session_seconds: int = _LONG_SESSION
    ) -> _Replica:
        target = url or self.bus.rig.url
        replica = await _Replica.start(target, self.bus.rig.pod(_WORKER), name, runs, ready=ready, session_seconds=session_seconds)
        self.replicas.append(replica)
        return replica

    async def doomed(self, max_pass_seconds: float, url: str | None = None) -> asyncio.subprocess.Process:
        process = await _doomed(url or self.bus.rig.url, self.bus.rig.pod(_WORKER), max_pass_seconds)
        self.processes.append(process)
        return process

    async def rig(self) -> Client:
        client = await self.bus.observer()
        self.clients.append(client)
        return client

    async def client(self, user: str, **kwargs: Any) -> Client:
        client = await self.bus.client(user, **kwargs)
        self.clients.append(client)
        return client

    async def link(self) -> Link:
        link = Link(self.bus.broker.port, self.bus.rig.pki)
        await link.start()
        self.links.append(link)
        return link

    async def pulls(self) -> _Pulls:
        """Record from now on every request for a task."""
        pulls = _Pulls()
        rig = await self.rig()
        await rig.nc.subscribe(f"$JS.API.CONSUMER.MSG.NEXT.{TASKS_STREAM}.{TASK_CONSUMER}", cb=pulls.record)
        await rig.settle()
        return pulls

    def ended(self) -> dict[str, list[str]]:
        """The replicas that would have ended their process, and why."""
        return {replica.name: replica.ended for replica in self.replicas if replica.ended}

    async def stop(self) -> None:
        for running in self.on_stop:
            running.cancel()
        await asyncio.gather(*self.on_stop, return_exceptions=True)
        for process in self.processes:
            if process.returncode is None:
                process.kill()
                await process.wait()
        for replica in self.replicas:
            await replica.stop()
        for client in self.clients:
            await client.close()
        for queue in self.queues:
            await queue.close()
        for link in self.links:
            await link.stop()


@pytest_asyncio.fixture
async def fleet(declared: _Bus) -> AsyncIterator[_Fleet]:
    made = _Fleet(declared)
    try:
        yield made
    finally:
        await made.stop()


def _task(table: str, kind: TaskKind = "table") -> Task:
    return Task(kind=kind, uuid=_uuid_of(table), location=f"s3://bucket/{table}")


# --- a worker's hold on its task --------------------------------------------------------------------------------------


async def _outlived_every_delivery(fleet: _Fleet) -> tuple[TaskQueue, _Runs, bool]:
    """Let one task end its worker on every delivery it may have, then start a healthy worker.

    Returns:
        A connection to the queue, the runs of the healthy worker, and whether the task left the queue.
    """
    lane = await fleet.lane()
    assert await lane.enqueue(_task("killer")) is True, fleet.bus.refusals()
    for _ in range(_MAX_DELIVER):
        hung = await fleet.doomed(1)
        assert await _said(hung) == ["running", _uuid_of("killer")], f"a worker did not take the task its table held; refused: {fleet.bus.refusals()}"
        assert await _until(lambda hung=hung: hung.returncode is not None, 30), "a pass past twice its bound did not end its worker's process"
        assert hung.returncode == _HUNG_EXIT, f"a pass past twice its bound ended its worker's process with exit {hung.returncode}"
    runs = _Runs()
    await fleet.start("next", runs)

    async def killer_ended() -> bool:
        return _uuid_of("killer") not in await lane.held("task", "table")

    return lane, runs, await _until(killer_ended, _ACK_WAIT + 15)


@pytest.mark.asyncio
async def test_a_task_that_outlived_its_worker_on_every_delivery_is_ended_unrun_and_holds_its_tables_next_try(fleet: _Fleet) -> None:
    """A pass that hangs past twice its limit ends its worker. A task that does so every time is dropped, and its table's
    next try is scheduled for later, so that the hourly audit does not queue the same task again at once."""
    lane, runs, ended = await _outlived_every_delivery(fleet)

    async def next_try_held() -> bool:
        return _uuid_of("killer") in await lane.held("schedule", "table")

    # The worker ends the task first and schedules the next try after that, hence the second wait.
    next_try = await _until(next_try_held, 15)

    assert (ended, runs.times("killer"), next_try) == (True, 0, True), f"(ended, runs, next try held); runs: {runs.ran}"


@pytest.mark.asyncio
async def test_a_task_put_late_in_its_workers_pull_stays_with_it_while_it_beats(fleet: _Fleet) -> None:
    """A worker on an idle queue has waited a while when a task comes. Its hold on the task counts from the task's
    arrival, so its heartbeats must keep a second worker from getting the task."""
    lane = await fleet.lane()
    pulls = await fleet.pulls()
    dier = await fleet.doomed(600)
    pulled_at = await pulls.next_after(0, 15)
    await asyncio.sleep(max(0.0, pulled_at + _LATE_IN_PULL - asyncio.get_running_loop().time()))
    assert await lane.enqueue(_task("dying")) is True, fleet.bus.refusals()
    assert await _said(dier) == ["running", _uuid_of("dying")], f"the doomed worker did not take the task; refused: {fleet.bus.refusals()}"
    runs = _Runs()
    await fleet.start("second", runs)

    # Nothing may happen in these three ack waits, so there is no condition to poll for.
    await asyncio.sleep(3 * _ACK_WAIT)

    assert runs.times("dying") == 0, "a live worker's task went to another: its heartbeat did not hold it"


@pytest.mark.asyncio
async def test_a_second_task_for_a_table_whose_task_is_in_flight_is_refused(fleet: _Fleet) -> None:
    lane = await fleet.lane()
    runs = _Runs()
    runs.held["in-flight"] = asyncio.Event()
    await fleet.start("first", runs)
    assert await lane.enqueue(_task("in-flight")) is True, fleet.bus.refusals()
    assert await _until(lambda: runs.times("in-flight") == 1, 15), f"the task never ran; refused: {fleet.bus.refusals()}"

    again = await lane.enqueue(_task("in-flight"))

    assert again is False, "the queue took a second task for a table whose task is in flight"


@pytest.mark.asyncio
async def test_a_killed_workers_task_goes_to_another_worker(fleet: _Fleet) -> None:
    lane = await fleet.lane()
    dier = await fleet.doomed(600)
    assert await lane.enqueue(_task("dying")) is True, fleet.bus.refusals()
    assert await _said(dier) == ["running", _uuid_of("dying")], f"the doomed worker did not take the task; refused: {fleet.bus.refusals()}"
    runs = _Runs()
    await fleet.start("second", runs)

    dier.kill()
    await dier.wait()

    assert await _until(lambda: runs.times("dying") == 1, _ACK_WAIT + 15), f"a dead worker's task never reached the other; refused: {fleet.bus.refusals()}"


@pytest.mark.asyncio
async def test_a_worker_the_bus_stops_answering_mid_pass_ends_its_process_before_its_task_runs_elsewhere(fleet: _Fleet) -> None:
    """A worker that is cut off cannot know whether its task was given away. It must be gone before another worker starts
    on the table, also when its log collector does not answer."""
    lane = await fleet.lane()
    link = await fleet.link()
    stranded = await fleet.doomed(600, url=link.url)
    assert await lane.enqueue(_task("cut")) is True, fleet.bus.refusals()
    assert await _said(stranded) == ["running", _uuid_of("cut")], f"the stranded worker did not take the task; refused: {fleet.bus.refusals()}"
    runs = _Runs()
    runs.at_start["cut"] = lambda: stranded.returncode
    await fleet.start("second", runs)

    outage = asyncio.create_task(link.cut(4 * _ACK_WAIT))
    assert await _until(lambda: link.down, 5), "the link was never cut"
    # The last heartbeat was answered before the cut, so the worker's hold ends within one ack wait from here.
    ended_itself = await _until(lambda: stranded.returncode is not None, _ACK_WAIT)
    moved = await _until(lambda: runs.times("cut") == 1, _ACK_WAIT + 15)
    await outage

    assert ended_itself and stranded.returncode == _HUNG_EXIT, f"a worker the bus stopped answering ran its pass past its lease (exit {stranded.returncode})"
    assert moved, f"a stranded worker's task never reached the other; refused: {fleet.bus.refusals()}"
    assert runs.seen["cut"] == _HUNG_EXIT, "the task went to another worker while the one the bus stopped answering still ran it"


@pytest.mark.asyncio
async def test_a_worker_whose_drain_ends_mid_pass_ends_its_process_before_its_task_runs_elsewhere(fleet: _Fleet) -> None:
    lane = await fleet.lane()
    stopping = await fleet.doomed(600)
    assert await lane.enqueue(_task("drained")) is True, fleet.bus.refusals()
    assert await _said(stopping) == ["running", _uuid_of("drained")], f"the stopping worker did not take the task; refused: {fleet.bus.refusals()}"
    runs = _Runs()
    runs.at_start["drained"] = lambda: stopping.returncode
    await fleet.start("second", runs)
    assert stopping.stdin is not None

    stopping.stdin.write(b"stop\n")
    await stopping.stdin.drain()

    ended_itself = await _until(lambda: stopping.returncode is not None, _DOOMED_DRAIN + 5)
    assert ended_itself and stopping.returncode == _HUNG_EXIT, f"a worker whose drain ended mid-pass kept its pass (exit {stopping.returncode})"
    assert await _until(lambda: runs.times("drained") == 1, _ACK_WAIT + 15), f"a drained worker's task never reached the other; refused: {fleet.bus.refusals()}"
    assert runs.seen["drained"] == _HUNG_EXIT, "the task went to another worker while the one draining still ran it"


class _CutSettle(BaseModel):
    """The exit code of a worker whose pass ended while the bus was cut, and what became of its task.

    Attributes:
        moved: The other worker got the task.
        put_again: Once the bus was back, the queue took a second task for the table.
    """

    exit: int | None
    moved: bool
    put_again: bool


async def _a_pass_ends_in_a_bus_cut(fleet: _Fleet) -> _CutSettle:
    lane = await fleet.lane()
    link = await fleet.link()
    settler = await fleet.doomed(600, url=link.url)
    assert await lane.enqueue(_task("settled")) is True, fleet.bus.refusals()
    assert await _said(settler) == ["running", _uuid_of("settled")], f"the settling worker did not take the task; refused: {fleet.bus.refusals()}"
    runs = _Runs()
    release = runs.held["settled"] = asyncio.Event()
    await fleet.start("second", runs)
    outage = asyncio.create_task(link.cut(4 * _ACK_WAIT))
    # The pass must end after the cut, so that its acknowledgement cannot get through.
    assert await _until(lambda: link.down, 5), "the link was never cut"
    assert settler.stdin is not None
    settler.stdin.write(b"finish\n")
    await settler.stdin.drain()
    await _until(lambda: settler.returncode is not None, 2 * _ACK_WAIT)
    moved = await _until(lambda: runs.times("settled") == 1, _ACK_WAIT + 15)
    await outage
    # The queue takes this only if a late acknowledgement freed the task that the other worker still runs.
    put_again = await lane.enqueue(_task("settled"))
    release.set()
    return _CutSettle(exit=settler.returncode, moved=moved, put_again=put_again)


@pytest.mark.asyncio
async def test_a_worker_whose_pass_ends_in_a_bus_cut_ends_its_process_and_frees_nothing_once_the_bus_is_back(fleet: _Fleet) -> None:
    """A refused second task shows that nothing was freed only if the other worker did get the first, hence `moved`."""
    settled = await _a_pass_ends_in_a_bus_cut(fleet)

    assert settled == _CutSettle(exit=_HUNG_EXIT, moved=True, put_again=False)


@pytest.mark.asyncio
async def test_a_task_delivered_as_its_workers_pull_runs_out_runs_on_that_delivery(fleet: _Fleet, maintenance_metrics: Measured) -> None:
    """On a slow network the server keeps a worker's request for work open a little longer than the worker's own clock
    says. A task sent in that gap must still be read, or it would wait for a second delivery.

    The link slows what the worker sends, which opens the gap, and the task is put in the middle of it.
    """
    pulls = await fleet.pulls()
    link = await fleet.link()
    link.lag(_PULL_TRANSIT)
    lane = await fleet.lane()
    runs = _Runs()
    await fleet.start("puller", runs, url=link.url)
    arrived = await pulls.next_after(len(pulls.seen), 15)
    # The server keeps this request open until `arrived + _FETCH_SECONDS`. The worker sent it `_PULL_TRANSIT` earlier, so
    # by its own clock the wait is over that much sooner.
    await asyncio.sleep(arrived + _FETCH_SECONDS - _PULL_TRANSIT / 2 - asyncio.get_running_loop().time())

    assert await lane.enqueue(_task("in-transit")) is True, fleet.bus.refusals()

    assert await _until(lambda: runs.times("in-transit") == 1, _ACK_WAIT + 15), f"the task never ran: {runs.ran}"
    assert maintenance_metrics.by("maintenance.tasks.redelivered", "lance.maintenance.kind") == {}, (
        "the task ran only on a second delivery: its first went to a pull its worker had stopped reading"
    )


@pytest.mark.asyncio
async def test_a_task_delivered_to_a_pull_its_worker_gave_up_on_runs_once_on_the_worker_that_pulls_next(fleet: _Fleet) -> None:
    """After a reconnect an old request for work can reach the bus again, and a task be sent to a worker that is busy and
    does not expect it. That worker must not run it later, because by then another has it."""
    lane = await fleet.lane()
    pulls = await fleet.pulls()
    runs = _Runs()
    release_first = runs.held["first"] = asyncio.Event()
    release_late = runs.held["late"] = asyncio.Event()
    beta_ready = asyncio.Event()
    await fleet.start("alpha", runs)
    await fleet.start("beta", runs, ready=beta_ready.is_set)
    assert await lane.enqueue(_task("first")) is True
    assert await _until(lambda: runs.times("first") == 1, 15), f"the first task never ran; refused: {fleet.bus.refusals()}"
    # Send alpha's last request for work again, as a reconnect would. The next task is the answer to it.
    rig = await fleet.rig()
    await rig.nc.publish(pulls.seen[-1][0], json.dumps({"batch": 1, "expires": 30_000_000_000}).encode(), reply=pulls.seen[-1][1])
    await rig.settle()
    assert await lane.enqueue(_task("late")) is True
    beta_ready.set()
    assert await _until(lambda: runs.times("late") == 1, _ACK_WAIT + 15), f"a task delivered to a pull its worker gave up on was never handed on: {runs.ran}"

    release_first.set()
    # Alpha is free now and must not run the late task. Nothing may happen, so there is no condition to poll for.
    await asyncio.sleep(_ACK_WAIT)
    release_late.set()

    late = [name for name, uuid in runs.ran if uuid == "late"]
    assert late == ["beta"], f"a task ran off a delivery to a pull its worker had given up on, beside its redelivery: {late}"
    assert fleet.ended() == {}, f"an in-process replica ended where a worker ends its process: {fleet.ended()}"


@pytest.mark.asyncio
async def test_a_late_ack_that_frees_a_live_passs_task_lets_no_second_pass_of_its_table_run_beside_it(fleet: _Fleet) -> None:
    """The network can deliver the acknowledgement of a worker that lost its task while another runs it. The queue then
    takes a new task for the table, which must wait for the running pass because that pass holds a claim on the table."""
    lane = await fleet.lane()
    rig = await fleet.rig()
    deliveries: list[Msg] = []

    async def delivered(msg: Msg) -> None:
        if msg.subject.endswith(f".{_uuid_of('fenced')}"):
            deliveries.append(msg)

    await rig.nc.subscribe(f"{INBOX_PREFIX}.>", cb=delivered)
    await rig.settle()
    runs = _Runs()
    release = runs.held["fenced"] = asyncio.Event()
    await fleet.start("alpha", runs)
    assert await lane.enqueue(_task("fenced")) is True
    assert await _until(lambda: runs.times("fenced") == 1 and bool(deliveries), 15), f"the fenced task never ran; refused: {fleet.bus.refusals()}"
    # Stands in for the late acknowledgement.
    await rig.nc.publish(deliveries[0].reply, b"+ACK")
    await rig.settle()

    async def freed() -> bool:
        return _uuid_of("fenced") not in await lane.held("task", "table")

    assert await _until(freed, 10), "a late ack did not free the task a live pass holds"
    assert await lane.enqueue(_task("fenced")) is True, "the queue refused a task for a table whose task a late ack freed"
    # The new task must not start in this time, so there is no condition to poll for.
    await asyncio.sleep(2 * _ACK_WAIT)
    beside = runs.times("fenced")
    release.set()

    assert beside == 1, f"a pass ran beside another of its table once a late ack freed its task: {runs.ran}"
    assert await _until(lambda: runs.times("fenced") == 2, _ACK_WAIT + 30), f"the table's next task never ran once its pass ended: {runs.ran}"
    assert fleet.ended() == {}, f"an in-process replica ended where a worker ends its process: {fleet.ended()}"


# --- bursts, and a table's tasks put at once --------------------------------------------------------------------------

_BURST = [_task(f"burst-{n}") for n in range(6)]


@pytest.mark.asyncio
async def test_a_burst_of_follow_ups_holds_one_per_table(fleet: _Fleet) -> None:
    """Several replicas can ask for a later pass of one table at the same moment. One request is kept, and the bus's
    refusal of the others means that the table is covered, so it is no error."""
    lane = await fleet.lane()
    due = datetime.now(UTC) + timedelta(hours=1)

    held = [sorted(await asyncio.gather(*(lane.follow_up(task, due) for _ in range(3)), return_exceptions=True), key=repr) for task in _BURST]

    assert held == [[False, False, True]] * len(_BURST), f"a burst held other than one follow-up per table: {held}"


@pytest.mark.asyncio
async def test_each_follow_up_of_a_burst_runs_once(fleet: _Fleet) -> None:
    lane = await fleet.lane()
    runs = _Runs()
    await fleet.start("first", runs)
    await fleet.start("second", runs)
    due = datetime.now(UTC) + timedelta(seconds=2)
    for task in _BURST:
        assert await lane.follow_up(task, due) is True
    assert await _until(lambda: all(runs.times(_table_of(task)) for task in _BURST), 30), f"the burst's passes did not all run: {runs.ran}"

    # A task that was not acknowledged would come back in this time.
    await asyncio.sleep(_ACK_WAIT + 1)

    assert Counter(table for _, table in runs.ran) == Counter(_table_of(task) for task in _BURST), f"a burst's pass ran other than once: {runs.ran}"


async def _a_held_burst(fleet: _Fleet) -> list[tuple[str, str]]:
    """Run a burst of follow-ups with two ready workers and one that is not ready, and return who ran what, in order.

    Each worker is kept in its first pass until two have started, so the second pass can only go to the other worker.
    """
    lane = await fleet.lane()
    runs = _Runs()
    released = asyncio.Event()
    for task in _BURST:
        runs.held[_table_of(task)] = released
    await fleet.start("first", runs)
    await fleet.start("second", runs)
    await fleet.start("not-ready", runs, ready=lambda: False)
    due = datetime.now(UTC) + timedelta(seconds=2)
    for task in _BURST:
        assert await lane.follow_up(task, due) is True
    assert await _until(lambda: len(runs.ran) == 2, 30), f"the two ready workers did not each take a pass: {runs.ran}; refused: {fleet.bus.refusals()}"
    holding = list(runs.ran)
    released.set()
    assert await _until(lambda: all(runs.times(_table_of(task)) for task in _BURST), 30), f"the burst's passes did not all run: {runs.ran}"
    return holding + runs.ran[2:]


@pytest.mark.asyncio
async def test_a_burst_is_shared_by_the_ready_workers_alone(fleet: _Fleet) -> None:
    ran = await _a_held_burst(fleet)

    assert {name for name, _ in ran[:2]} == {"first", "second"}, f"the two ready workers did not share the burst: {ran}"
    assert "not-ready" not in {name for name, _ in ran}, f"a worker that was not ready took a pass: {ran}"


@pytest.mark.asyncio
async def test_three_puts_of_one_tables_task_at_once_queue_one(fleet: _Fleet) -> None:
    lane = await fleet.lane()

    put = sorted(await asyncio.gather(*(lane.enqueue(_task("busy")) for _ in range(3)), return_exceptions=True), key=repr)

    assert put == [False, False, True], f"three puts of one table's task at once queued other than one: {put}"


async def _a_follow_up_fires_while_its_tables_task_runs(fleet: _Fleet) -> tuple[TaskQueue, _Runs, int]:
    """Keep a table's task running until after its follow-up is due, then let it finish.

    Returns:
        A connection to the queue, the runs, and how many passes of the table had started before the task finished.
    """
    lane = await fleet.lane()
    runs = _Runs()
    release = runs.held["busy"] = asyncio.Event()
    await fleet.start("first", runs)
    assert await lane.enqueue(_task("busy")) is True
    assert await _until(lambda: runs.times("busy") == 1, 15), f"the busy table's task never ran; refused: {fleet.bus.refusals()}"
    assert await lane.follow_up(_task("busy"), datetime.now(UTC) + timedelta(seconds=1)) is True
    # The follow-up comes due in this time and must not start a pass, so there is no condition to poll for.
    await asyncio.sleep(4)
    beside = runs.times("busy")
    release.set()
    return lane, runs, beside


@pytest.mark.asyncio
async def test_a_follow_up_that_fires_while_its_tables_task_runs_passes_the_table_only_once_the_task_is_done(fleet: _Fleet) -> None:
    """The follow-up must not be dropped, because the running pass may have read the table before the commit that asked for
    the follow-up."""
    lane, runs, beside = await _a_follow_up_fires_while_its_tables_task_runs(fleet)

    async def passed_and_freed() -> bool:
        return runs.times("busy") == 2 and not await lane.held("task", "table")

    assert beside == 1, "a follow-up was passed while a task still held its table"
    assert await _until(passed_and_freed, _FOLLOW_UP_WAIT), f"the follow-up was never passed, or its table stayed held: {runs.ran}"


# --- claims -----------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_claim_and_its_renewal_asked_again_find_their_own_token_standing(fleet: _Fleet) -> None:
    """A worker that did not get the answer asks again. It must find that it holds the claim."""
    lane = await fleet.lane()
    mine = await lane.claim("table.asked-again", "mine", within=10)
    assert mine is not None, "the commit lane's connection could not claim a free table"
    renewed = await lane.renew("table.asked-again", "mine", mine, within=10)
    assert renewed is not None, "a claim's holder could not renew it"

    again = (await lane.renew("table.asked-again", "mine", mine, within=10), await lane.claim("table.asked-again", "mine", within=10))

    assert again == (renewed, renewed), "a renewal or a claim asked again after its answer was lost was refused"


@pytest.mark.asyncio
async def test_a_claim_another_holds_is_neither_taken_nor_renewed(fleet: _Fleet) -> None:
    """The other worker's renewal names an old revision, as that of a former holder would."""
    lane = await fleet.lane()
    mine = await lane.claim("table.held", "mine", within=10)
    assert mine is not None, "the commit lane's connection could not claim a free table"
    assert await lane.renew("table.held", "mine", mine, within=10) is not None, "a claim's holder could not renew it"

    taken = (await lane.renew("table.held", "theirs", mine, within=10), await lane.claim("table.held", "theirs", within=10))

    assert taken == (None, None), "a stale renewal or a claim took a claim another holds"


@pytest.mark.asyncio
async def test_a_release_naming_a_revision_a_renewal_moved_frees_its_holders_claim(fleet: _Fleet) -> None:
    """A worker that did not get the answer to its last renewal knows only the revision before it."""
    lane = await fleet.lane()
    mine = await lane.claim("table.released", "mine", within=10)
    assert mine is not None, "the commit lane's connection could not claim a free table"
    assert await lane.renew("table.released", "mine", mine, within=10) is not None, "a claim's holder could not renew it"

    await lane.release("table.released", "mine", mine)

    assert await lane.claim("table.released", "theirs", within=10) is not None, "a release refused for a moved revision left its holder's claim standing"


@pytest.mark.asyncio
async def test_a_release_by_a_former_holder_leaves_the_current_holders_claim(fleet: _Fleet) -> None:
    lane = await fleet.lane()
    mine = await lane.claim("table.passed-on", "mine", within=10)
    assert mine is not None, "the commit lane's connection could not claim a free table"
    await lane.release("table.passed-on", "mine", mine)
    theirs = await lane.claim("table.passed-on", "theirs", within=10)
    assert theirs is not None, "a released claim could not be taken"

    await lane.release("table.passed-on", "mine", mine)

    assert await lane.claim("table.passed-on", "mine", within=10) is None, "a release by a former holder freed the claim another holds"


# --- a replica started as the service starts it -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("loop", [pytest.param(_raises, id="with-an-error"), pytest.param(_returns, id="without-one")])
async def test_a_loop_that_ends_ends_its_replica(
    declared: _Bus, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loop: Callable[[Worker], Awaitable[None]]
) -> None:
    """Otherwise the replica would stay ready while the work of that loop is never done."""
    ended: list[tuple[str, object]] = []

    def record_the_end(event: str, **extra: object) -> None:
        ended.append((event, extra.get("loop")))

    monkeypatch.setattr(tasks, "run_task", _runs_nothing)
    monkeypatch.setattr(Worker, "run_due", loop)
    settings = _replica_settings(tmp_path, monkeypatch, declared)
    async with AsyncExitStack() as stack:
        await _start_replica(stack, settings, declared, end=cast("EndProcess", record_the_end))
        assert await _until(lambda: bool(ended), 20), "the loop moving fired schedules ended and its replica went on"
    assert ended == [("background_work_ended", "maintenance-due")]


_CADENCES = [Task(kind="audit").subject("schedule"), Task(kind="scan").subject("schedule")]


async def _cadences_held(reader: Client) -> list[bool]:
    answers = [await reader.request(f"$JS.API.STREAM.MSG.GET.{SCHEDULES_STREAM}", {"last_by_subj": subject}) or {} for subject in _CADENCES]
    return ["message" in answer for answer in answers]


@pytest.mark.asyncio
async def test_a_replica_puts_back_the_schedules_the_bus_lost(fleet: _Fleet, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The schedules of the audit and the scan are there when a replica has started, and come back after they are lost."""
    monkeypatch.setattr(tasks, "run_task", _runs_nothing)
    monkeypatch.setattr(tasks, "_CADENCE_SECONDS", 2.0)
    settings = _replica_settings(tmp_path, monkeypatch, fleet.bus)
    reader = await fleet.rig()
    async with AsyncExitStack() as stack:
        await _start_replica(stack, settings, fleet.bus)
        # Read once. If this polled, the loop that puts lost schedules back could hide that the start did not set them.
        assert await _cadences_held(reader) == [True, True], "a replica started without the audit's and the scan's schedules"
        for subject in _CADENCES:
            await reader.request(f"$JS.API.STREAM.PURGE.{SCHEDULES_STREAM}", {"filter": subject})

        put_back = await _until(lambda: _all_held(reader), 10)
    assert put_back, "the schedules the bus lost were never put back"


async def _all_held(reader: Client) -> bool:
    return await _cadences_held(reader) == [True, True]


# --- a worker's session ----------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_worker_renews_its_session_on_its_client_while_a_pass_runs(fleet: _Fleet) -> None:
    """A pass can last longer than a session on the bus. The worker must renew in time, twice here, so that the bus never
    ends its session, and the task runs once and is acknowledged."""
    bus, runs = fleet.bus, _Runs()
    release = runs.held["renewing"] = asyncio.Event()
    lane = await fleet.lane()
    with bus.rig.sessions_of(_SHORT_SESSION):
        replica = await fleet.start("renewing", runs, session_seconds=_SHORT_SESSION)
        granted = bus.granted()
        assert await lane.enqueue(_task("renewing")) is True, fleet.bus.refusals()
        assert await _until(lambda: runs.times("renewing") == 1, 15), f"the task never ran; refused: {fleet.bus.refusals()}"
        renewed = await _until(lambda: bus.granted() - granted >= 2, 2 * _SHORT_SESSION + 15)
        release.set()
        rig = await fleet.rig()

        async def acknowledged() -> bool:
            state = await rig.request(f"$JS.API.CONSUMER.INFO.{TASKS_STREAM}.{TASK_CONSUMER}") or {}
            return (state.get("num_pending"), state.get("num_ack_pending")) == (0, 0)

        settled = await _until(acknowledged, 15)
    expired = [line for line in bus.logged_since().splitlines() if f'/APP/user:{_WORKER}" - ->> [-ERR' in line and "User Authentication Expired" in line]
    assert (renewed, replica.ended, expired, runs.times("renewing"), settled) == (True, [], [], 1, True), (
        f"renewed twice: {renewed}, ended: {replica.ended}, the bus ended {len(expired)} sessions, ran {runs.times('renewing')} times, acknowledged: {settled}"
    )


@pytest.mark.asyncio
async def test_a_worker_whose_session_the_bus_ends_ends_its_process(fleet: _Fleet, tmp_path: Path) -> None:
    """A pod that was not restarted after sessions were made shorter renews too late. nats-py closes the connection for good
    when the bus ends its session, so the worker must end too and let a new container sign in."""
    bus = fleet.bus
    log = tmp_path / "holding.log"
    with bus.rig.sessions_of(_SHORT_SESSION):
        holding = await _holding(bus.rig.url, bus.rig.pod(_WORKER), log, _LONG_SESSION)
        fleet.processes.append(holding)
        assert await _said(holding) == ["connected"], f"a worker could not connect presenting its pod's token: {log.read_text()[-600:]}"
        ended = await _until(lambda: holding.returncode is not None, _SHORT_SESSION + 20)
    assert (ended, holding.returncode, "maintenance_bus_closed" in log.read_text()) == (True, _HUNG_EXIT, True), (
        f"a worker whose session the bus ended kept its process or ended otherwise (exit {holding.returncode}): {log.read_text()[-600:]}"
    )


@pytest.mark.asyncio
async def test_a_worker_whose_renewal_the_signers_cannot_answer_says_so_once_and_asks_again(fleet: _Fleet, tmp_path: Path) -> None:
    """The service that signs sessions is away when a worker must renew. The worker logs that once, keeps its process and
    signs in again with its pod's token when the service is back. Its environment holds no credential at all, and its log
    and its pod's files hold no signing key and no user JWT."""
    bus = fleet.bus
    log, pod = tmp_path / "holding.log", bus.rig.pod(_WORKER)
    token = pod.token_file.read_text()
    with bus.rig.sessions_of(_SHORT_SESSION):
        holding = await _holding(bus.rig.url, pod, log, _SHORT_SESSION)
        fleet.processes.append(holding)
        began = asyncio.get_running_loop().time()
        assert await _said(holding) == ["connected"], f"a worker could not connect presenting its pod's token: {log.read_text()[-600:]}"
        environment = dict(line.split("=", 1) for line in Path(f"/proc/{holding.pid}/environ").read_text(errors="replace").split("\0") if "=" in line)
        # The renewal comes 15 s in. The signers stop 5 s before it and stay away until after the session's end.
        await asyncio.sleep(max(0.0, began + _SHORT_SESSION - 10 - asyncio.get_running_loop().time()))
        await asyncio.to_thread(bus.rig.signers.stop)
        away = await _until(lambda: holding.returncode is not None, _SIGNERS_AWAY)
        reviewed = bus.rig.reviewer.reviews_of(token)
        await asyncio.to_thread(bus.rig.signers.start)
        again = await _until(lambda: bus.rig.reviewer.reviews_of(token) > reviewed, 20)
        kept = not await _until(lambda: holding.returncode is not None, 5)
    said = log.read_text()
    assert (away, again, kept, said.count("maintenance_bus_error")) == (False, True, True, 1), (
        f"exited while the signers were away: {away}, connected again after: {again}, kept its process: {kept}, said its"
        f" bus was away {said.count('maintenance_bus_error')} times (exit {holding.returncode}): {said[-600:]}"
    )
    assert secrets_in([pod.home, log], {"the worker's process": environment}, bus.rig.reviewer.tokens()) == []


# --- store events -----------------------------------------------------------------------------------------------------


class _StoreEvents:
    """A worker that handles store events with the service's own code, and a database that says which table holds an object.

    The worker ends an event it cannot handle on the third delivery, the last that the consumer allows.
    """

    def __init__(self, fleet: _Fleet, control: Path, *, database_url: str, lane: Database) -> None:
        self.fleet = fleet
        self.control = control
        self.database_url = database_url
        self.lane = lane
        self.handled: list[float] = []
        self._loops: list[asyncio.Task[None]] = []

    def claim(self, table: str, *, readable: bool) -> None:
        """Register `table` at `s3://b/<table>`. Unless `readable`, the database then stops taking connections."""
        seeding.put_table(self.database_url, _uuid_of(table), name=f"lance_catalog$db${table}", location=f"s3://b/{table}", laid_out=False)
        if not readable:
            seeding.take_away(self.database_url)

    def make_readable(self) -> None:
        seeding.give_back(self.database_url)

    async def deliver(self, body: bytes) -> None:
        queue = await self.fleet.lane()
        replica = StoreEvents(MaintenanceSettings(s3_bucket="b", control_root=str(self.control), commit_pass_delay_seconds=3600), queue, database=self.lane)
        loop = asyncio.get_running_loop()

        async def handle(event: bytes) -> int:
            self.handled.append(loop.time())
            return await replica.hold_passes(event)

        worker = Worker(
            queue,
            run=_never_run,
            ready=lambda: True,
            heartbeat_seconds=_HEARTBEAT,
            ack_wait_seconds=_ACK_WAIT,
            max_deliver=_MAX_DELIVER + 1,
            max_pass_seconds=600,
            retry_ended_seconds=3600,
            store_events=handle,
        )
        self._loops.append(asyncio.create_task(worker.run_store_events()))
        store = await self.fleet.client(_STORE)
        await store.nc.publish("store.events", body)
        await store.settle()

    async def settled_after(self, deliveries: int, seconds: float) -> bool:
        """Whether, within `seconds`, the event had been handled `deliveries` times and was gone from its stream."""
        reader = await self.fleet.rig()

        async def settled() -> bool:
            state = (await reader.request(f"$JS.API.STREAM.INFO.{STORE_EVENTS_STREAM}") or {}).get("state", {})
            return len(self.handled) == deliveries and state.get("messages") == 0

        return await _until(settled, seconds)

    async def follow_up_held(self, table: str) -> bool:
        reader = await self.fleet.rig()
        subject = Task(kind="table", uuid=_uuid_of(table)).follow_up_subject("schedule")
        return _held_at(await reader.request(f"$JS.API.STREAM.MSG.GET.{SCHEDULES_STREAM}", {"last_by_subj": subject})) is not None

    def waits(self) -> list[int]:
        return [round(later - earlier) for earlier, later in pairwise(self.handled)]

    async def stop(self) -> None:
        for running in self._loops:
            running.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)


@pytest_asyncio.fixture
async def lane_database(
    postgres: PostgresServer, postgres_database: PostgresDatabase, issue_credential: CredentialIssuer, tmp_path: Path
) -> AsyncIterator[Database]:
    """Maintenance's connection pool on the test's database, opened on the test's own event loop because the workers that
    use it run there."""
    settings = pool_settings(postgres, postgres_database, tmp_path / "maintenance-credential", issue_credential(ROLES.maintenance), role=ROLES.maintenance)
    database = open_database(settings, application_name=DATABASE_APPLICATION_NAME)
    try:
        yield database
    finally:
        seeding.give_back(postgres_database.url)
        await database.dispose()


@pytest_asyncio.fixture
async def store_events(
    fleet: _Fleet, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres_database: PostgresDatabase, lane_database: Database
) -> AsyncIterator[_StoreEvents]:
    # The real delay is random. With 6 s per delivery so far, the tests can tell which delivery a wait came after.
    monkeypatch.setattr(worker_queue, "redelivery_delay", lambda delivered: 6.0 * delivered)
    control = tmp_path / "control"
    control.mkdir()
    made = _StoreEvents(fleet, control, database_url=postgres_database.url, lane=lane_database)
    try:
        yield made
    finally:
        await made.stop()


@pytest.mark.asyncio
async def test_a_store_event_whose_pass_is_held_is_acknowledged(store_events: _StoreEvents, maintenance_metrics: Measured) -> None:
    store_events.claim("held", readable=True)

    await store_events.deliver(_write_event("held/data/a.lance"))

    assert await store_events.settled_after(1, 30), f"the event was not settled on its first delivery: {store_events.handled}"
    assert await store_events.follow_up_held("held"), "the event's table holds no pass"
    assert maintenance_metrics.by("maintenance.store_events.settled", "lance.maintenance.outcome") == {"held": 1}


@pytest.mark.asyncio
async def test_a_store_event_that_is_no_store_event_is_ended_at_once(store_events: _StoreEvents, maintenance_metrics: Measured) -> None:
    await store_events.deliver(_write_event("held/data/b.lance", bucket=["b"]))

    assert await store_events.settled_after(1, 30), f"the event that is no store event was delivered again: {store_events.handled}"
    assert maintenance_metrics.by("maintenance.store_events.settled", "lance.maintenance.outcome") == {"unreadable": 1}


@pytest.mark.asyncio
async def test_a_store_event_whose_row_the_database_did_not_answer_comes_back_after_its_retry_delay(
    store_events: _StoreEvents, maintenance_metrics: Measured
) -> None:
    store_events.claim("flaky", readable=False)
    await store_events.deliver(_write_event("flaky/data/c.lance"))
    assert await _until(lambda: len(store_events.handled) == 1, 30), "the event the database did not answer was never handled"

    store_events.make_readable()

    assert await store_events.settled_after(2, 60), f"the event the database did not answer once was not settled: {store_events.handled}"
    assert 5 <= store_events.waits()[0] < 10, f"the refused event came back after {store_events.waits()} s, not after its retry delay"
    assert await store_events.follow_up_held("flaky"), "the event's table holds no pass once its row was read"
    assert maintenance_metrics.by("maintenance.store_events.settled", "lance.maintenance.outcome") == {"retried": 1, "held": 1}


@pytest.mark.asyncio
async def test_a_store_event_the_database_answers_on_no_delivery_is_ended_on_its_last(store_events: _StoreEvents, maintenance_metrics: Measured) -> None:
    store_events.claim("locked", readable=False)

    await store_events.deliver(_write_event("locked/data/d.lance"))

    assert await store_events.settled_after(3, 90), f"the event the database answered on no delivery was not ended: {store_events.handled}"
    waits = store_events.waits()
    assert 5 <= waits[0] < 10 and 11 <= waits[1] < 17, f"the refused event came back after {waits} s, not after each delivery's retry delay"
    assert not await store_events.follow_up_held("locked"), "an event that was ended held its table's pass"
    assert maintenance_metrics.by("maintenance.store_events.settled", "lance.maintenance.outcome") == {"retried": 2, "ended": 1}


# --- commit announcements ---------------------------------------------------------------------------------------------


def _write_announcement(location: str) -> bytes:
    """An announcement of a write at `location`. It names no table uuid, so the worker must look the table up."""
    event = {"run": {"facets": {LANCE_FACET: {"operation": "append"}}}, "outputs": [{"name": "db.t", "facets": {"dataSource": {"uri": location}}}]}
    return json.dumps({"specversion": "1.0", "id": f"announced-{location}", "source": "rask/lane", "type": "rask.test.lane.v1", "data": event}).encode()


class _Announcements(_StoreEvents):
    """The same for the catalog's announcements of writes. The worker ends one it cannot handle on delivery `_MAX_DELIVER`."""

    async def deliver(self, body: bytes) -> None:
        queue = await self.fleet.lane()
        arrivals = Arrivals(
            MaintenanceSettings(s3_bucket="b", control_root=str(self.control), commit_pass_delay_seconds=3600), queue, secrets=None, database=self.lane
        )
        loop = asyncio.get_running_loop()

        async def handle(announced: bytes) -> ArrivalOutcome:
            self.handled.append(loop.time())
            return await arrivals.hold_task(announced)

        worker = Worker(
            queue,
            run=_never_run,
            ready=lambda: True,
            heartbeat_seconds=_HEARTBEAT,
            ack_wait_seconds=_ACK_WAIT,
            max_deliver=_MAX_DELIVER,
            max_pass_seconds=600,
            retry_ended_seconds=3600,
            arrivals=handle,
        )
        self._loops.append(asyncio.create_task(worker.run_arrivals()))
        catalog = await self.fleet.client(_CATALOG, answer_within=10.0)
        await catalog.publish("lineage.events.v1", body, timeout=10)

    async def settled_after(self, deliveries: int, seconds: float) -> bool:
        """Whether, within `seconds`, the announcement had been handled `deliveries` times and none was outstanding."""
        reader = await self.fleet.rig()

        async def settled() -> bool:
            state = await reader.request(f"$JS.API.CONSUMER.INFO.{ARRIVALS_STREAM}.{ARRIVALS_CONSUMER}") or {}
            return len(self.handled) == deliveries and (state.get("num_pending"), state.get("num_ack_pending")) == (0, 0)

        return await _until(settled, seconds)

    def lane_calls(self) -> set[str]:
        """The worker's calls to the bus about announcements since the test began, all acknowledgements as one subject."""
        key = self.fleet.bus.rig.mint.who(_WORKER)
        calls = {call.subject for call in client_calls(self.fleet.bus.logged_since()).get(key, set()) if f".{ARRIVALS_STREAM}." in call.subject}
        return {f"$JS.ACK.{ARRIVALS_STREAM}.{ARRIVALS_CONSUMER}.>" if subject.startswith("$JS.ACK.") else subject for subject in calls}


@pytest_asyncio.fixture
async def announcements(
    fleet: _Fleet, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres_database: PostgresDatabase, lane_database: Database
) -> AsyncIterator[_Announcements]:
    # The real delay is random. With 6 s per delivery so far, the test can tell which delivery a wait came after.
    monkeypatch.setattr(worker_queue, "redelivery_delay", lambda delivered: 6.0 * delivered)
    control = tmp_path / "control"
    control.mkdir()
    made = _Announcements(fleet, control, database_url=postgres_database.url, lane=lane_database)
    try:
        yield made
    finally:
        await made.stop()


@pytest.mark.asyncio
async def test_an_announcement_whose_pass_is_held_is_acknowledged(announcements: _Announcements, maintenance_metrics: Measured) -> None:
    announcements.claim("held", readable=True)

    await announcements.deliver(_write_announcement("s3://b/held"))

    assert await announcements.settled_after(1, 30), f"the announcement was not settled on its first delivery: {announcements.handled}"
    assert await announcements.follow_up_held("held"), "the announcement's table holds no pass"
    assert maintenance_metrics.by("maintenance.arrivals.settled", "lance.maintenance.outcome") == {"held": 1}
    assert announcements.lane_calls() == {
        f"$JS.API.CONSUMER.MSG.NEXT.{ARRIVALS_STREAM}.{ARRIVALS_CONSUMER}",
        f"$JS.ACK.{ARRIVALS_STREAM}.{ARRIVALS_CONSUMER}.>",
    }


@pytest.mark.asyncio
async def test_an_announcement_that_is_no_envelope_is_ended_at_once(announcements: _Announcements, maintenance_metrics: Measured) -> None:
    await announcements.deliver(b"no envelope")

    assert await announcements.settled_after(1, 30), f"the announcement that is no envelope was delivered again: {announcements.handled}"
    assert maintenance_metrics.by("maintenance.arrivals.settled", "lance.maintenance.outcome") == {"unreadable": 1}


@pytest.mark.asyncio
async def test_an_announcement_whose_row_the_database_never_answers_comes_back_after_its_retry_delay_and_is_ended_on_its_last(
    announcements: _Announcements, maintenance_metrics: Measured
) -> None:
    announcements.claim("locked", readable=False)

    await announcements.deliver(_write_announcement("s3://b/locked"))

    assert await announcements.settled_after(_MAX_DELIVER, 60), f"the announcement the database answered on no delivery was not ended: {announcements.handled}"
    assert 5 <= announcements.waits()[0] < 10, f"the refused announcement came back after {announcements.waits()} s, not after its retry delay"
    assert not await announcements.follow_up_held("locked"), "an announcement that was ended held its table's pass"
    assert maintenance_metrics.by("maintenance.arrivals.settled", "lance.maintenance.outcome") == {"retried": 1, "ended": 1}


@pytest.mark.asyncio
async def test_a_replica_whose_commit_lane_is_on_holds_the_pass_an_announced_write_asks_for(
    fleet: _Fleet, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `arrival_enabled` set, a replica started as the service starts it schedules a pass for a table that the catalog
    announced a write to."""
    monkeypatch.setattr(tasks, "run_task", _runs_nothing)
    plain, pod = _replica_settings(tmp_path, monkeypatch, fleet.bus)
    settings = (plain.model_copy(update={"arrival_enabled": True}), pod)
    table = "5d0a6c0e-7c1b-4e0a-9f4e-3b1f6f0c2a55"
    location = {"name": "s3://b/announced", "uri": "s3://b/announced"}
    output = with_dataset_uuids(
        {"name": "db$t", "namespace": "rask", "facets": {"dataSource": location}}, DatasetUuids(table_uuid=table), producer="https://example.test/catalog"
    )
    event = {"eventType": "COMPLETE", "run": {"runId": "r-1", "facets": {LANCE_FACET: {"operation": "append"}}}, "outputs": [output]}
    body = json.dumps({"specversion": "1.0", "id": "announced-to-a-replica", "source": "rask/lane", "type": "rask.test.lane.v1", "data": event}).encode()
    reader = await fleet.rig()
    catalog = await fleet.client(_CATALOG, answer_within=10.0)
    held_at = Task(kind="table", uuid=table).follow_up_subject("schedule")

    async def held() -> bool:
        return _held_at(await reader.request(f"$JS.API.STREAM.MSG.GET.{SCHEDULES_STREAM}", {"last_by_subj": held_at})) is not None

    async with AsyncExitStack() as stack:
        await _start_replica(stack, settings, fleet.bus)
        await catalog.publish("lineage.events.v1", body, timeout=10)
        passed = await _until(held, 30)

    assert passed, "a replica whose commit lane is on held no pass for the write the catalog announced"


# --- a task whose run fails -------------------------------------------------------------------------------------------


class _Panic(BaseException):
    """Stands in for `pyo3_runtime.PanicException`, which is a `BaseException` and so passes an `except Exception`."""


def _ends_its_process(event: str, **extra: object) -> NoReturn:
    raise AssertionError(f"the worker ended its process: {event} {extra}")


async def _failing_worker(fleet: _Fleet, failure: type[BaseException], runs: list[float]) -> TaskQueue:
    """Start a worker whose every run raises `failure` and adds its time to `runs`, and return its queue."""
    queue = await fleet.lane()
    loop = asyncio.get_running_loop()

    async def fails(task: Task) -> None:
        runs.append(loop.time())
        raise failure(f"the pass of {task.uuid} failed")

    replica = Worker(
        queue,
        run=fails,
        ready=lambda: True,
        heartbeat_seconds=_HEARTBEAT,
        ack_wait_seconds=_ACK_WAIT,
        max_deliver=_MAX_DELIVER,
        max_pass_seconds=600,
        retry_ended_seconds=3600,
        end=_ends_its_process,
    )
    running = asyncio.create_task(replica.run_tasks())
    fleet.on_stop.append(running)
    return queue


_FAILURES = [pytest.param(RuntimeError, id="an-error"), pytest.param(_Panic, id="a-native-panic")]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", _FAILURES)
async def test_a_task_whose_run_fails_comes_back_after_its_retry_delay(fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, failure: type[BaseException]) -> None:
    # The real delay is random. 12 s is long enough to tell from a delivery that only waited out the ack wait.
    monkeypatch.setattr(worker_queue, "redelivery_delay", lambda _delivered: 12.0)
    runs: list[float] = []
    queue = await _failing_worker(fleet, failure, runs)

    assert await queue.enqueue(_task("failing")) is True

    assert await _until(lambda: len(runs) == 2, 30), f"the failed task was not delivered again: {len(runs)} runs"
    assert 11.0 <= runs[1] - runs[0] < 17.0, f"the failed task came back after {runs[1] - runs[0]:.1f} s, not after its retry delay"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", _FAILURES)
async def test_a_task_whose_run_fails_on_its_last_delivery_is_ended_with_its_failure_logged(
    fleet: _Fleet, maintenance_metrics: Measured, failure: type[BaseException], caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker itself keeps running, also after a panic in a native library."""
    caplog.set_level(logging.ERROR, logger=worker_queue.__name__)
    monkeypatch.setattr(worker_queue, "redelivery_delay", lambda _delivered: 1.0)
    runs: list[float] = []
    queue = await _failing_worker(fleet, failure, runs)

    assert await queue.enqueue(_task("failing")) is True

    async def ended() -> bool:
        return len(runs) == _MAX_DELIVER and not await queue.held("task", "table")

    assert await _until(ended, 30), f"the failing task was not ended on its last delivery: {len(runs)} runs"
    counted = {name: maintenance_metrics.by(f"maintenance.tasks.{name}", "lance.maintenance.kind") for name in ("retried", "redelivered", "ended", "completed")}
    assert counted == {"retried": {"table": _MAX_DELIVER - 1}, "redelivered": {"table": _MAX_DELIVER - 1}, "ended": {"table": 1}, "completed": {}}
    ended_by = [record.exc_info[0] for record in caplog.records if record.message == "maintenance_task_ended" and record.exc_info]
    assert ended_by == [failure], f"the ended task's failure was not logged with its traceback: {ended_by}"


@pytest.mark.asyncio
async def test_an_ended_tasks_next_try_is_held_a_recheck_out(fleet: _Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_queue, "redelivery_delay", lambda _delivered: 1.0)
    runs: list[float] = []
    queue = await _failing_worker(fleet, RuntimeError, runs)
    reader = await fleet.rig()
    failing = _task("failing")
    assert await queue.enqueue(failing) is True

    async def ended() -> bool:
        return len(runs) == _MAX_DELIVER and not await queue.held("task", "table")

    assert await _until(ended, 30), f"the failing task was not ended on its last delivery: {len(runs)} runs"
    ended_at = datetime.now(UTC)

    async def next_try() -> datetime | None:
        return _held_at(await reader.request(f"$JS.API.STREAM.MSG.GET.{SCHEDULES_STREAM}", {"last_by_subj": failing.subject("schedule")}))

    assert await _until(lambda: _is_held(next_try), 10), "the ended task's next try was never held"
    held_at = await next_try()
    assert held_at is not None and abs((held_at - ended_at).total_seconds() - 3600) < 10, f"the ended task's next try is held for {held_at}, not a recheck out"


@pytest.mark.asyncio
async def test_a_message_on_the_queue_that_is_no_task_is_ended_without_running(fleet: _Fleet, maintenance_metrics: Measured) -> None:
    runs: list[float] = []
    await _failing_worker(fleet, RuntimeError, runs)
    writer = await fleet.client(_WORKER, inbox=INBOX_PREFIX)

    await writer.nc.publish("maintenance.task.table.garbage", b"no task")
    await writer.settle()

    assert await _until(lambda: maintenance_metrics.by("maintenance.tasks.ended", "lance.maintenance.kind") == {"unreadable": 1}, 30), (
        "the message that is no task was not ended"
    )
    assert runs == [], "a message that is no task was run"


# --- stopping ---------------------------------------------------------------------------------------------------------


def _counting_worker(queue: TaskQueue, name: str, max_deliver: int, ran: list[str]) -> Worker:
    async def run(_task: Task) -> None:
        ran.append(name)

    return Worker(
        queue,
        run=run,
        ready=lambda: True,
        heartbeat_seconds=_HEARTBEAT,
        ack_wait_seconds=_ACK_WAIT,
        max_deliver=max_deliver,
        max_pass_seconds=600,
        retry_ended_seconds=3600,
        end=_ends_its_process,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed", "taken_by"),
    [
        pytest.param(_MAX_DELIVER, "next", id="with-a-delivery-to-spare-it-goes-to-another-replica"),
        pytest.param(1, "stopping", id="on-its-last-delivery-it-is-handled-where-it-arrived"),
    ],
)
async def test_a_task_a_pull_answers_as_its_worker_stops(fleet: _Fleet, maintenance_metrics: Measured, allowed: int, taken_by: str) -> None:
    """A worker that is asked to stop can still be sent a task. It gives the task back for another replica to run. On the
    last delivery it must run the task itself, because a task given back then would stay on the queue for good.

    The task's wait is counted once either way, and a task given back counts as redelivered.
    """
    ran: list[str] = []
    pulls = await fleet.pulls()
    stopping = _counting_worker(await fleet.lane(), "stopping", allowed, ran)
    lane = await fleet.lane()
    first = asyncio.create_task(stopping.run_tasks())
    fleet.on_stop.append(first)
    # The worker's request for work stays open for up to five seconds, so the task put below answers it.
    await pulls.next_after(0, 15)
    stopping.stop()
    assert await lane.enqueue(_task("late")) is True
    await asyncio.wait_for(first, timeout=15)
    fleet.on_stop.append(asyncio.create_task(_counting_worker(lane, "next", _MAX_DELIVER, ran).run_tasks()))

    async def settled() -> bool:
        return bool(ran) and not await lane.held("task", "table")

    assert await _until(settled, 30), f"the task was never run and settled: ran by {ran}"
    assert ran == [taken_by]
    counted = {name: maintenance_metrics.by(f"maintenance.tasks.{name}", "lance.maintenance.kind") for name in ("wait", "redelivered", "retried")}
    assert counted == {"wait": {"table": 1}, "redelivered": {"table": 1} if taken_by == "next" else {}, "retried": {}}


@pytest.mark.asyncio
async def test_a_connection_whose_bus_is_gone_still_closes(fleet: _Fleet) -> None:
    link = await fleet.link()
    queue = await fleet.bus.queue(link.url)
    await fleet.links.pop().stop()

    closed: BaseException | None = None
    try:
        await asyncio.wait_for(queue.close(), timeout=30)
    except BaseException as exc:  # noqa: BLE001 — kept for the assertion below
        closed = exc

    assert closed is None, f"a connection whose bus is gone did not close: {closed!r}"


@pytest.mark.asyncio
async def test_an_idle_worker_stops_and_closes_its_connection_at_once(fleet: _Fleet) -> None:
    """Each loop must end its own subscription. Closing the connection waits up to 30 s for one that is still open, and
    every rollout would take that much longer."""
    rig = await fleet.rig()
    pulled: set[str] = set()

    async def seen(msg: Msg) -> None:
        pulled.add(msg.subject)

    await rig.nc.subscribe("$JS.API.CONSUMER.MSG.NEXT.>", cb=seen)
    await rig.settle()

    async def handled(_body: bytes) -> int:
        return 0

    queue = await fleet.bus.queue()
    idle = Worker(
        queue,
        run=_never_run,
        ready=lambda: True,
        heartbeat_seconds=_HEARTBEAT,
        ack_wait_seconds=_ACK_WAIT,
        max_deliver=_MAX_DELIVER,
        max_pass_seconds=600,
        retry_ended_seconds=3600,
        end=_ends_its_process,
        store_events=handled,
    )
    loops = [asyncio.create_task(loop()) for loop in (idle.run_tasks, idle.run_due, idle.run_store_events)]
    assert await _until(lambda: len(pulled) == len(loops), 15), f"not every loop pulled: {pulled}"

    began = asyncio.get_running_loop().time()
    await idle.drain(loops, 20)
    await queue.close()
    took = asyncio.get_running_loop().time() - began

    assert took < 10, f"an idle worker took {took:.1f} s to stop and close"


# --- what one claim keeps apart, and a claim that cannot be had -------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(Task(kind="audit"), Task(kind="scan"), id="the-audit-and-the-scan"),
        pytest.param(_task("shared"), _task("shared", kind="orphans"), id="a-tables-pass-and-its-orphan-check"),
    ],
)
@pytest.mark.asyncio
async def test_two_tasks_holding_one_claim_never_run_at_once(fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, first: Task, second: Task) -> None:
    """The audit and the scan each repair the lakehouse from their own report of what is wrong, and a table's orphan check
    reads files that the table's pass deletes. So of each pair one must wait, also on another replica."""
    # The real delay is random up to 15 s. With a short one the waiting task would use up its last delivery before the
    # first is released below.
    monkeypatch.setattr(worker_queue, "redelivery_delay", lambda _delivered: 15.0)
    lane = await fleet.lane()
    runs = _Runs()
    release = runs.held[_table_of(first)] = asyncio.Event()
    for name in ("first-replica", "second-replica"):
        await fleet.start(name, runs)
    assert await lane.enqueue(first) is True
    assert await lane.enqueue(second) is True
    assert await _until(lambda: len(runs.ran) >= 1, 15), f"neither task ran: {runs.ran}"

    # The other task must not run in this time, so there is no condition to poll for. The release has to come before its
    # second delivery, which is its last.
    await asyncio.sleep(3 * _ACK_WAIT)
    beside = list(runs.ran)
    release.set()

    assert len(beside) == 1, f"two tasks holding one claim ran at once: {beside}"
    assert await _until(lambda: len(runs.ran) == 2, 60), f"the other never ran once the first was done: {runs.ran}"


class _OutlastedAudit(BaseModel):
    """Whether an audit left the queue while a scan ran, and which passes had run by then."""

    left: bool
    ran: list[tuple[str, str]]


async def _an_audit_the_scan_outlasts(fleet: _Fleet) -> _OutlastedAudit:
    runs = _Runs()
    release = runs.held[""] = asyncio.Event()
    lane = await fleet.lane()
    reader = await fleet.rig()
    for name in ("scan-replica", "audit-replica"):
        await fleet.start(name, runs)
    assert await lane.enqueue(Task(kind="scan")) is True
    assert await _until(lambda: len(runs.ran) == 1, 15), f"the scan never ran: {runs.ran}"
    assert await lane.enqueue(Task(kind="audit")) is True

    async def the_audit_left_the_queue() -> bool:
        answer = await reader.request(f"$JS.API.STREAM.MSG.GET.{TASKS_STREAM}", {"last_by_subj": Task(kind="audit").subject("task")})
        return answer is not None and "error" in answer

    left = await _until(the_audit_left_the_queue, 120)
    # Read this before the scan may end, so that no later run counts.
    ran = list(runs.ran)
    release.set()
    return _OutlastedAudit(left=left, ran=ran)


@pytest.mark.asyncio
async def test_an_audit_the_scan_outlasts_leaves_the_queue_unrun_and_uncounted(fleet: _Fleet, maintenance_metrics: Measured) -> None:
    """An audit that finds the scan running on every delivery is dropped until its next scheduled time. Nothing failed, so
    the count of ended tasks, which raises an alert, must stay at zero."""
    audit = await _an_audit_the_scan_outlasts(fleet)

    ended = maintenance_metrics.by("maintenance.tasks.ended", "lance.maintenance.kind")
    # Only the count of runs is compared, because either replica may have taken the scan.
    assert (audit.left, len(audit.ran), ended) == (True, 1, {}), f"the audit stayed queued, ran beside the scan, or was counted: {audit}"


@pytest.mark.parametrize(
    ("act", "reason"),
    [
        pytest.param(_purge_the_claims, "maintenance_claim_lost", id="its-claim-gone"),
        pytest.param(_break_the_renewal, "maintenance_heartbeat_ended", id="its-heartbeat-ended-by-an-unexpected-error"),
    ],
)
@pytest.mark.asyncio
async def test_a_pass_whose_claim_is_gone_ends_its_replica(
    fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, act: Callable[[Client, pytest.MonkeyPatch], Awaitable[None]], reason: str
) -> None:
    """A pass renews its claim on the table with every heartbeat. When the claim is lost, or the heartbeat stops, another
    pass may start on the table, so the replica must end itself."""
    runs = _Runs()
    runs.held["claimed"] = asyncio.Event()
    lane = await fleet.lane()
    rig = await fleet.rig()
    replica = await fleet.start("claiming", runs)
    assert await lane.enqueue(_task("claimed")) is True
    assert await _until(lambda: runs.times("claimed") == 1, 15), f"the task never ran: {runs.ran}"

    await act(rig, monkeypatch)

    assert await _until(lambda: bool(replica.ended), 3 * _ACK_WAIT), "the replica ran on"
    assert replica.ended == [reason], f"the replica ended for another reason: {replica.ended}"


@pytest.mark.asyncio
async def test_a_worker_whose_claims_bucket_is_gone_ends_its_task_loop(fleet: _Fleet) -> None:
    """The bucket is deleted after the worker has opened it. The worker must stop at its first claim and not keep asking,
    because a claim can never succeed again and the worker would hold its task all that time."""
    runs = _Runs()
    lane = await fleet.lane()
    rig = await fleet.rig()
    queue = await fleet.lane()
    await queue.bind_claims()
    deleted = await rig.request(f"$JS.API.STREAM.DELETE.KV_{CLAIMS_BUCKET}")
    assert deleted is not None and deleted.get("success") is True, f"the claims bucket was not deleted: {deleted}"
    replica = _Replica(queue, "unclaiming", runs, ready=lambda: True, ended=[])
    fleet.replicas.append(replica)

    assert await lane.enqueue(_task("unclaimed")) is True

    assert await _until(lambda: replica.task_loop_failure() is not None, 3 * _ACK_WAIT), "the worker held on"
    assert (type(replica.task_loop_failure()), runs.times("unclaimed")) == (ClaimsBucketMissingError, 0), f"the worker held on: {replica.task_loop_failure()!r}"


@pytest.mark.asyncio
async def test_a_task_whose_claim_the_bus_does_not_answer_is_held_until_it_is_and_then_runs(fleet: _Fleet) -> None:
    """A claim lost on the network does not tell whether another pass has the table. The worker must keep the task and ask
    again, without using up one of the task's deliveries."""
    runs = _Runs()
    lane = await fleet.lane()
    rig = await fleet.rig()
    link = await fleet.link()
    link.drop(f"$KV.{CLAIMS_BUCKET}.>")
    replica = await fleet.start("waiting", runs, url=link.url)
    assert await lane.enqueue(_task("unclaimed")) is True
    # The task must not run in this time, so there is no condition to poll for. It is long enough for the worker to ask
    # more than once.
    await asyncio.sleep(_ACK_WAIT)
    ran_unclaimed = list(runs.ran)

    link.flow()

    ran = await _until(lambda: runs.times("unclaimed") == 1, 30)
    consumer = await rig.request(f"$JS.API.CONSUMER.INFO.{TASKS_STREAM}.{TASK_CONSUMER}") or {}
    assert ran_unclaimed == [], f"the task ran with no claim on its table: {ran_unclaimed}"
    assert ran and replica.ended == [], f"the task did not run once its claim was answered: {runs.ran} {replica.ended}"
    assert consumer.get("num_redelivered") == 0, f"the unanswered claim spent {consumer.get('num_redelivered')} of the task's deliveries"


# --- bounds -----------------------------------------------------------------------------------------------------------


async def _a_task_run_past_twice_the_checks_bound(fleet: _Fleet, task: Task, *, ends: bool) -> list[str]:
    """Run `task` for over two seconds on a worker that allows an orphan check 1 s and any other task 600 s.

    Args:
        ends: Whether the worker is expected to end its process, which is then waited for.

    Returns:
        Why the worker ended its process, or an empty list when it did not.
    """
    runs = _Runs()
    ended: list[str] = []
    runs.held[_table_of(task)] = asyncio.Event()
    queue = await fleet.lane()
    lane = await fleet.lane()

    def ends_its_process(event: str, **extra: object) -> NoReturn:
        ended.append(f"{event} {extra.get('subject')}")
        for loop in fleet.on_stop:
            loop.cancel()
        raise _Ended(event)

    replica = Worker(
        queue,
        run=runs.of("bounded"),
        ready=lambda: True,
        heartbeat_seconds=_HEARTBEAT,
        ack_wait_seconds=_ACK_WAIT,
        max_deliver=_MAX_DELIVER,
        max_pass_seconds=600,
        max_seconds_by_kind={"orphans": 1},
        retry_ended_seconds=3600,
        end=ends_its_process,
    )
    fleet.on_stop.append(asyncio.create_task(replica.run_tasks()))
    assert await lane.enqueue(task) is True
    assert await _until(lambda: runs.times(_table_of(task)) == 1, 15), f"the task never ran: {runs.ran}"
    if ends:
        await _until(lambda: bool(ended), 15)
    else:
        # Nothing may happen in this time, which is past twice the limit of a check.
        await asyncio.sleep(4)
    return ended


@pytest.mark.asyncio
async def test_an_orphan_check_past_twice_its_own_bound_ends_its_replica(fleet: _Fleet) -> None:
    checking = _task("checking", kind="orphans")

    ended = await _a_task_run_past_twice_the_checks_bound(fleet, checking, ends=True)

    assert ended == [f"maintenance_task_hung {checking.subject('task')}"], f"the check ran past twice its bound and its replica lived on: {ended}"


@pytest.mark.asyncio
async def test_a_pass_as_long_as_that_is_within_the_pass_bound(fleet: _Fleet) -> None:
    ended = await _a_task_run_past_twice_the_checks_bound(fleet, _task("passing"), ends=False)

    assert ended == [], f"a pass within the pass bound ended its replica: {ended}"


# --- schedules --------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_tables_first_check_is_held_once_and_a_held_one_keeps_its_time(fleet: _Fleet) -> None:
    """Every pass of a table asks for the table's first orphan check. That must not move a check that is already scheduled,
    because checks have an interval of their own."""
    lane = await fleet.lane()
    rig = await fleet.rig()
    check = _task("first-check", kind="orphans")
    soon, later = datetime.now(UTC) + timedelta(hours=1), datetime.now(UTC) + timedelta(days=1)

    holds = [await lane.schedule_first(check, soon), await lane.schedule_first(check, later)]

    held = _held_at(await rig.request(f"$JS.API.STREAM.MSG.GET.{SCHEDULES_STREAM}", {"last_by_subj": check.subject("schedule")}))
    assert (holds, _uuid_of("first-check") in await lane.held("schedule", "orphans")) == ([True, False], True)
    assert held is not None and abs((held - soon).total_seconds()) < 1, f"the held check's time was replaced: {held}"


@pytest.mark.asyncio
async def test_a_fired_schedule_that_is_no_task_is_ended_and_not_delivered_again(fleet: _Fleet) -> None:
    """The worker moves what a schedule fires onto the queue. A message that holds no task can never be moved, and would
    come back for ever if it were given back, because this consumer has no limit on deliveries."""
    reader = await fleet.rig()
    await fleet.start("mover", _Runs())

    await reader.nc.publish("maintenance.due.table.garbage", b"no task")
    await reader.settle()

    async def the_schedules_hold_nothing() -> bool:
        state = (await reader.request(f"$JS.API.STREAM.INFO.{SCHEDULES_STREAM}") or {}).get("state", {})
        return state.get("messages") == 0 and state.get("last_seq", 0) >= 1

    assert await _until(the_schedules_hold_nothing, 20), "the fired schedule that is no task was still held, to be delivered again"


@pytest.mark.asyncio
async def test_a_fired_schedule_whose_move_the_bus_lost_is_moved_again(fleet: _Fleet) -> None:
    """When only the message that puts the task on the queue is lost, the schedule must be given back and the task run once
    later."""
    runs = _Runs()
    link = await fleet.link()
    lane = await fleet.lane()
    replica = await fleet.start("mover", runs, url=link.url)
    link.drop("maintenance.task.>")
    assert await lane.follow_up(_task("moved"), datetime.now(UTC) + timedelta(seconds=1)) is True
    # `-NAK` in the bus's log shows that the worker gave the schedule back.
    assert await _until(lambda: "-NAK" in fleet.bus.logged_since(), 30), "the mover never gave back the schedule whose move was lost"
    before = list(runs.ran)

    link.flow()

    assert before == [], f"a task ran though its move's publish was lost: {before}"
    assert await _until(lambda: runs.times("moved") == 1, 45), f"the move was never made again once publishes flowed: {runs.ran}"
    assert replica.ended == [], f"the mover ended where a worker ends its process: {replica.ended}"


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [pytest.param(False, id="queued-directly"), pytest.param(True, id="held-as-a-follow-up")])
async def test_a_tasks_run_is_a_span_of_its_own_linked_to_the_trace_that_queued_it(fleet: _Fleet, monkeypatch: pytest.MonkeyPatch, held: bool) -> None:
    """The link must survive a schedule too, where the worker moves the task onto the queue. The queuing span may not be
    the parent: each pass schedules the table's next one, so all passes of a table would end up in one trace."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(worker_queue, "tracer", provider.get_tracer(worker_queue.__name__), raising=False)
    runs = _Runs()
    lane = await fleet.lane()
    await fleet.start("runner", runs)
    with provider.get_tracer("a-caller").start_as_current_span("queues-a-task") as caller:
        queued_under = caller.get_span_context()
        if held:
            assert await lane.follow_up(_task("traced"), datetime.now(UTC) + timedelta(seconds=1)) is True
        else:
            assert await lane.enqueue(_task("traced")) is True

    assert await _until(lambda: runs.times("traced") == 1 and len(_task_spans(exporter)) == 1, 45), (
        f"the task did not run under a span: ran {runs.ran}, spans {[span.name for span in exporter.get_finished_spans()]}"
    )
    (span,) = _task_spans(exporter)
    assert (span.kind, span.parent, [link.context.span_id for link in span.links], span.context.trace_id == queued_under.trace_id) == (
        SpanKind.CONSUMER,
        None,
        [queued_under.span_id],
        False,
    )


_TASK_SPAN = "process maintenance.task.table"


def _task_spans(exporter: InMemorySpanExporter) -> list[ReadableSpan]:
    return [span for span in exporter.get_finished_spans() if span.name == _TASK_SPAN]


@pytest.mark.asyncio
async def test_a_fired_schedule_the_queue_refuses_is_counted_and_given_back(
    fleet: _Fleet, maintenance_metrics: Measured, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream of the queue is missing when a schedule fires. The refusal must be counted, and the task queued once the
    stream is there again."""
    # The real delay is random. A very short one would have the schedule refused twice before the test reads the count.
    monkeypatch.setattr(worker_queue, "redelivery_delay", lambda _delivered: 5.0)
    rig = await fleet.rig()
    dropped = await rig.request(f"$JS.API.STREAM.DELETE.{TASKS_STREAM}")
    assert dropped is not None and dropped.get("success") is True, f"the task stream was not removed: {dropped}"
    queue = await fleet.lane()
    mover = Worker(
        queue,
        run=_never_run,
        ready=lambda: True,
        heartbeat_seconds=_HEARTBEAT,
        ack_wait_seconds=_ACK_WAIT,
        max_deliver=_MAX_DELIVER,
        max_pass_seconds=600,
        retry_ended_seconds=3600,
    )
    fleet.on_stop.append(asyncio.create_task(mover.run_due()))
    await queue.schedule_at(_task("refused"), datetime.now(UTC))
    refused = await _until(lambda: maintenance_metrics.of("maintenance.schedules.not_queued") == 1, 20)

    await asyncio.to_thread(fleet.bus.declare)

    async def queued() -> bool:
        return _uuid_of("refused") in await queue.held("task", "table")

    assert (refused, await _until(queued, 60)) == (True, True), "the refused schedule was not counted, or not moved once the queue took it again"


# --- the sampler and the task timings ---------------------------------------------------------------------------------

#: Seconds that the sampled messages have waited, at the least, when their age is read.
_AGED = 5.0


class _Backlog:
    """One running task, one task waiting behind it and, if asked for, a store event delivered twice and not acknowledged."""

    def __init__(self, fleet: _Fleet) -> None:
        self.fleet = fleet
        self.runs = _Runs()
        self.release = self.runs.held["running"] = asyncio.Event()
        self.runs.held["waiting"] = asyncio.Event()
        self.clock = asyncio.get_running_loop().time
        self.queued_at = self.started_at = self.published_at = 0.0

    async def build(self, *, with_a_store_event: bool) -> TaskQueue:
        lane = await self.fleet.lane()
        await self.fleet.start("running", self.runs)
        self.queued_at = self.clock()
        assert await lane.enqueue(_task("running")) is True
        assert await _until(lambda: self.runs.times("running") == 1, 15), f"the first task never ran: {self.runs.ran}"
        self.started_at = self.clock()
        assert await lane.enqueue(_task("waiting")) is True
        self.published_at = self.clock()
        if with_a_store_event:
            rig = await self.fleet.rig()
            store = await self.fleet.client(_STORE)
            await store.publish("store.events", _write_event("t/data/a.lance"), timeout=10)
            events = await rig.js.pull_subscribe_bind(durable="maintenance-store-events", stream=STORE_EVENTS_STREAM)
            await (await events.fetch(1, timeout=5))[0].nak()
            await events.fetch(1, timeout=5)
            # The messages must be older than the 1.5 s tolerance of the test, or an age wrongly read as 0 would pass.
            await asyncio.sleep(_AGED - (self.clock() - self.published_at))
        return lane


@pytest.mark.asyncio
async def test_the_sampler_reads_each_streams_depth_and_age_and_each_durables_backlog_as_the_bus_holds_them(
    fleet: _Fleet, maintenance_metrics: Measured
) -> None:
    """One task runs, one waits, and a store event was delivered twice and not acknowledged. The gauges must show exactly
    that, read with the rights that the chart gives a worker."""
    backlog = _Backlog(fleet)
    lane = await backlog.build(with_a_store_event=True)

    unread = await sample_queue(lane, (*SAMPLED_CONSUMERS, ARRIVALS_SAMPLED))

    sampled_at = backlog.clock()
    oldest = maintenance_metrics.by("maintenance.queue.oldest", "lance.maintenance.stream")
    assert unread == 0
    assert maintenance_metrics.by("maintenance.queue.messages", "lance.maintenance.stream") == {TASKS_STREAM: 2, SCHEDULES_STREAM: 0, STORE_EVENTS_STREAM: 1}
    assert set(oldest) == {TASKS_STREAM, STORE_EVENTS_STREAM}
    assert abs(oldest[TASKS_STREAM] - (sampled_at - backlog.queued_at)) < 1.5, f"the oldest task's age read {oldest[TASKS_STREAM]:.1f} s"
    assert abs(oldest[STORE_EVENTS_STREAM] - (sampled_at - backlog.published_at)) < 1.5, f"the oldest event's age read {oldest[STORE_EVENTS_STREAM]:.1f} s"
    assert {name: maintenance_metrics.by(f"maintenance.queue.{name}", "lance.maintenance.consumer") for name in ("waiting", "ack_pending", "redelivered")} == {
        "waiting": {"maintenance-worker": 1, "maintenance-due": 0, "maintenance-store-events": 0, ARRIVALS_CONSUMER: 0},
        "ack_pending": {"maintenance-worker": 1, "maintenance-due": 0, "maintenance-store-events": 1, ARRIVALS_CONSUMER: 0},
        "redelivered": {"maintenance-worker": 0, "maintenance-due": 0, "maintenance-store-events": 1, ARRIVALS_CONSUMER: 0},
    }


@pytest.mark.asyncio
async def test_a_stream_the_sampler_cannot_read_keeps_its_gauges_at_their_last_values(fleet: _Fleet, maintenance_metrics: Measured) -> None:
    """The gauges of a missing stream only stand still, so the failed reads are counted too. That count must exist at 0 from
    the first sample on."""
    backlog = _Backlog(fleet)
    lane = await backlog.build(with_a_store_event=True)
    assert await sample_queue(lane) == 0
    last = (
        maintenance_metrics.of("maintenance.queue.messages", **{"lance.maintenance.stream": STORE_EVENTS_STREAM}),
        maintenance_metrics.of("maintenance.queue.oldest", **{"lance.maintenance.stream": STORE_EVENTS_STREAM}),
        maintenance_metrics.of("maintenance.queue.ack_pending", **{"lance.maintenance.consumer": "maintenance-store-events"}),
    )
    rig = await fleet.rig()
    dropped = await rig.request(f"$JS.API.STREAM.DELETE.{STORE_EVENTS_STREAM}")
    assert dropped is not None and dropped.get("success") is True, f"the store events' stream was not removed: {dropped}"

    unread = await sample_queue(lane)

    kept = (
        maintenance_metrics.of("maintenance.queue.messages", **{"lance.maintenance.stream": STORE_EVENTS_STREAM}),
        maintenance_metrics.of("maintenance.queue.oldest", **{"lance.maintenance.stream": STORE_EVENTS_STREAM}),
        maintenance_metrics.of("maintenance.queue.ack_pending", **{"lance.maintenance.consumer": "maintenance-store-events"}),
    )
    assert (unread, kept) == (2, last)
    assert (
        maintenance_metrics.by("maintenance.queue.unsampled", "lance.maintenance.stream"),
        maintenance_metrics.by("maintenance.queue.unsampled", "lance.maintenance.consumer"),
    ) == (
        {TASKS_STREAM: 0, SCHEDULES_STREAM: 0, STORE_EVENTS_STREAM: 1},
        {"maintenance-worker": 0, "maintenance-due": 0, "maintenance-store-events": 1},
    )


@pytest.mark.asyncio
async def test_a_task_is_timed_from_its_claim_to_its_acknowledgement(fleet: _Fleet, maintenance_metrics: Measured) -> None:
    backlog = _Backlog(fleet)
    await backlog.build(with_a_store_event=False)
    released_at = backlog.clock()

    backlog.release.set()

    timed = await _until(lambda: maintenance_metrics.of("maintenance.tasks.duration", **{"lance.maintenance.kind": "table"}) == 1, 15)
    acked_by = backlog.clock()
    total = maintenance_metrics.total("maintenance.tasks.duration", **{"lance.maintenance.kind": "table"})
    assert timed and total is not None and released_at - backlog.started_at <= total <= acked_by - backlog.queued_at, f"the task ran {total} s by its count"


@pytest.mark.asyncio
async def test_a_tasks_wait_is_timed_from_its_queuing_to_its_first_delivery(fleet: _Fleet, maintenance_metrics: Measured) -> None:
    """The first task is delivered at once. The second waits from just before `published_at` until the first is released."""
    backlog = _Backlog(fleet)
    await backlog.build(with_a_store_event=False)
    released_at = backlog.clock()

    backlog.release.set()

    waited = await _until(lambda: maintenance_metrics.of("maintenance.tasks.wait", **{"lance.maintenance.kind": "table"}) == 2, 15)
    delivered_by = backlog.clock()
    waits = maintenance_metrics.total("maintenance.tasks.wait", **{"lance.maintenance.kind": "table"})
    assert waited and waits is not None and released_at - backlog.published_at <= waits <= delivered_by - backlog.queued_at, (
        f"the two tasks waited {waits} s by their count"
    )
