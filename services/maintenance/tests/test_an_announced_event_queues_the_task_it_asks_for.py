"""Maintenance listens to what the catalog announces and queues the task each event asks for.

A write asks for a pass over its table after a delay, so that one pass covers a burst of commits. The bus does not say who
wrote an event, so the location in it is trusted only when its signature verifies.
"""

import importlib.util
import json
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from lance_namespace import ServiceUnavailableError
from tests.dataset_uuid_stamp import with_dataset_uuids
from tests.postgres_server import PostgresDatabase
from tests.secret_store_double import SecretStoreDouble

from lakehouse.database import Database
from lakehouse.events.cloud_events import lineage_envelope
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed.secrets import SecretStore
from maintenance.core.config import MaintenanceSettings
from maintenance.services import arrival
from maintenance.services.arrival import Arrivals, LaneTask, lane_task
from maintenance.services.queue import QueueUnavailableError, TaskQueue
from maintenance.services.queue_wire import Task
from tests import seeding


URI = "s3://bucket/abc12345_db$t"
TABLE_UUID = "6f1c2c1e-5b8a-4f3e-9b1d-2a7c0e9d4b11"


def _event(operation: str, *, uri: str | None = URI, uuid: str | None = TABLE_UUID) -> dict[str, Any]:
    """A lineage event in the shape that `catalog.core.lineage_emit.build_write_event` gives it."""
    output: dict[str, Any] = {"name": "db$t", "namespace": "rask", "facets": {}}
    if uri is not None:
        output["facets"]["dataSource"] = {"name": uri, "uri": uri}
    if uuid is not None:
        output = with_dataset_uuids(output, DatasetUuids(table_uuid=uuid), producer="https://example.test/catalog")
    return {"eventType": "COMPLETE", "run": {"runId": "r-1", "facets": {"rask_lance": {"operation": operation}}}, "outputs": [output]}


def _body(event: dict[str, Any]) -> bytes:
    """The body of a delivery of `event`: its envelope on the lineage topic."""
    return json.dumps(lineage_envelope(event).as_wire()).encode()


class _RecordingQueue:
    """Records the tasks it is given, with `TaskQueue`'s signatures. `down` refuses each, as an unreachable bus does.

    Like the bus, it keeps the first follow-up of a task and answers that a later one was not held.
    """

    def __init__(self, *, down: bool = False) -> None:
        self.down = down
        self.queued: list[Task] = []
        self.followed: list[tuple[Task, datetime]] = []

    async def enqueue(self, task: Task) -> bool:
        if self.down:
            raise QueueUnavailableError("the bus did not take it")
        self.queued.append(task)
        return True

    async def follow_up(self, task: Task, at: datetime) -> bool:
        if self.down:
            raise QueueUnavailableError("the bus did not take it")
        held_already = any(held == task for held, _ in self.followed)
        self.followed.append((task, at))
        return not held_already


def _queue(recording: _RecordingQueue) -> TaskQueue:
    return cast(TaskQueue, recording)


def test_a_create_is_a_write_and_asks_for_its_tables_pass() -> None:
    assert lane_task(_event("create_table")) == LaneTask(kind="table", uuid=TABLE_UUID, location=URI)


@pytest.mark.parametrize("operation", ["declare_table", "deregister_table", "rename_table", "expire_versions"])
def test_an_event_that_moves_no_bytes_asks_for_nothing(operation: str) -> None:
    """`expire_versions` is maintenance's own run, so a task for it would have every pass queue the next one."""
    assert lane_task(_event(operation)) is None


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_event("insert", uri=None), id="a-write-naming-no-location"),
        pytest.param(_event("drop_table", uri=None, uuid=None), id="a-drop-naming-no-uuid"),
        pytest.param(_event("insert", uuid="6f1c2c1e.>"), id="a-write-naming-a-uuid-that-is-none"),
        pytest.param({**_event("insert"), "outputs": []}, id="no-output"),
        pytest.param({**_event("insert"), "run": {"runId": "r-1", "facets": {}}}, id="no-operation-facet"),
        pytest.param({"run": "not-a-dict", "outputs": [{"name": "t"}]}, id="malformed"),
        pytest.param("a CloudEvent's data that is not an object", id="data-that-is-not-an-object"),
    ],
)
def test_an_event_the_lane_cannot_act_on_is_acknowledged_untouched(event: object) -> None:
    """An error here would have the bus deliver the same bad event again and again."""
    assert lane_task(event) is None


@pytest.mark.asyncio
async def test_each_commit_holds_its_tables_pass_a_delay_out(maintenance_database: Database) -> None:
    """Two writes and a registration ask for one pass, which covers them all.

    A registration must wait too: an undrop announces its table before it clears the trash record.
    """
    queue = _RecordingQueue()
    settings = MaintenanceSettings.model_validate({"s3_bucket": "b"})
    arrivals = Arrivals(settings, _queue(queue), secrets=None, database=maintenance_database)
    delay = timedelta(seconds=settings.commit_pass_delay_seconds)
    before = datetime.now(UTC)

    answers = [await arrivals.hold_task(_body(_event(operation))) for operation in ("insert", "insert", "register_table")]

    after = datetime.now(UTC)
    assert (answers, queue.queued) == (["held", "covered", "covered"], [])
    assert [task for task, _ in queue.followed] == [Task(kind="table", uuid=TABLE_UUID, location=URI)] * 3
    assert all(before + delay <= at <= after + delay for _, at in queue.followed), "a pass was not held the commit delay"


@pytest.mark.asyncio
async def test_a_drop_queues_the_release_of_the_uuid_it_names(maintenance_database: Database) -> None:
    queue = _RecordingQueue()

    answer = await Arrivals(MaintenanceSettings.model_validate({"s3_bucket": "b"}), _queue(queue), secrets=None, database=maintenance_database).hold_task(
        _body(_event("drop_table", uri=None))
    )

    assert (answer, queue.queued) == ("held", [Task(kind="trash", uuid=TABLE_UUID)])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("uri", "answer", "passed"),
    [
        pytest.param(URI, "held", True, id="a-location-a-claim-holds"),
        pytest.param("s3://bucket/held-by-no-claim", "ignored", False, id="a-location-none-holds"),
    ],
)
async def test_a_write_naming_no_uuid_is_passed_as_its_locations_claim_names_it(
    tmp_path: Path, uri: str, answer: str, passed: bool, maintenance_database: Database, catalog_database: PostgresDatabase
) -> None:
    """A producer outside the catalog may leave the uuid out. The catalog's row for the location then names the table."""
    queue = _RecordingQueue()
    settings = MaintenanceSettings.model_validate({"s3_bucket": "b"}).model_copy(update={"control_root": str(tmp_path / "control")})
    claimed = str(uuid4())
    seeding.put_table(catalog_database.url, claimed, name="db$t", location=URI)

    answered = await Arrivals(settings, _queue(queue), secrets=None, database=maintenance_database).hold_task(_body(_event("insert", uri=uri, uuid=None)))

    expected = [Task(kind="table", uuid=claimed, location=URI)][: int(passed)]
    assert (answered, [task for task, _ in queue.followed]) == (answer, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "down", "raised", "match"),
    [
        pytest.param(_body(_event("insert")), True, QueueUnavailableError, "the bus did not take it", id="the-bus-did-not-take-it"),
        pytest.param(b'["no", "envelope"]', False, ValueError, "no event envelope", id="a-body-that-is-no-envelope"),
    ],
)
async def test_an_announcement_the_lane_cannot_settle_raises_what_the_worker_settles_it_by(
    body: bytes, down: bool, raised: type[Exception], match: str, maintenance_database: Database
) -> None:
    """The error's type tells the worker what to do: ask for the event again when the bus was away, or drop a body that no
    delivery can make readable."""
    queue = _RecordingQueue(down=down)

    with pytest.raises(raised, match=match):
        await Arrivals(MaintenanceSettings.model_validate({"s3_bucket": "b"}), _queue(queue), secrets=None, database=maintenance_database).hold_task(body)


@pytest.mark.asyncio
async def test_a_row_the_database_does_not_answer_for_is_a_failure_a_redelivery_can_fix(
    monkeypatch: pytest.MonkeyPatch, maintenance_database: Database
) -> None:
    """An outage of the catalog's database must have the event delivered again, and must not end the worker."""

    def unanswered(_database: object, _location: str) -> None:
        raise ServiceUnavailableError("the catalog's database did not answer")

    monkeypatch.setattr(arrival, "row_at", unanswered)
    arrivals = Arrivals(MaintenanceSettings.model_validate({"s3_bucket": "b"}), _queue(_RecordingQueue()), secrets=None, database=maintenance_database)

    with pytest.raises(ServiceUnavailableError, match="did not answer"):
        await arrivals.hold_task(_body(_event("insert", uuid=None)))


SIGNER = "service-catalog"
OUTSIDER = "service-outsider"
AUTHOR = "alice"
REFUSED = "maintenance.signature.refused"
WOULD_REFUSE = "maintenance.signature.would_refuse"

#: What the signature counters hold: metric name -> (door, reason) -> count.
type Counts = dict[str, dict[tuple[str, str], int]]

type Lane = Callable[[str], tuple[Arrivals, _RecordingQueue]]


@pytest.fixture
def signature_counts(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], Counts]]:
    """The two signature counters, read through an in-memory reader.

    `maintenance.core.metrics` makes its counters at import, so its code runs once more in a module of its own and only
    these two are swapped in. A reload would leave other modules holding the old objects.
    """
    from opentelemetry import metrics as otel_metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint

    from maintenance.core import metrics

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    spec = importlib.util.find_spec(metrics.__name__)
    assert spec is not None and spec.loader is not None, "the metrics module has no loader to run it again with"
    measured = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(otel_metrics, "get_meter", lambda name, *_args, **_kwargs: provider.get_meter(name))
        spec.loader.exec_module(measured)
    for counter in ("_signature_refused", "_signature_would_refuse"):
        monkeypatch.setattr(metrics, counter, getattr(measured, counter))

    def counts() -> Counts:
        found: Counts = {}
        data = reader.get_metrics_data()
        for resource in data.resource_metrics if data is not None else ():
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    if not metric.name.startswith("maintenance.signature."):
                        continue
                    # A counter only ever yields `NumberDataPoint`, the member of the reader's point union that has a value.
                    for point in cast(Sequence[NumberDataPoint], metric.data.data_points):
                        attributes = point.attributes or {}
                        found.setdefault(metric.name, {})[(str(attributes.get("lance.maintenance.door")), str(attributes.get("lance.maintenance.reason")))] = (
                            int(point.value)
                        )
        return found

    yield counts
    provider.shutdown()


@pytest.fixture
def commit_lane(
    monkeypatch: pytest.MonkeyPatch, signature_counts: Callable[[], Counts], secret_session: SecretStore, maintenance_database: Database
) -> Iterator[Lane]:
    """`commit_lane(mode)` answers the worker's handling of announced events and the queue it puts tasks on.

    It takes `signature_counts` so that the counters are swapped in before the handling is built.
    """
    from maintenance.core.config import get_settings

    queue = _RecordingQueue()

    def _lane(mode: str) -> tuple[Arrivals, _RecordingQueue]:
        for key, value in {
            "RASK_SIGNATURE_DOORS": mode,
            "RASK_EVENT_SIGNERS": json.dumps([SIGNER, "service-pipeline-a"]),
            "RASK_EVENT_DELEGATORS": json.dumps([SIGNER]),
        }.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return Arrivals(get_settings(), _queue(queue), secrets=secret_session, database=maintenance_database), queue

    yield _lane
    get_settings.cache_clear()


def _arrived_write() -> dict[str, Any]:
    """A catalog write, made for a person."""
    event = _event("insert")
    event["run"]["facets"]["rask_author"] = {"name": AUTHOR, "sub": AUTHOR}
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "signed_by", "tampered", "answer", "queued", "counted"),
    [
        pytest.param("enforce", None, False, "refused", [], [(REFUSED, "unsigned")], id="enforce-refuses-an-unsigned-write"),
        pytest.param("enforce", OUTSIDER, False, "refused", [], [(REFUSED, "signer")], id="enforce-refuses-a-signer-the-chart-does-not-list"),
        pytest.param("enforce", SIGNER, True, "refused", [], [(REFUSED, "signature")], id="enforce-refuses-a-location-changed-after-signing"),
        pytest.param("enforce", SIGNER, False, "held", [URI], [], id="enforce-queues-a-write-a-listed-delegator-signed"),
        pytest.param("observe", None, False, "held", [URI], [(WOULD_REFUSE, "unsigned")], id="observe-queues-an-unsigned-write-and-counts-it"),
    ],
)
async def test_a_task_is_queued_only_when_the_lane_admits_its_signature(
    *,
    commit_lane: Lane,
    signature_counts: Callable[[], Counts],
    event_signer: Any,
    secret_store: SecretStoreDouble,
    respx_allows_unused_routes: None,
    mode: str,
    signed_by: str | None,
    tampered: bool,
    answer: str,
    queued: list[str],
    counted: list[tuple[str, str]],
) -> None:
    """`observe` queues every event and counts what `enforce` would refuse. A refused event is not asked for again, since it
    would come back with the same signature."""
    delegator = event_signer(SIGNER)
    secret_store.hold(f"signing-public-{SIGNER}", {"keys": delegator.public})
    arrived = _arrived_write()
    if signed_by is not None:
        arrived = (delegator if signed_by == SIGNER else event_signer(signed_by)).sign(arrived, on_behalf_of=AUTHOR)
    if tampered:
        arrived["outputs"][0]["facets"]["dataSource"]["uri"] = "s3://another-tenant/abc12345_db$t"
    arrivals, queue = commit_lane(mode)

    answered = await arrivals.hold_task(_body(arrived))

    expected: Counts = {}
    for name, reason in counted:
        expected.setdefault(name, {})[("maintenance-arrival", reason)] = 1
    reached = [task.location for task, _ in queue.followed]
    assert (answered, reached, signature_counts()) == (answer, queued, expected)


@pytest.mark.asyncio
async def test_a_lane_that_cannot_read_the_signers_keys_asks_for_the_event_again(
    *, commit_lane: Lane, event_signer: Any, secret_store: SecretStoreDouble
) -> None:
    """The secret store that holds the keys is away, so the event can be neither trusted nor refused yet."""
    delegator = event_signer(SIGNER)
    keys = secret_store.hold(f"signing-public-{SIGNER}", httpx.Response(503))
    arrivals, queue = commit_lane("enforce")

    with pytest.raises(ConnectionError, match="could not be read"):
        await arrivals.hold_task(_body(delegator.sign(_arrived_write(), on_behalf_of=AUTHOR)))

    assert (queue.followed, keys.called) == ([], True)
