"""Writes of a warehouse or a project that race each other are decided by the catalog's database, however they
interleave (ADR 0230 §1, §6, §10).

A warehouse's id and the bucket it claims are unique columns of its row, so the database picks the winner of two creates
naming either: the second's insert waits on the first's row and meets it once it commits. A bucket backs one warehouse
(R14): two warehouses on one bucket would let a project policy set through the second govern, and reclaim the history
of, the first's tables. An id belongs to its project: another project's create under it would make that project's
admins owners of the warehouse and every table beneath it. Either rival is refused and leaves nothing behind: no row, no
tuple, and no row in the bucket's catalog. Two creates of one warehouse, its id, project and bucket, are one warehouse:
only the create holding its row touches the store, the other is told to retry, and sent again it converges onto the
warehouse the first made.

A warehouse names its project by a foreign key, and its create holds the project's row until it commits, while a
project's delete marks that row before it reads the warehouses naming it: whichever reaches the row first decides, so
no warehouse is left standing in a project its delete removed.

A warehouse's delete marks the row it read before its first destructive step, and ends its grants and that row in one
transaction holding it, only while the row is still marked. A create of the warehouse meanwhile is refused until the
delete has ended it, so no purge empties the bucket of a warehouse brought back while it ran; and a delete is refused
while a create holds the row, so no create marks a bucket a purge freed for another project. A delete runs alone: its
mark names its attempt, a second delete meanwhile is told to retry, and one that finds the attempt past its lease (its
request died) takes it over; the attempt taken over is told to retry before its next step, so it changes nothing of a
warehouse made again since.

A grant on a project or a warehouse holds the object's row while it writes the tuple, so a delete's mark waits for a
grant already writing, and then revokes that tuple with the rest: no grant outlives the object it names.

A delete's mark is its compare: it lands only on the row the delete read and judged, unchanged in its protection and in
git's declaration of it, so a delete of a project or warehouse protected or declared in git after its checks changes
nothing and is told to retry. Once the mark has landed, no door's change and no tick's adoption lands on the row, so
no warehouse or project is left marked under git's declaration, where neither its delete's re-issue nor a tick could
finish it.

A create of a project that stands holds the project's row while it writes the admin's grant, so a delete of the project
starting meanwhile waits for it and then takes that grant with the rest: none is left on a project no row holds.

A create that fails takes back the grants it wrote while it still holds the new id, so a second create of that id,
waiting on the first's row, keeps the grants it writes once the first has gone: a failed create takes back no other
create's grants.

Each race is staged on the database, never with sleeps: the test holds a lock on its own connection, sends both requests
on a pool of two, waits until the server shows the catalog's sessions waiting on that lock, and then lets them go.
"""

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from types import ModuleType
from typing import Any, Final, LiteralString

import boto3
import botocore.exceptions
import httpx2
import psycopg
import pyarrow as pa
import pytest
from lance_namespace import ListNamespacesRequest, ServiceUnavailableError
from moto.core.models import DEFAULT_ACCOUNT_ID
from moto.s3.models import s3_backends
from pydantic import BaseModel, ConfigDict, Field, SkipValidation

from catalog.api import owed_steps
from catalog.api.authz import hierarchy, object_grants, objects, warehouse_grants
from catalog.api.ticks import Tick
from catalog.api.v1.endpoints import projects as project_doors
from catalog.api.v1.endpoints import warehouses as warehouse_doors
from catalog.core.config import get_settings
from catalog.core.namespace import NamespaceConnections
from catalog.services import request_lease, roles, warehouses
from catalog.services.request_lease import LEASE
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import Database
from lakehouse.governed import fga_writes
from lakehouse.records.warehouse_records import WarehouseRecord
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions
from tests import seeding, served_warehouses
from tests.app_state import app_of
from tests.catalog_sessions import end_open_transactions, until_waiting_on_a_lock
from tests.governed_catalog import GovernedCatalog
from tests.postgres_server import PostgresDatabase


#: The estate's admin, who makes both projects and so administers both.
ROOT = "root"


@pytest.fixture
def two_connections(catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch) -> PostgresDatabase:
    """The catalog's pool at two connections, for two requests held at once."""
    monkeypatch.setenv("RASK_DATABASE_POOL_SIZE", "2")
    return catalog_database


@pytest.fixture
def estate(two_connections: PostgresDatabase, governed_catalog: GovernedCatalog) -> GovernedCatalog:
    """The catalog with ``root`` its estate admin, as the catalog's declaration grants it, and the projects ``acme`` and
    ``mallory`` made through their door."""
    del two_connections
    governed_catalog.store.write((governed_catalog.person(ROOT), "admin", "estate:rask"))
    for project in ("acme", "mallory"):
        made = governed_catalog.client.post("/management/v1/projects", json={"id": project}, headers=governed_catalog.bearer(ROOT))
        assert made.status_code == 200, made.text
    return governed_catalog


def _at_once(estate: GovernedCatalog, database: PostgresDatabase, bodies: list[dict[str, Any]]) -> list[httpx2.Response]:
    """Each of ``bodies`` sent to the create door at once, held on the warehouses table until both wait on it, or one has
    answered without reaching it, which the caller's assertion on the answers then reports."""
    with psycopg.connect(database.url) as holder, ThreadPoolExecutor(max_workers=2) as pool:
        # Held on a connection of the test's own, so both creates reach the table and wait on it together.
        holder.execute("LOCK TABLE rask.warehouses IN SHARE MODE")
        started = threading.Barrier(2)

        def create(body: dict[str, Any]) -> httpx2.Response:
            started.wait()
            return estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT))

        answers = [pool.submit(create, body) for body in bodies]
        until_waiting_on_a_lock(database, 2, unless=lambda: any(answer.done() for answer in answers))
        holder.commit()
        return [answer.result(timeout=60) for answer in answers]


def _written_by_the_loser(tuples: set[tuple[str, str, str]], *, lost: dict[str, Any], won: dict[str, Any]) -> set[tuple[str, str, str]]:
    """The tuples only the loser of two creates could have written: every one on its own warehouse where it named an id
    of its own, and its project's edge onto the winner's warehouse where it named the winner's id."""
    if lost["id"] != won["id"]:
        return {held for held in tuples if held[2] == f"warehouse:{lost['id']}"}
    return {held for held in tuples if held == (f"project:{lost['project']}", "project", f"warehouse:{won['id']}")}


@pytest.mark.parametrize(
    ("rival_id", "rival_project", "same_bucket"),
    [
        pytest.param("rival-wh", "mallory", True, id="another-projects-warehouse-on-the-bucket"),
        pytest.param("rival-wh", "acme", True, id="a-second-warehouse-of-the-project-on-the-bucket"),
        pytest.param("acme-wh", "mallory", False, id="another-projects-warehouse-under-the-id"),
    ],
)
def test_of_two_creates_one_is_refused_and_leaves_nothing(
    estate: GovernedCatalog, two_connections: PostgresDatabase, rival_id: str, rival_project: str, same_bucket: bool
) -> None:
    bucket = f"lake-{token_hex(4)}"
    bodies = [
        {"id": "acme-wh", "project": "acme", "bucket": bucket},
        {"id": rival_id, "project": rival_project, "bucket": bucket if same_bucket else f"other-{token_hex(4)}"},
    ]

    answered = _at_once(estate, two_connections, bodies)

    assert sorted(answer.status_code for answer in answered) == [200, 409], [answer.text for answer in answered]
    won, lost = (bodies[0], bodies[1]) if answered[0].status_code == 200 else (bodies[1], bodies[0])
    refused = answered[1] if answered[0].status_code == 200 else answered[0]
    held = seeding.read_warehouse(two_connections.url, won["id"])
    assert held is not None
    lost_row = seeding.read_warehouse(two_connections.url, lost["id"]) if lost["id"] != won["id"] else None
    left = (
        refused.json()["code"],
        (held.project, held.bucket),
        lost_row,
        _written_by_the_loser(estate.store.tuples(), lost=lost, won=won),
        served_warehouses.catalog_of(get_settings(), held).list_namespaces(ListNamespacesRequest(id=[])).namespaces,
    )
    assert left == (2, (won["project"], won["bucket"]), None, set(), [won["id"]]), refused.text


@pytest.mark.parametrize(
    ("first", "answers", "holds", "stands"),
    [
        pytest.param("create", {"create": (200, None), "delete": (409, 3)}, ["acme-wh"], (True, True), id="the-create-first"),
        pytest.param("delete", {"delete": (200, None), "create": (404, 1)}, None, (False, False), id="the-delete-first"),
    ],
)
def test_a_project_delete_racing_a_warehouse_create_leaves_no_warehouse_without_its_project(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    first: str,
    answers: dict[str, tuple[int, int | None]],
    holds: list[str] | None,
    stands: tuple[bool, bool],
) -> None:
    """The request that reaches the project's row first lands and the other is refused: a create first, and the delete is
    refused naming the warehouse it now holds; a delete first, and the create is refused, its project gone."""
    bucket = f"lake-{token_hex(4)}"
    sends: dict[str, Callable[[], httpx2.Response]] = {
        "create": lambda: estate.client.post(
            "/management/v1/warehouses", json={"id": "acme-wh", "project": "acme", "bucket": bucket}, headers=estate.bearer(ROOT)
        ),
        "delete": lambda: estate.client.delete("/management/v1/projects/acme", headers=estate.bearer(ROOT)),
    }
    second = "delete" if first == "create" else "create"
    with psycopg.connect(two_connections.url) as holder, ThreadPoolExecutor(max_workers=2) as pool:
        # Held on the project's row, so the request sent first queues on it first and is let go first.
        holder.execute("SELECT 1 FROM rask.projects WHERE id = 'acme' FOR UPDATE")
        sent = {first: pool.submit(sends[first])}
        until_waiting_on_a_lock(two_connections, 1)
        sent[second] = pool.submit(sends[second])
        until_waiting_on_a_lock(two_connections, 2)
        holder.commit()
        answered = {name: answer.result(timeout=60) for name, answer in sent.items()}

    codes = {name: (answer.status_code, answer.json().get("code")) for name, answer in answered.items()}
    project, warehouse = seeding.read_project(two_connections.url, "acme"), seeding.read_warehouse(two_connections.url, "acme-wh")
    # What stands afterwards: the project, its delete not started, and the warehouse in it.
    left = (project is not None and project.deleting_by is None, warehouse is not None and warehouse.project == "acme")
    assert (codes, answered["delete"].json().get("holds"), left) == (answers, holds, stands), {name: answer.text for name, answer in answered.items()}


def _store(moto_url: str) -> Any:  # noqa: ANN401 — boto3's client is typed by stubs this suite does not install
    return boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")


def _warehouse_stands(url: str, moto_url: str) -> object:
    """Whether the warehouse stands, and what its bucket's catalog still holds, read off the store itself: a catalog the
    catalog serves keeps what it read, so a purge's deletes show only in the bucket."""
    row = seeding.read_warehouse(url, "acme-wh")
    if row is None:
        return "no warehouse"
    listed = _store(moto_url).list_objects_v2(Bucket=row.bucket).get("Contents", [])
    return (row.deleted_at is None, sorted({item["Key"].split("/")[1] for item in listed if item["Key"].startswith("__manifest/")}))


def _project_stands(url: str, _moto_url: str) -> object:
    row = seeding.read_project(url, "acme")
    return row is not None and row.deleting_by is None


class _Taken(BaseModel):
    """A delete taken over past its lease: how the object is made, where its first delete waits, and what stands."""

    # `arbitrary_types_allowed` for `age_its_attempt`: pydantic has no schema for `LiteralString`, which psycopg's
    # `execute` asks of a statement.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    create: tuple[str, dict[str, str]]
    door: str
    #: The first delete's parameters: a warehouse's purges, so a step it took after its takeover would empty the bucket.
    params: dict[str, str]
    #: The statement that ages the first delete's attempt past the lease.
    age_its_attempt: SkipValidation[LiteralString]
    obj: str
    #: Where the first delete waits, past its mark: installed with what it waits in, which waits only the first time.
    hold: Callable[[pytest.MonkeyPatch, Callable[[], None]], None]
    #: What stands afterwards, read from the catalog's database and the store.
    stands: Callable[[str, str], object]
    standing: object


#: A key that sorts before every key a warehouse's bucket holds, so a purge one object at a time deletes it first.
_FIRST_TO_GO = "0-first-to-go"

#: Ages a warehouse's delete attempt past the lease, as a request taken for dead leaves it.
_AGE_THE_WAREHOUSES_ATTEMPT: Final = "UPDATE rask.warehouses SET deleting_since = deleting_since - interval '1 hour' WHERE id = 'acme-wh'"


class _Gate(BaseModel):
    """Where a request waits, the first time it gets there, until the test releases it."""

    # `arbitrary_types_allowed` for the events and the lock: no pydantic types.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    reached: SkipValidation[threading.Event] = Field(default_factory=threading.Event)
    release: SkipValidation[threading.Event] = Field(default_factory=threading.Event)
    taken: SkipValidation[threading.Lock] = Field(default_factory=threading.Lock)

    def wait_once(self) -> None:
        if self.taken.acquire(blocking=False):
            self.reached.set()
            self.release.wait(30)


def _held_at(module: ModuleType, name: str) -> Callable[[pytest.MonkeyPatch, Callable[[], None]], None]:
    """Hold the first delete at the step the delete calls ``module``'s ``name`` for, before the step runs."""

    def install(monkeypatch: pytest.MonkeyPatch, wait: Callable[[], None]) -> None:
        step = getattr(module, name)

        async def held(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the step's own arguments and answer
            await asyncio.to_thread(wait)
            return await step(*args, **kwargs)

        monkeypatch.setattr(module, name, held)

    return install


def _held_between_purge_batches(monkeypatch: pytest.MonkeyPatch, wait: Callable[[], None]) -> None:
    """Hold the first delete inside its purge, one object at a time, after the first object went and before the rest."""
    monkeypatch.setattr(stored_objects, "DELETE_BATCH", 1)
    delete = stored_objects.delete_objects

    def deleted_then_held(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the delete's own arguments
        delete(*args, **kwargs)
        wait()

    monkeypatch.setattr(stored_objects, "delete_objects", deleted_then_held)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _Taken(
                create=("/management/v1/warehouses", {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}),
                door="/management/v1/warehouses/acme-wh",
                params={"purge_bucket": "true"},
                age_its_attempt=_AGE_THE_WAREHOUSES_ATTEMPT,
                obj="warehouse:acme-wh",
                hold=_held_between_purge_batches,
                stands=_warehouse_stands,
                standing=(True, ["_transactions", "_versions", "data"]),
            ),
            id="a-warehouse",
        ),
        pytest.param(
            _Taken(
                create=("/management/v1/projects", {"id": "acme"}),
                door="/management/v1/projects/acme",
                params={},
                age_its_attempt="UPDATE rask.projects SET deleting_since = deleting_since - interval '1 hour' WHERE id = 'acme'",
                obj="project:acme",
                hold=_held_at(roles, "list_roles"),
                stands=_project_stands,
                standing=True,
            ),
            id="a-project",
        ),
    ],
)
def test_a_delete_runs_alone_and_one_taken_over_past_its_lease_changes_nothing_made_again_since(
    estate: GovernedCatalog, two_connections: PostgresDatabase, moto_url: str, monkeypatch: pytest.MonkeyPatch, case: _Taken
) -> None:
    path, body = case.create
    if case.obj.startswith("warehouse:"):
        assert estate.client.post(path, json=body, headers=estate.bearer(ROOT)).status_code == 200
        _store(moto_url).put_object(Bucket=body["bucket"], Key=_FIRST_TO_GO, Body=b"x")
    seeded = {held for held in estate.store.tuples() if held[2] == case.obj}
    # The first delete waits past its mark and before its next change, until the test has run the others.
    gate = _Gate()
    case.hold(monkeypatch, gate.wait_once)
    with ThreadPoolExecutor(max_workers=1) as pool:
        stale = pool.submit(lambda: estate.client.delete(case.door, params=case.params, headers=estate.bearer(ROOT)))
        assert gate.reached.wait(30), "the first delete never reached the step it waits at"
        alone = estate.client.delete(case.door, headers=estate.bearer(ROOT))
        # The first delete's request is taken for dead: its attempt is aged past the lease, as a crash would leave it.
        _execute(two_connections.url, case.age_its_attempt)
        taken_over = estate.client.delete(case.door, headers=estate.bearer(ROOT))
        again = estate.client.post(path, json=body, headers=estate.bearer(ROOT))
        gate.release.set()
        refused = stale.result(timeout=60)

    left = (case.stands(two_connections.url, moto_url), {held for held in estate.store.tuples() if held[2] == case.obj})
    answers = ((alone.status_code, alone.json().get("code")), taken_over.status_code, again.status_code, (refused.status_code, refused.json().get("code")))
    assert (answers, left) == (((409, 14), 200, 200, (409, 14)), (case.standing, seeded)), (alone.text, taken_over.text, again.text, refused.text)


def test_a_delete_past_its_lease_keeps_it_by_the_next_step_it_takes(
    estate: GovernedCatalog, two_connections: PostgresDatabase, moto_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    _store(moto_url).put_object(Bucket=body["bucket"], Key=_FIRST_TO_GO, Body=b"x")
    door = "/management/v1/warehouses/acme-wh"
    # The delete waits before its purge, where its attempt is aged past the lease, and again after the purge's first
    # delete request, which it asked for as the attempt still running.
    before_the_purge, in_the_purge = _Gate(), _Gate()
    _held_at(object_grants, "orphaned_children")(monkeypatch, before_the_purge.wait_once)
    _held_between_purge_batches(monkeypatch, in_the_purge.wait_once)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(lambda: estate.client.delete(door, params={"purge_bucket": "true"}, headers=estate.bearer(ROOT)))
        assert before_the_purge.reached.wait(30), "the delete never reached its purge"
        _execute(two_connections.url, _AGE_THE_WAREHOUSES_ATTEMPT)
        before_the_purge.release.set()
        assert in_the_purge.reached.wait(30), "the purge never deleted its first object"
        second = estate.client.delete(door, headers=estate.bearer(ROOT))
        in_the_purge.release.set()
        first = running.result(timeout=60)

    answers = (first.status_code, (second.status_code, second.json().get("code")))
    assert (answers, seeding.read_warehouse(two_connections.url, "acme-wh")) == ((200, (409, 14)), None), (first.text, second.text)


def _held_with_no_manifest_data(monkeypatch: pytest.MonkeyPatch, store: Any, bucket: str, wait: Callable[[], None]) -> None:  # noqa: ANN401 — boto3's client
    """Hold the first delete once its purge, deleting one object at a time, has left the namespace catalog no data file."""
    monkeypatch.setattr(stored_objects, "DELETE_BATCH", 1)
    delete = stored_objects.delete_objects

    def deleted_then_held(uri: str, storage_options: StorageOptions, paths: list[str]) -> None:
        delete(uri, storage_options, paths)
        left = store.list_objects_v2(Bucket=bucket, Prefix="__manifest/data/")
        if any("__manifest/data/" in path for path in paths) and not left.get("Contents"):
            wait()

    monkeypatch.setattr(stored_objects, "delete_objects", deleted_then_held)


def _held_with_the_bucket_gone(monkeypatch: pytest.MonkeyPatch, _store: Any, _bucket: str, wait: Callable[[], None]) -> None:  # noqa: ANN401 — boto3's client
    """Hold the first delete once its purge has deleted the bucket, before it ends the warehouse's row."""
    purge = warehouses.purge_bucket

    def purged_then_held(*args: Any, **kwargs: Any) -> int:  # noqa: ANN401 — the purge's own arguments
        removed = purge(*args, **kwargs)
        wait()
        return removed

    monkeypatch.setattr(warehouses, "purge_bucket", purged_then_held)


@pytest.mark.parametrize(
    ("hold", "stale_replica"),
    [
        # A replica that read the namespace catalog before the cascade lists what is gone, and its reads fail.
        pytest.param(_held_with_no_manifest_data, True, id="a-stale-replica-mid-purge"),
        # A replica holding no connection builds one against a bucket that no longer exists, and the build fails.
        pytest.param(_held_with_the_bucket_gone, False, id="a-fresh-replica-after-the-bucket"),
    ],
)
def test_a_delete_meeting_another_deletes_purge_is_told_to_retry(
    estate: GovernedCatalog, moto_url: str, monkeypatch: pytest.MonkeyPatch, hold: Callable[..., None], *, stale_replica: bool
) -> None:
    """A delete of a warehouse whose earlier delete is emptying its bucket, served by another replica, is told to retry,
    as a delete meeting another's mark is, and the earlier one ends the warehouse. Measured on the deployed estate
    2026-12-20 (helm rev 280): such a delete answered 500 code 18, its plan's read of a table it still listed refused
    NotFound on a ``__manifest`` data file the purge had deleted."""
    admin = estate.bearer(ROOT)
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    assert estate.client.post("/management/v1/warehouses", json=body, headers=admin).status_code == 200
    assert estate.client.post("/v1/namespace/acme-wh$ns/create", json={}, headers=admin).status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    made = estate.client.post("/v1/table/acme-wh$ns$t/create", content=rows, headers={**admin, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert made.status_code == 200, made.text
    # The replica that served the creates holds its connection to the warehouse's root; the first delete runs on another.
    state = app_of(estate.client).state
    replica = state.connections if stale_replica else NamespaceConnections()
    monkeypatch.setattr(state, "connections", NamespaceConnections())
    gate = _Gate()
    hold(monkeypatch, _store(moto_url), body["bucket"], gate.wait_once)
    door, params = "/management/v1/warehouses/acme-wh", {"cascade": "true", "purge_bucket": "true"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(lambda: estate.client.delete(door, params=params, headers=admin))
        assert gate.reached.wait(30), "the first delete never reached the point it waits at"
        monkeypatch.setattr(state, "connections", replica)
        second = estate.client.delete(door, params=params, headers=admin)
        gate.release.set()
        first = running.result(timeout=60)

    answers = (first.status_code, (second.status_code, second.json().get("code")))
    assert answers == (200, (409, 14)), (first.text, second.text)


@pytest.mark.parametrize("remover", ["another-delete", "a-table-drop"])
def test_a_delete_whose_plan_meets_a_table_removed_since_it_listed_is_told_to_retry(
    estate: GovernedCatalog, monkeypatch: pytest.MonkeyPatch, remover: str
) -> None:
    """A delete that listed a warehouse's tables before another delete's cascade detached them, or before a drop removed
    one, and describes them after, is told to retry, never that the warehouse or a table is absent. Measured on the
    deployed estate 2026-12-20 (helm rev 281): such a delete answered 404, its plan's describe of a listed table refused
    TableNotFound, and its caller went on as though the warehouse were gone while the other delete still ran."""
    admin = estate.bearer(ROOT)
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    assert estate.client.post("/management/v1/warehouses", json=body, headers=admin).status_code == 200
    assert estate.client.post("/v1/namespace/acme-wh$ns/create", json={}, headers=admin).status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    made = estate.client.post("/v1/table/acme-wh$ns$t/create", content=rows, headers={**admin, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert made.status_code == 200, made.text
    listed, cascaded = _Gate(), _Gate()
    _held_at(objects, "identify_descendants")(monkeypatch, listed.wait_once)
    purge = warehouses.purge_bucket

    def held_then_purged(*args: Any, **kwargs: Any) -> int:  # noqa: ANN401 — the purge's own arguments
        cascaded.wait_once()
        return purge(*args, **kwargs)

    monkeypatch.setattr(warehouses, "purge_bucket", held_then_purged)
    door, params = "/management/v1/warehouses/acme-wh", {"cascade": "true", "purge_bucket": "true"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        late = pool.submit(lambda: estate.client.delete(door, params=params, headers=admin))
        assert listed.reached.wait(30), "the late delete never listed the warehouse's tables"
        if remover == "a-table-drop":
            ended = estate.client.post("/v1/table/acme-wh$ns$t/drop", headers=admin)
            listed.release.set()
            told = late.result(timeout=60)
        else:
            running = pool.submit(lambda: estate.client.delete(door, params=params, headers=admin))
            assert cascaded.reached.wait(30), "the running delete never finished its cascade"
            listed.release.set()
            told = late.result(timeout=60)
            cascaded.release.set()
            ended = running.result(timeout=60)

    answers = ((told.status_code, told.json().get("code")), ended.status_code)
    assert answers == ((409, 14), 200), (told.text, ended.text)


_WAREHOUSE_GRANT = ("/management/v1/warehouse/acme-wh/access/grant", "POST", {"user": "dex~erin", "relation": "reader"})
_PROJECT_MEMBER = ("/management/v1/projects/acme/members", "PUT", {"user": "dex~erin", "relation": "member"})


@pytest.mark.parametrize(
    ("grant", "delete", "obj", "answered"),
    [
        pytest.param(_WAREHOUSE_GRANT, "/management/v1/warehouses/acme-wh", "warehouse:acme-wh", 200, id="a-warehouse-grant"),
        pytest.param(
            ("/management/v1/projects/acme/access/grant", "POST", {"user": "dex~erin", "relation": "describer"}),
            "/management/v1/projects/acme",
            "project:acme",
            200,
            id="a-project-grant",
        ),
        pytest.param(_PROJECT_MEMBER, "/management/v1/projects/acme", "project:acme", 200, id="a-project-member"),
        # The grant's transaction ends under it before it writes, as a lost connection or the server's idle timeout ends
        # one, so its hold is gone and the delete runs meanwhile: the grant fails, and takes back what it wrote. Its commit
        # got no answer, which the database seam answers 500 (`CommitOutcomeUnknownError`).
        pytest.param(_WAREHOUSE_GRANT, "/management/v1/warehouses/acme-wh", "warehouse:acme-wh", 500, id="a-warehouse-grant-whose-hold-was-lost"),
        pytest.param(_PROJECT_MEMBER, "/management/v1/projects/acme", "project:acme", 500, id="a-project-member-whose-hold-was-lost"),
    ],
)
def test_a_grant_written_while_its_object_is_deleted_outlives_nothing(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    grant: tuple[str, str, dict[str, str]],
    delete: str,
    obj: str,
    answered: int,
) -> None:
    if obj.startswith("warehouse:"):
        body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
        assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    reached, release = threading.Event(), threading.Event()
    write = fga_writes.write_tuples

    async def authorized_then_held(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the write's own arguments and answer
        # The grant was authorized while its object stood; it writes once the test has sent the delete.
        reached.set()
        await asyncio.to_thread(release.wait, 30)
        return await write(*args, **kwargs)

    monkeypatch.setattr(fga_writes, "write_tuples", authorized_then_held)
    path, method, sent = grant
    with ThreadPoolExecutor(max_workers=2) as pool:
        granting = pool.submit(lambda: estate.client.request(method, path, json=sent, headers=estate.bearer(ROOT)))
        assert reached.wait(30), "the grant never reached its write"
        if answered != 200:
            assert end_open_transactions(two_connections) == 1, "the grant held no transaction open at its write"
        deleting = pool.submit(lambda: estate.client.delete(delete, headers=estate.bearer(ROOT)))
        until_waiting_on_a_lock(two_connections, 1, unless=deleting.done)
        release.set()
        granted, deleted = granting.result(timeout=60), deleting.result(timeout=60)

    left = {held for held in estate.store.tuples() if obj in (held[0], held[2])}
    assert ((granted.status_code, deleted.status_code), left) == ((answered, 200), set()), (granted.text, deleted.text)


def _unanswered(_database: Database) -> None:
    raise ConnectionError("the catalog's database did not answer")


@pytest.mark.parametrize(
    ("held_before", "read", "answered"),
    [
        # The hold's transaction changed nothing, so a grant whose project stands as it held it stands.
        pytest.param(False, True, 200, id="a-grant-on-a-project-that-still-stands"),
        # The project cannot be read, as when the outage that ended the hold lasts: the grant fails, and the tuple it found
        # in the store before it wrote is another grant's, which stays.
        pytest.param(True, False, 500, id="a-re-grant-whose-project-cannot-be-read"),
    ],
)
def test_a_grant_whose_hold_ends_under_it_takes_back_only_what_it_wrote(
    estate: GovernedCatalog, two_connections: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, held_before: bool, read: bool, answered: int
) -> None:
    door, sent = "/management/v1/projects/acme/access/grant", {"user": "dex~erin", "relation": "describer"}
    if held_before:
        assert estate.client.post(door, json=sent, headers=estate.bearer(ROOT)).status_code == 200
    reached, release = threading.Event(), threading.Event()
    write = fga_writes.write_tuples

    async def held_at_its_write(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the write's own arguments and answer
        reached.set()
        await asyncio.to_thread(release.wait, 30)
        return await write(*args, **kwargs)

    monkeypatch.setattr(fga_writes, "write_tuples", held_at_its_write)
    with ThreadPoolExecutor(max_workers=1) as pool:
        granting = pool.submit(lambda: estate.client.post(door, json=sent, headers=estate.bearer(ROOT)))
        assert reached.wait(30), "the grant never reached its write"
        assert end_open_transactions(two_connections) == 1, "the grant held no transaction open at its write"
        if not read:
            monkeypatch.setattr(Database, "reading", _unanswered)
        release.set()
        granted = granting.result(timeout=60)

    stands = ("user:dex~erin", "describer", "project:acme") in estate.store.tuples()
    assert (granted.status_code, stands) == (answered, True), granted.text


def test_a_project_made_again_while_its_delete_starts_leaves_no_grant_on_it(
    estate: GovernedCatalog, two_connections: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    reached, release = threading.Event(), threading.Event()
    seed = object_grants.seed_project_admin

    async def held_at_the_grant(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401 — the seed's own arguments
        # The create waits here, inside its transaction, until the test has started the delete.
        reached.set()
        await asyncio.to_thread(release.wait, 30)
        return await seed(*args, **kwargs)

    monkeypatch.setattr(object_grants, "seed_project_admin", held_at_the_grant)
    with ThreadPoolExecutor(max_workers=2) as pool:
        creating = pool.submit(lambda: estate.client.post("/management/v1/projects", json={"id": "acme"}, headers=estate.bearer(ROOT)))
        assert reached.wait(30), "the create never reached its grant"
        deleting = pool.submit(lambda: estate.client.delete("/management/v1/projects/acme", headers=estate.bearer(ROOT)))
        until_waiting_on_a_lock(two_connections, 1, unless=deleting.done)
        release.set()
        created, deleted = creating.result(timeout=60), deleting.result(timeout=60)

    left = ({held for held in estate.store.tuples() if held[2] == "project:acme"}, seeding.read_project(two_connections.url, "acme"))
    assert ((created.status_code, deleted.status_code), left) == ((200, 200), (set(), None)), (created.text, deleted.text)


def _held_in_the_store(monkeypatch: pytest.MonkeyPatch, gate: _Gate, *, first: str) -> None:
    """Hold the ``first`` door, a purge or acme-wh's create, where it reaches the store, until the test lets it go. A
    purged bucket's tags go with it, as S3 drops them; moto keeps them by the bucket's ARN past its delete
    (`moto/s3/models.py`: `delete_bucket` pops the bucket, `put_bucket_tagging` keys the tagger by ARN)."""
    purge, provision = warehouses.purge_bucket, warehouses.provision_bucket

    def purged(bucket: str, storage_options: StorageOptions, *, before_each_delete: Callable[[], None]) -> int:
        if first == "purge":
            gate.wait_once()
        removed = purge(bucket, storage_options, before_each_delete=before_each_delete)
        s3_backends[DEFAULT_ACCOUNT_ID]["aws"].tagger.delete_all_tags_for_resource(f"arn:aws:s3:::{bucket}")
        return removed

    def provisioned(bucket: str, storage_options: StorageOptions, *, warehouse_id: str, claim: warehouses.BucketClaim) -> None:
        if first == "create" and warehouse_id == "acme-wh":
            gate.wait_once()
        provision(bucket, storage_options, warehouse_id=warehouse_id, claim=claim)

    monkeypatch.setattr(warehouses, "purge_bucket", purged)
    monkeypatch.setattr(warehouses, "provision_bucket", provisioned)


def _stands(url: str, warehouse_id: str) -> bool | None:
    """Whether the warehouse stands, ``False`` for one kept deleted, ``None`` where no row holds its id."""
    record = seeding.read_warehouse(url, warehouse_id)
    return None if record is None else record.deleted_at is None


@pytest.mark.parametrize(
    ("kept", "first", "expected"),
    [
        pytest.param(True, "purge", ({"purge": (200, None), "create": (409, 14), "rival": (409, 2)}, (None, None, False, None)), id="purge-then-revive"),
        pytest.param(True, "create", ({"purge": (409, 14), "create": (200, None), "rival": (409, 2)}, (True, None, True, "acme-wh")), id="revive-then-purge"),
        pytest.param(False, "create", ({"purge": (409, 14), "create": (200, None), "rival": (409, 2)}, (True, None, True, "acme-wh")), id="re-post-then-purge"),
    ],
)
def test_a_create_and_a_purge_of_one_warehouse_at_once_leave_its_bucket_to_whichever_held_its_row_first(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    kept: bool,
    first: str,
    expected: tuple[dict[str, tuple[int, int | None]], tuple[object, ...]],
) -> None:
    """A create of a warehouse that stands, or of one kept deleted, marks its bucket for it whatever the bucket carries,
    because the warehouse's row holds the bucket; a purge ends that row and frees the bucket for another project's
    warehouse. Whichever holds the row first decides: a purge marked first refuses the create until it has ended, and a
    create holding the row refuses the purge, so its mark never lands on a bucket another project took meanwhile."""
    admin = estate.bearer(ROOT)
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    assert estate.client.post("/management/v1/warehouses", json=body, headers=admin).status_code == 200
    if kept:
        assert estate.client.delete("/management/v1/warehouses/acme-wh", headers=admin).status_code == 200
    gate = _Gate()
    _held_in_the_store(monkeypatch, gate, first=first)
    doors = {
        "purge": lambda: estate.client.delete("/management/v1/warehouses/acme-wh", params={"purge_bucket": "true"}, headers=admin),
        "create": lambda: estate.client.post("/management/v1/warehouses", json=body, headers=admin),
    }

    with ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(doors[first])
        assert gate.reached.wait(30), f"the {first} never reached the store"
        sent = {name: door() for name, door in doors.items() if name != first}
        sent["rival"] = estate.client.post("/management/v1/warehouses", json={**body, "id": "mallory-wh", "project": "mallory"}, headers=admin)
        gate.release.set()
        sent[first] = held.result(timeout=60)

    answers = {name: (answer.status_code, answer.json().get("code")) for name, answer in sent.items()}
    granted = any(grant[2] == "warehouse:acme-wh" for grant in estate.store.tuples())
    left = (_stands(two_connections.url, "acme-wh"), _stands(two_connections.url, "mallory-wh"), granted, _bucket_mark(moto_url, body["bucket"]))
    assert (answers, left) == expected, {name: answer.text for name, answer in sent.items()}


def _execute(url: str, statement: LiteralString) -> None:
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(statement)


def _read_warehouse(url: str) -> object:
    return seeding.read_warehouse(url, "acme-wh")


def _read_project(url: str) -> object:
    return seeding.read_project(url, "acme")


@pytest.mark.parametrize(
    ("door", "obj", "read", "change"),
    [
        pytest.param(
            "/management/v1/warehouses/acme-wh",
            "warehouse:acme-wh",
            _read_warehouse,
            "UPDATE rask.warehouses SET protected = true, protected_by = 'rival' WHERE id = 'acme-wh'",
            id="a-warehouse-protected",
        ),
        pytest.param(
            "/management/v1/warehouses/acme-wh",
            "warehouse:acme-wh",
            _read_warehouse,
            "UPDATE rask.warehouses SET managed_by = 'git' WHERE id = 'acme-wh'",
            id="a-warehouse-declared-in-git",
        ),
        pytest.param(
            "/management/v1/projects/acme",
            "project:acme",
            _read_project,
            "UPDATE rask.projects SET protected = true, protected_by = 'rival' WHERE id = 'acme'",
            id="a-project-protected",
        ),
        pytest.param(
            "/management/v1/projects/acme",
            "project:acme",
            _read_project,
            "UPDATE rask.projects SET managed_by = 'git' WHERE id = 'acme'",
            id="a-project-declared-in-git",
        ),
    ],
)
def test_a_delete_of_what_changed_after_its_checks_is_told_to_retry_and_changes_nothing(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    door: str,
    obj: str,
    read: Callable[[str], object],
    change: LiteralString,
) -> None:
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    if obj.startswith("warehouse:"):
        assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    held = {grant for grant in estate.store.tuples() if grant[2] == obj}
    changed: list[object] = []
    judge = hierarchy.require_not_protected

    def judged_then_changed(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the check's own arguments
        # The delete judges the row it read; the rival's change lands then, before the delete's mark.
        judge(*args, **kwargs)
        if not changed:
            _execute(two_connections.url, change)
            changed.append(read(two_connections.url))

    monkeypatch.setattr(hierarchy, "require_not_protected", judged_then_changed)

    refused = estate.client.delete(door, headers=estate.bearer(ROOT))

    left = (read(two_connections.url), {grant for grant in estate.store.tuples() if grant[2] == obj})
    assert ((refused.status_code, refused.json().get("code")), left) == ((409, 14), (changed[0], held)), refused.text


@pytest.mark.parametrize(
    ("door", "doors", "write", "read", "mark"),
    [
        pytest.param(
            "/management/v1/warehouses/acme-wh/protection",
            warehouse_doors,
            "protect_warehouse",
            _read_warehouse,
            "UPDATE rask.warehouses SET deleting_by = 'deleter' WHERE id = 'acme-wh'",
            id="a-warehouse",
        ),
        pytest.param(
            "/management/v1/projects/acme/protection",
            project_doors,
            "protect_project",
            _read_project,
            "UPDATE rask.projects SET deleting_by = 'deleter' WHERE id = 'acme'",
            id="a-project",
        ),
    ],
)
def test_a_change_to_what_a_started_delete_ends_is_refused_and_changes_nothing(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    door: str,
    doors: ModuleType,
    write: str,
    read: Callable[[str], object],
    mark: LiteralString,
) -> None:
    if doors is warehouse_doors:
        body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
        assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    written = getattr(doors, write)
    marked: list[object] = []

    async def marked_then_written(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the write's own arguments
        # The door read the row before any delete of it started; a delete's mark lands then, before the door writes.
        await asyncio.to_thread(_execute, two_connections.url, mark)
        marked.append(read(two_connections.url))
        await written(*args, **kwargs)

    monkeypatch.setattr(doors, write, marked_then_written)

    refused = estate.client.post(door, json={"protected": True}, headers=estate.bearer(ROOT))

    assert ((refused.status_code, refused.json().get("code")), read(two_connections.url)) == ((409, 14), marked[0]), refused.text


#: A deferred check on the warehouses table that refuses the first insert's transaction at its commit and no other: a
#: sequence's count is kept whatever the transaction that took it does.
_REFUSED_ONCE: tuple[LiteralString, ...] = (
    "CREATE SEQUENCE rask.refusals",
    "CREATE FUNCTION rask.refused_once() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS "
    "$$ BEGIN IF nextval('rask.refusals') = 1 THEN RAISE EXCEPTION 'refused at the commit' USING ERRCODE = 'check_violation'; "
    "END IF; RETURN NULL; END $$",
    # The warehouse's own row, not the claim its create files first, which does not stand.
    "CREATE CONSTRAINT TRIGGER refused_once AFTER INSERT ON rask.warehouses DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
    " WHEN (NEW.deleted_at IS NULL) EXECUTE FUNCTION rask.refused_once()",
)


def _nothing_staged(_database: PostgresDatabase) -> None:
    """The first create fails at its grant, which the case's seed raises."""


def _the_first_commit_refused(database: PostgresDatabase) -> None:
    with psycopg.connect(database.url, autocommit=True) as owner:
        for statement in _REFUSED_ONCE:
            owner.execute(statement)


@pytest.mark.parametrize(
    ("door", "body", "seeds", "seed_name", "obj", "stage", "raised", "blocked_on", "answers"),
    [
        pytest.param(
            "/management/v1/warehouses",
            {"id": "racing-wh", "project": "acme"},
            warehouse_grants,
            "seed_warehouse",
            "warehouse:racing-wh",
            _nothing_staged,
            ServiceUnavailableError("the authorization store stopped answering"),
            # The second create's claim meets the row the first's transaction wrote.
            "transactionid",
            (503, 200),
            id="a-warehouse-whose-grant-fails",
        ),
        pytest.param(
            "/management/v1/projects",
            {"id": "racing"},
            object_grants,
            "seed_project_admin",
            "project:racing",
            _nothing_staged,
            ServiceUnavailableError("the authorization store stopped answering"),
            # The second create takes the id's lock the first holds.
            "advisory",
            (503, 200),
            id="a-project-whose-grant-fails",
        ),
        pytest.param(
            "/management/v1/warehouses",
            {"id": "racing-wh", "project": "acme"},
            warehouse_grants,
            "seed_warehouse",
            "warehouse:racing-wh",
            _the_first_commit_refused,
            None,
            # The second create, holding the claim it took over, takes the id's lock the first's take-back holds.
            "advisory",
            (500, 200),
            id="a-warehouse-whose-commit-is-refused",
        ),
    ],
)
def test_a_failed_create_takes_back_no_grant_a_create_of_its_id_wrote_since(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    door: str,
    body: dict[str, str],
    seeds: Any,  # noqa: ANN401 — the module whose seed the case holds
    seed_name: str,
    obj: str,
    stage: Callable[[PostgresDatabase], None],
    raised: Exception | None,
    blocked_on: str,
    answers: tuple[int, int],
) -> None:
    sent = {**body, "bucket": f"lake-{token_hex(4)}"} if "project" in body else body
    if "project" in body:
        # A second create of a warehouse writes its grants only once it holds the claim, which it takes over from the
        # first past a request's lease: here at once.
        monkeypatch.setattr(request_lease, "LEASE", timedelta())
    stage(two_connections)
    seed, take_back = getattr(seeds, seed_name), object_grants.take_back_created
    withdraw = warehouse_doors._withdraw  # noqa: SLF001 — the failed create's withdrawal the stage holds
    second: dict[str, Future[httpx2.Response]] = {}
    reached = threading.Event()
    calls, withdrawals = 0, 0

    async def first_waits(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the seed's own arguments and answer
        # The first create writes its grants, then waits until the second waits on its id, then fails as the case says.
        nonlocal calls
        calls += 1
        written = await seed(*args, **kwargs)
        if calls == 1:
            reached.set()
            await asyncio.to_thread(until_waiting_on_a_lock, two_connections, 1)
            if raised is not None:
                raise raised
        return written

    async def after_the_second(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the take-back's own arguments
        # Held until the second create waits on what the first holds (its transaction, or the id's lock), or has answered:
        # a take-back that let go of the id first would meet the grants the second wrote meanwhile.
        await asyncio.to_thread(until_waiting_on_a_lock, two_connections, 1, unless=second["create"].done, event=blocked_on)
        await take_back(*args, **kwargs)

    async def withdrawn_after_the_second(database: Database, warehouse_id: str, attempt: str) -> None:
        # The first create's claim is withdrawn once the second has answered. Withdrawn between the first's rollback and
        # the second's takeover, the second meets no row and is told to retry, which is the claim race
        # test_a_claim_that_meets_a_row_gone_before_its_read_is_told_to_retry pins, not this one.
        nonlocal withdrawals
        withdrawals += 1
        if withdrawals == 1:
            await asyncio.to_thread(wait, [second["create"]], 60)
        await withdraw(database, warehouse_id, attempt)

    monkeypatch.setattr(seeds, seed_name, first_waits)
    monkeypatch.setattr(object_grants, "take_back_created", after_the_second)
    monkeypatch.setattr(warehouse_doors, "_withdraw", withdrawn_after_the_second)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(lambda: estate.client.post(door, json=sent, headers=estate.bearer(ROOT)))
        assert reached.wait(30), "the first create never wrote its grants"
        second["create"] = pool.submit(lambda: estate.client.post(door, json=sent, headers=estate.bearer(ROOT)))
        failed, made = first.result(timeout=60), second["create"].result(timeout=60)

    held = {grant for grant in estate.store.tuples() if grant[2] == obj}
    assert ((failed.status_code, made.status_code), bool(held)) == (answers, True), (failed.text, made.text)


class _HeldAtTheMark:
    """A create's store calls staged: each is logged by name as the store client is asked it, and the first create's mark
    waits, after its CreateBucket, until the test lets it go."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.reached = threading.Event()
        self.go = threading.Event()
        client, mark = warehouses.object_client, warehouses._mark  # noqa: SLF001 — the store call the stage holds

        def logged(options: StorageOptions) -> Any:  # noqa: ANN401 — boto3's client is typed by stubs this suite does not install
            return _Logged(client(options), self.calls)

        def held(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the mark's own arguments
            self.reached.set()
            if not self.go.wait(30):
                raise RuntimeError("the test never let the mark go")
            mark(*args, **kwargs)

        monkeypatch.setattr(warehouses, "object_client", logged)
        monkeypatch.setattr(warehouses, "_mark", held)


class _Logged:
    """A store client that logs the name of each call it is asked."""

    def __init__(self, client: Any, calls: list[str]) -> None:  # noqa: ANN401 — boto3's client is typed by stubs this suite does not install
        self._client, self._calls = client, calls

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 — the client's own attribute
        found = getattr(self._client, name)
        if not callable(found):
            return found

        def call(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the call's own arguments and answer
            self._calls.append(name)
            return found(*args, **kwargs)

        return call


def _bucket_mark(moto_url: str, bucket: str) -> str | None:
    """The warehouse ``bucket`` is marked as, read off the store; ``None`` for a bucket that carries no mark."""
    try:
        tag_set = _store(moto_url).get_bucket_tagging(Bucket=bucket)["TagSet"]
    except botocore.exceptions.ClientError:
        return None
    return {tag["Key"]: tag["Value"] for tag in tag_set}.get(warehouses.BUCKET_MARK)


def test_only_the_create_holding_a_warehouses_claim_touches_the_store_and_another_is_told_to_retry(
    estate: GovernedCatalog, monkeypatch: pytest.MonkeyPatch, moto_url: str
) -> None:
    """A declaration re-applied twice at once, or a create retried while the first still runs, names one warehouse. The
    first holds its claim between its CreateBucket and its mark, where the bucket stands unmarked and a read of it could
    not tell the first's bucket from one nobody marked: the second is told to retry before any store call, and withdraws
    nothing. The first makes the warehouse, and the second, sent again, answers it as it stands."""
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    stage = _HeldAtTheMark(monkeypatch)

    with ThreadPoolExecutor(max_workers=1) as pool:
        making = pool.submit(estate.client.post, "/management/v1/warehouses", json=body, headers=estate.bearer(ROOT))
        assert stage.reached.wait(30), "the first create never reached its mark"
        before = len(stage.calls)
        second = estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT))
        by_the_second = stage.calls[before:]
        stage.go.set()
        first = making.result(timeout=60)
    again = estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT))

    answers = [(answer.status_code, answer.json().get("code")) for answer in (first, second, again)]
    same = first.status_code == again.status_code == 200 and first.json()["created_at"] == again.json()["created_at"]
    left = (answers, by_the_second, same, _bucket_mark(moto_url, body["bucket"]))
    assert left == ([(200, None), (409, 14), (200, None)], [], True, "acme-wh"), [answer.text for answer in (first, second, again)]


def test_a_create_whose_claim_the_timer_withdrew_under_it_writes_nothing_and_is_told_to_retry(
    estate: GovernedCatalog, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, moto_url: str
) -> None:
    """A create that holds its claim past a request's lease may find it withdrawn by the catalog's timer, or taken over by
    another create, by the time it writes the warehouse: it writes nothing and is told to retry. The bucket it made and
    marked meanwhile is this warehouse's by its mark, so the create sent again answers the warehouse."""
    client, admin = estate.client, estate.bearer(ROOT)
    assert client.portal is not None
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    stage = _HeldAtTheMark(monkeypatch)

    with ThreadPoolExecutor(max_workers=1) as pool:
        making = pool.submit(client.post, "/management/v1/warehouses", json=body, headers=admin)
        assert stage.reached.wait(30), "the first create never reached its mark"
        _execute(catalog_database.url, "UPDATE rask.warehouses SET claim_since = claim_since - interval '1 day' WHERE id = 'acme-wh'")
        ticked = client.portal.call(owed_steps.tick, Tick(app_of(client), get_settings()))
        stage.go.set()
        first = making.result(timeout=60)
    row = seeding.read_warehouse(catalog_database.url, "acme-wh")
    again = client.post("/management/v1/warehouses", json=body, headers=admin)

    answers = [(answer.status_code, answer.json().get("code")) for answer in (first, again)]
    left = (ticked.settled, answers, row, _bucket_mark(moto_url, body["bucket"]))
    assert left == (1, [(409, 14), (200, None)], None, "acme-wh"), [answer.text for answer in (first, again)]


def _left_a_claim(url: str, warehouse_id: str, bucket: str, *, ago: timedelta, managed_by: str | None = None) -> None:
    """A create's claim on ``warehouse_id`` and ``bucket`` in ``acme``, filed ``ago`` by an attempt that never came back,
    as git's where ``managed_by`` says so."""
    since = datetime.now(UTC) - ago
    claim = {"deleted_at": since, "claim_attempt": token_hex(8), "claim_since": since, "managed_by": managed_by}
    seeding.put_warehouse(url, {"id": warehouse_id, "project": "acme", "bucket": bucket, **claim})


def _left_holding(url: str, warehouse_id: str, *, ago: timedelta) -> WarehouseRecord:
    """The standing warehouse ``warehouse_id`` in ``mallory`` on a bucket the store holds, its row held ``ago`` by a create
    that never came back; the row as seeded."""
    since = datetime.now(UTC) - ago
    seeding.put_warehouse(url, {"id": warehouse_id, "project": "mallory", "bucket": f"lake-{token_hex(4)}", "held_by": token_hex(8), "held_since": since})
    seeded = seeding.read_warehouse(url, warehouse_id)
    assert seeded is not None
    return seeded


def test_a_claim_its_create_left_is_withdrawn_past_the_lease_or_taken_over_and_judged_afresh(
    estate: GovernedCatalog, catalog_database: PostgresDatabase, moto_url: str
) -> None:
    """A create that stopped after its hold committed (its pod ended, or it was cancelled before its own withdrawal ran)
    leaves its claim holding the id and the bucket for nothing, or the warehouse's own row refusing its delete. Past a
    request's lease the catalog's timer withdraws it: a claim goes, so its project deletes and the bucket may back another
    warehouse, and a warehouse's row is left as it was, so it deletes. A create of the warehouse meeting either takes it
    over as its own, git's claim included, and judges the bucket by its mark alone."""
    client, admin = estate.client, estate.bearer(ROOT)
    assert client.portal is not None
    # A bucket the stopped create may have made, standing unmarked: nothing shows the catalog made it.
    unmarked = f"lake-{token_hex(4)}"
    _store(moto_url).create_bucket(Bucket=unmarked)
    _left_a_claim(catalog_database.url, "acme-wh", unmarked, ago=2 * LEASE, managed_by="git")
    over = client.post("/management/v1/warehouses", json={"id": "acme-wh", "project": "acme", "bucket": unmarked}, headers=admin)
    left = f"lake-{token_hex(4)}"
    _left_a_claim(catalog_database.url, "left-wh", left, ago=2 * LEASE)
    held = client.delete("/management/v1/projects/acme", headers=admin)
    standing = _left_holding(catalog_database.url, "held-wh", ago=2 * LEASE)
    _store(moto_url).create_bucket(Bucket=standing.bucket)
    refused = client.delete("/management/v1/warehouses/held-wh", headers=admin)
    re_posted = _left_holding(catalog_database.url, "re-posted-wh", ago=2 * LEASE)
    _store(moto_url).create_bucket(Bucket=re_posted.bucket)
    over_standing = client.post("/management/v1/warehouses", json={"id": "re-posted-wh", "project": "mallory", "bucket": re_posted.bucket}, headers=admin)

    ticked = client.portal.call(owed_steps.tick, Tick(app_of(client), get_settings()))
    released = seeding.read_warehouse(catalog_database.url, "held-wh")
    with psycopg.connect(catalog_database.url) as connection:
        hold = connection.execute("SELECT held_by, held_since FROM rask.warehouses WHERE id = 'held-wh'").fetchone()
    deleted = client.delete("/management/v1/projects/acme", headers=admin)
    taken = client.post("/management/v1/warehouses", json={"id": "mallory-wh", "project": "mallory", "bucket": left}, headers=admin)
    retired = client.delete("/management/v1/warehouses/held-wh", headers=admin)

    sent = (over, held, refused, over_standing, deleted, taken, retired)
    answers = [(answer.status_code, answer.json().get("code")) for answer in sent]
    rows = (seeding.read_warehouse(catalog_database.url, "acme-wh"), seeding.read_warehouse(catalog_database.url, "left-wh"))
    marks = (_bucket_mark(moto_url, unmarked), _bucket_mark(moto_url, re_posted.bucket))
    unheld = standing.model_copy(update={"held_by": None})
    expected = (
        [(409, 2), (409, 3), (409, 14), (200, None), (200, None), (200, None), (200, None)],
        (None, "re-posted-wh"),
        2,
        (None, None),
        unheld,
        (None, None),
    )
    assert (answers, marks, ticked.settled, rows, released, hold) == expected, [answer.text for answer in sent]


def test_a_claim_that_meets_a_row_gone_before_its_read_is_told_to_retry(
    estate: GovernedCatalog, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claim's insert takes no lock on the row it meets, so that row may go before the create reads it: another create's
    claim withdrawn as it failed, or a warehouse a purge ended. Nothing holds the id then, and the create is told to retry,
    never answered a server error."""
    bucket = f"lake-{token_hex(4)}"
    _left_a_claim(catalog_database.url, "acme-wh", bucket, ago=timedelta())
    file_claim = warehouses.file_claim

    async def met_then_gone(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the claim's own arguments
        await file_claim(*args, **kwargs)
        with psycopg.connect(catalog_database.url, autocommit=True) as other:
            other.execute("DELETE FROM rask.warehouses WHERE id = 'acme-wh'")

    monkeypatch.setattr(warehouses, "file_claim", met_then_gone)

    answer = estate.client.post("/management/v1/warehouses", json={"id": "acme-wh", "project": "acme", "bucket": bucket}, headers=estate.bearer(ROOT))

    assert (answer.status_code, answer.json().get("code")) == (409, 14), answer.text
