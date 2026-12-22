"""The catalog's database decides between requests that race on one project or warehouse, and the loser leaves nothing.

A test stages a race by holding a lock on its own connection until the catalog's sessions wait on it, or by stopping one
request at a named step until the others have run.
"""

import asyncio
import itertools
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from functools import partial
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
from catalog.services import projects, request_lease, roles, warehouses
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
    """The catalog with `root` its estate admin, and the projects `acme` and `mallory`."""
    del two_connections
    governed_catalog.store.write((governed_catalog.person(ROOT), "admin", "estate:rask"))
    for project in ("acme", "mallory"):
        made = governed_catalog.client.post("/management/v1/projects", json={"id": project}, headers=governed_catalog.bearer(ROOT))
        assert made.status_code == 200, made.text
    return governed_catalog


def _at_once(estate: GovernedCatalog, database: PostgresDatabase, bodies: list[dict[str, Any]]) -> list[httpx2.Response]:
    """Send each of `bodies` to the create door at once, held until both wait on the warehouses table.

    A create that answers without reaching the table ends the wait, and the caller's assertion reports it.
    """
    with psycopg.connect(database.url) as holder, ThreadPoolExecutor(max_workers=2) as pool:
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
    """The tuples only the losing create could have written.

    With an id of its own, that is every tuple on its warehouse. With the winner's id, it is the link from its project.
    """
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
    """Two warehouses on one bucket, or one id in two projects, would give one project's admins the other's tables."""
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
    ("made", "first", "answers", "holds", "stands"),
    [
        pytest.param("warehouse", "create", {"create": (200, None), "delete": (409, 3)}, ["acme-wh"], (True, True), id="the-create-first"),
        pytest.param("warehouse", "delete", {"delete": (200, None), "create": (404, 1)}, None, (False, False), id="the-delete-first"),
        pytest.param("role", "delete", {"delete": (200, None), "create": (404, 1)}, None, (False, False), id="the-delete-before-a-role"),
    ],
)
def test_a_project_delete_racing_a_create_in_it_leaves_nothing_without_its_project(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    two_connections: PostgresDatabase,
    made: str,
    first: str,
    answers: dict[str, tuple[int, int | None]],
    holds: list[str] | None,
    stands: tuple[bool, bool],
) -> None:
    """The request that reaches the project's row first succeeds, and the other is refused."""
    door, body = {
        "warehouse": ("warehouses", {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}),
        "role": ("projects/acme/roles", {"name": "readers"}),
    }[made]
    sends: dict[str, Callable[[], httpx2.Response]] = {
        "create": lambda: estate.client.post(f"/management/v1/{door}", json=body, headers=estate.bearer(ROOT)),
        "delete": lambda: estate.client.delete("/management/v1/projects/acme", headers=estate.bearer(ROOT)),
    }
    second = "delete" if first == "create" else "create"
    with psycopg.connect(two_connections.url) as holder, ThreadPoolExecutor(max_workers=2) as pool:
        # The request sent first waits for the project's row first, and so gets it first.
        holder.execute("SELECT 1 FROM rask.projects WHERE id = 'acme' FOR UPDATE")
        sent = {first: pool.submit(sends[first])}
        until_waiting_on_a_lock(two_connections, 1)
        sent[second] = pool.submit(sends[second])
        until_waiting_on_a_lock(two_connections, 2)
        holder.commit()
        answered = {name: answer.result(timeout=60) for name, answer in sent.items()}

    codes = {name: (answer.status_code, answer.json().get("code")) for name, answer in answered.items()}
    project, warehouse = seeding.read_project(two_connections.url, "acme"), seeding.read_warehouse(two_connections.url, "acme-wh")
    # Whether the project is there with no delete started, and whether the warehouse is in it.
    left = (project is not None and project.deleting_by is None, warehouse is not None and warehouse.project == "acme")
    assert (codes, answered["delete"].json().get("holds"), left) == (answers, holds, stands), {name: answer.text for name, answer in answered.items()}


@pytest.mark.parametrize(
    ("door", "body"),
    [
        pytest.param("roles", {"name": "readers"}, id="a-role"),
        pytest.param("labels/define", {"name": "tier", "scope": ["table"], "kind": "marker"}, id="a-label"),
    ],
)
def test_what_is_made_in_a_project_deleted_meanwhile_is_answered_as_in_a_missing_one(
    estate: GovernedCatalog, two_connections: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, door: str, body: dict[str, Any]
) -> None:
    """The whole delete runs after the door found the project and before it writes."""
    found, deleted = projects.get_project, list[int]()

    async def _then_deleted(*args: Any, **kwargs: Any) -> object:  # noqa: ANN401 — the read's own arguments
        monkeypatch.setattr(projects, "get_project", found)
        project = await found(*args, **kwargs)
        delete = partial(estate.client.delete, "/management/v1/projects/acme", headers=estate.bearer(ROOT))
        # Not `run_in_threadpool`, which would carry this request's open transaction into the delete.
        deleted.append((await asyncio.get_running_loop().run_in_executor(None, delete)).status_code)
        return project

    monkeypatch.setattr(projects, "get_project", _then_deleted)
    late = estate.client.post(f"/management/v1/projects/acme/{door}", json=body, headers=estate.bearer(ROOT))

    with psycopg.connect(two_connections.url) as reader:
        left = reader.execute("SELECT name FROM rask.roles WHERE project = 'acme' UNION ALL SELECT name FROM rask.label_definitions").fetchall()
    assert deleted == [200], "the project was not deleted between the door's read and its write"
    assert (late.status_code, late.json().get("code"), left) == (404, 1, []), late.text
    assert not [held for held in estate.store.tuples() if held[0] == "project:acme"], "the refused role kept its link to the project"


def test_a_project_delete_that_finds_a_role_made_meanwhile_names_it_and_ends_it_when_sent_again(
    estate: GovernedCatalog, two_connections: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The role is written straight to the database, as a replica of the release before writes it while the delete runs."""
    end_its_roles, arrived = project_doors._end_its_roles, uuid.uuid4()

    async def _then_one_more(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the step's own arguments
        monkeypatch.setattr(project_doors, "_end_its_roles", end_its_roles)
        await end_its_roles(*args, **kwargs)
        with psycopg.connect(two_connections.url) as writer:
            writer.execute("INSERT INTO rask.roles (id, project, name, created_by) VALUES (%s, 'acme', 'late', 'user:ada')", (arrived,))

    monkeypatch.setattr(project_doors, "_end_its_roles", _then_one_more)
    refused, repeated = (estate.client.delete("/management/v1/projects/acme", headers=estate.bearer(ROOT)) for _ in range(2))

    assert (refused.status_code, refused.json().get("code"), refused.json().get("holds")) == (409, 3, [f"role:{arrived}"]), refused.text
    with psycopg.connect(two_connections.url) as reader:
        left = reader.execute("SELECT id FROM rask.roles WHERE project = 'acme'").fetchall()
    assert (repeated.status_code, left, seeding.read_project(two_connections.url, "acme")) == (200, [], None), repeated.text


def _store(moto_url: str) -> Any:  # noqa: ANN401 — boto3's client is typed by stubs this suite does not install
    return boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")


def _warehouse_stands(url: str, moto_url: str) -> object:
    """Whether the warehouse is there, and what the namespace index in its bucket still holds.

    The index is read from the store, because an open namespace connection keeps what it has read and would hide a purge.
    """
    row = seeding.read_warehouse(url, "acme-wh")
    if row is None:
        return "no warehouse"
    listed = _store(moto_url).list_objects_v2(Bucket=row.bucket).get("Contents", [])
    return (row.deleted_at is None, sorted({item["Key"].split("/")[1] for item in listed if item["Key"].startswith("__manifest/")}))


def _project_stands(url: str, _moto_url: str) -> object:
    row = seeding.read_project(url, "acme")
    return row is not None and row.deleting_by is None


class _Taken(BaseModel):
    """A delete whose lease ran out and which another delete took over."""

    # Pydantic has no schema for `LiteralString`, the type psycopg's `execute` asks of a statement.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    create: tuple[str, dict[str, str]]
    door: str
    #: The first delete's parameters. A warehouse's purges, so a step taken after the takeover would empty the bucket.
    params: dict[str, str]
    age_its_attempt: SkipValidation[LiteralString]
    obj: str
    #: Installs the wait that holds the first delete at a step after it has marked the row.
    hold: Callable[[pytest.MonkeyPatch, Callable[[], None]], None]
    #: Reads what is there afterwards from the catalog's database and the store.
    stands: Callable[[str, str], object]
    standing: object


#: A key that sorts before every key a warehouse's bucket holds, so a purge one object at a time deletes it first.
_FIRST_TO_GO = "0-first-to-go"

#: Moves a warehouse's delete attempt past its lease, as if its request had died.
_AGE_THE_WAREHOUSES_ATTEMPT: Final = "UPDATE rask.warehouses SET deleting_since = deleting_since - interval '1 hour' WHERE id = 'acme-wh'"


class _Gate(BaseModel):
    """Where a request waits, the first time it gets there, until the test releases it."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    reached: SkipValidation[threading.Event] = Field(default_factory=threading.Event)
    release: SkipValidation[threading.Event] = Field(default_factory=threading.Event)
    taken: SkipValidation[threading.Lock] = Field(default_factory=threading.Lock)

    def wait_once(self) -> None:
        if self.taken.acquire(blocking=False):
            self.reached.set()
            self.release.wait(30)


def _held_at(module: ModuleType, name: str) -> Callable[[pytest.MonkeyPatch, Callable[[], None]], None]:
    """Hold the first delete just before it calls `name` of `module`."""

    def install(monkeypatch: pytest.MonkeyPatch, wait: Callable[[], None]) -> None:
        step = getattr(module, name)

        async def held(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the step's own arguments and answer
            await asyncio.to_thread(wait)
            return await step(*args, **kwargs)

        monkeypatch.setattr(module, name, held)

    return install


def _held_between_purge_batches(monkeypatch: pytest.MonkeyPatch, wait: Callable[[], None]) -> None:
    """Hold the first delete inside its purge, once the first object is deleted."""
    requests = itertools.count()

    def after_the_first() -> None:
        if next(requests):
            wait()

    _held_before_each_delete(monkeypatch, after_the_first)


def _held_before_each_delete(monkeypatch: pytest.MonkeyPatch, wait: Callable[[], None]) -> None:
    """Make a purge delete one object at a time, and call `wait` before it checks its lease for each."""
    monkeypatch.setattr(stored_objects, "DELETE_BATCH", 1)
    purge = warehouses.purge_bucket

    def held(bucket: str, storage_options: StorageOptions, *, before_each_delete: Callable[[], None]) -> int:
        def held_then_asked() -> None:
            wait()
            before_each_delete()

        return purge(bucket, storage_options, before_each_delete=held_then_asked)

    monkeypatch.setattr(warehouses, "purge_bucket", held)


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
    """A second delete is told to retry, and takes over once the first one's lease has run out.

    The first may still be running. It must stop before its next step, or it would empty the bucket of the warehouse made
    since.
    """
    path, body = case.create
    if case.obj.startswith("warehouse:"):
        assert estate.client.post(path, json=body, headers=estate.bearer(ROOT)).status_code == 200
        _store(moto_url).put_object(Bucket=body["bucket"], Key=_FIRST_TO_GO, Body=b"x")
    seeded = {held for held in estate.store.tuples() if held[2] == case.obj}
    gate = _Gate()
    case.hold(monkeypatch, gate.wait_once)
    with ThreadPoolExecutor(max_workers=1) as pool:
        stale = pool.submit(lambda: estate.client.delete(case.door, params=case.params, headers=estate.bearer(ROOT)))
        assert gate.reached.wait(30), "the first delete never reached the step it waits at"
        alone = estate.client.delete(case.door, headers=estate.bearer(ROOT))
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
    # The delete waits before its purge, where its lease is made to run out, and again after the purge's first object, for
    # which it renewed the lease.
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
    """Hold the first delete once its purge has deleted every data file of the namespace index."""

    def once_the_data_is_gone() -> None:
        if not store.list_objects_v2(Bucket=bucket, Prefix="__manifest/data/").get("Contents"):
            wait()

    _held_before_each_delete(monkeypatch, once_the_data_is_gone)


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
        # A replica that read the namespace index before the cascade lists what is gone, and its reads fail.
        pytest.param(_held_with_no_manifest_data, True, id="a-stale-replica-mid-purge"),
        # A replica with no connection opens one on a bucket that is gone, and the open fails.
        pytest.param(_held_with_the_bucket_gone, False, id="a-fresh-replica-after-the-bucket"),
    ],
)
def test_a_delete_meeting_another_deletes_purge_is_told_to_retry(
    estate: GovernedCatalog, moto_url: str, monkeypatch: pytest.MonkeyPatch, hold: Callable[..., None], *, stale_replica: bool
) -> None:
    """The second delete runs on another replica and reads files the first one's purge has deleted.

    That failed read is the race, so it must not be answered as a server error.
    """
    admin = estate.bearer(ROOT)
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    assert estate.client.post("/management/v1/warehouses", json=body, headers=admin).status_code == 200
    assert estate.client.post("/v1/namespace/acme-wh$ns/create", json={}, headers=admin).status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    made = estate.client.post("/v1/table/acme-wh$ns$t/create", content=rows, headers={**admin, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert made.status_code == 200, made.text
    # The replica that served the creates keeps its connection to the warehouse's root. The first delete runs on another.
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
    """Another delete's cascade, or a drop, removes a table after this delete listed it and before it describes it.

    Answered 404, the caller would go on as if the warehouse were gone while the other delete still runs.
    """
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
        # The grant's transaction is ended before it writes, as a lost connection would end it, so it holds no row and the
        # delete runs meanwhile. The grant takes back what it wrote, and its unanswered commit is a 500.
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
    """A grant holds its object's row while it writes the tuple, so the delete waits and then revokes that tuple too."""
    if obj.startswith("warehouse:"):
        body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
        assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    reached, release = threading.Event(), threading.Event()
    write = fga_writes.write_tuples

    async def authorized_then_held(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the write's own arguments and answer
        # The grant is authorized by now, and writes once the test has sent the delete.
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
        # The lost transaction changed nothing and the project is still as the grant read it, so the grant is kept.
        pytest.param(False, True, 200, id="a-grant-on-a-project-that-still-stands"),
        # The project cannot be read, so the grant fails. Another grant stored the tuple while this one waited for the
        # project's row, so the tuple stays.
        pytest.param(True, False, 500, id="a-grant-another-made-first-whose-project-cannot-be-read"),
    ],
)
def test_a_grant_whose_hold_ends_under_it_takes_back_only_what_it_wrote(
    estate: GovernedCatalog, two_connections: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, held_before: bool, read: bool, answered: int
) -> None:
    door, sent = "/management/v1/projects/acme/access/grant", {"user": "dex~erin", "relation": "describer"}
    reached, release = threading.Event(), threading.Event()
    write = fga_writes.write_tuples

    async def held_at_its_write(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the write's own arguments and answer
        reached.set()
        await asyncio.to_thread(release.wait, 30)
        return await write(*args, **kwargs)

    monkeypatch.setattr(fga_writes, "write_tuples", held_at_its_write)
    with psycopg.connect(two_connections.url) as holder, ThreadPoolExecutor(max_workers=1) as pool:
        holder.execute("SELECT 1 FROM rask.projects WHERE id = 'acme' FOR UPDATE")
        granting = pool.submit(lambda: estate.client.post(door, json=sent, headers=estate.bearer(ROOT)))
        until_waiting_on_a_lock(two_connections, 1, unless=granting.done)
        if held_before:
            estate.store.write(("user:dex~erin", "describer", "project:acme"))
        holder.commit()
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
    """The create holds the project's row while it grants the admin, so the delete waits and then takes that grant too."""
    reached, release = threading.Event(), threading.Event()
    seed = object_grants.seed_project_admin

    async def held_at_the_grant(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401 — the seed's own arguments
        # The create waits here, inside its transaction, until the delete has started.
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
    """Hold the `first` request, a purge or acme-wh's create, where it reaches the store.

    moto keeps a deleted bucket's tags, which S3 drops, so a purge here removes them too.
    """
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
    """`True` for a warehouse in use, `False` for one kept deleted, `None` where no row holds the id."""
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
    """A purge frees the bucket for another project, and a create writes its mark on the bucket whatever mark it carries.

    Run together, the create could mark a bucket another project has taken, so one of the two is refused.
    """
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
    """Protected, or declared in git, between the delete's checks and its mark on the row."""
    body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
    if obj.startswith("warehouse:"):
        assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    held = {grant for grant in estate.store.tuples() if grant[2] == obj}
    changed: list[object] = []
    judge = hierarchy.require_not_protected

    def judged_then_changed(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the check's own arguments
        # The delete has read and judged the row. The other change is written now, before the delete marks it.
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
    """A row marked for deletion and then declared in git could be finished neither by a second delete nor by the timer."""
    if doors is warehouse_doors:
        body = {"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"}
        assert estate.client.post("/management/v1/warehouses", json=body, headers=estate.bearer(ROOT)).status_code == 200
    written = getattr(doors, write)
    marked: list[object] = []

    async def marked_then_written(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the write's own arguments
        # The door has read the row. A delete marks it now, before the door writes.
        await asyncio.to_thread(_execute, two_connections.url, mark)
        marked.append(read(two_connections.url))
        await written(*args, **kwargs)

    monkeypatch.setattr(doors, write, marked_then_written)

    refused = estate.client.post(door, json={"protected": True}, headers=estate.bearer(ROOT))

    assert ((refused.status_code, refused.json().get("code")), read(two_connections.url)) == ((409, 14), marked[0]), refused.text


#: A deferred check that refuses the first insert of a warehouse or project at its commit, and no later one. It counts with a
#: sequence, which a rollback does not reset.
_REFUSED_ONCE: tuple[LiteralString, ...] = (
    "CREATE SEQUENCE rask.refusals",
    "CREATE FUNCTION rask.refused_once() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS "
    "$$ BEGIN IF nextval('rask.refusals') = 1 THEN RAISE EXCEPTION 'refused at the commit' USING ERRCODE = 'check_violation'; "
    "END IF; RETURN NULL; END $$",
    # Skips the claim a create files first, which is not yet a warehouse.
    "CREATE CONSTRAINT TRIGGER refused_once AFTER INSERT ON rask.warehouses DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
    " WHEN (NEW.deleted_at IS NULL) EXECUTE FUNCTION rask.refused_once()",
    "CREATE CONSTRAINT TRIGGER refused_once AFTER INSERT ON rask.projects DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION rask.refused_once()",
)


def _nothing_staged(_database: PostgresDatabase) -> None:
    """For a case whose first create fails at its grant."""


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
        pytest.param(
            "/management/v1/projects",
            {"id": "racing"},
            object_grants,
            "seed_project_admin",
            "project:racing",
            _the_first_commit_refused,
            None,
            # The second create waits for the id already and gets it before the first's take-back, which finds its row.
            "advisory",
            (500, 200),
            id="a-project-whose-commit-is-refused",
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
    """A failed create takes back its grants while it holds the id, and none once a row of it stands, so a second create of it
    cannot lose its own."""
    sent = {**body, "bucket": f"lake-{token_hex(4)}"} if "project" in body else body
    if "project" in body:
        # A second create writes its grants only once it holds the claim. It may take that over when the first one's lease
        # has run out, which is at once here.
        monkeypatch.setattr(request_lease, "LEASE", timedelta())
    stage(two_connections)
    seed, take_back = getattr(seeds, seed_name), object_grants.take_back_created
    withdraw = warehouse_doors._withdraw  # noqa: SLF001 — the failed create's withdrawal the stage holds
    second: dict[str, Future[httpx2.Response]] = {}
    reached = threading.Event()
    calls, withdrawals = 0, 0
    failing: asyncio.Task[Any] | None = None

    async def first_waits(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the seed's own arguments and answer
        nonlocal calls, failing
        calls += 1
        written = await seed(*args, **kwargs)
        if calls == 1:
            failing = asyncio.current_task()
            reached.set()
            await asyncio.to_thread(until_waiting_on_a_lock, two_connections, 1)
            if raised is not None:
                raise raised
        return written

    async def after_the_second(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the take-back's own arguments
        # Held until the second create waits on what the first holds, or has answered. If the first let go of the id before
        # taking its grants back, it would find the second's here. What each create revokes before it grants is not held.
        if asyncio.current_task() is failing:
            await asyncio.to_thread(until_waiting_on_a_lock, two_connections, 1, unless=second["create"].done, event=blocked_on)
        await take_back(*args, **kwargs)

    async def withdrawn_after_the_second(database: Database, warehouse_id: str, attempt: str) -> None:
        # The first create's claim is withdrawn only once the second has answered. Withdrawn earlier, the second could find no
        # row and be told to retry, which is another race.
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


@pytest.mark.parametrize(
    ("door", "body", "left", "granted"),
    [
        pytest.param(
            "/management/v1/warehouses",
            {"id": "left-wh", "project": "acme"},
            [("user:dex~mallory", "owner", "warehouse:left-wh"), ("project:mallory", "project", "warehouse:left-wh")],
            {("user:dex~root", "owner", "warehouse:left-wh"), ("project:acme", "project", "warehouse:left-wh")},
            id="a-warehouse",
        ),
        pytest.param(
            "/management/v1/projects",
            {"id": "left"},
            [("user:dex~mallory", "admin", "project:left")],
            {("user:dex~root", "admin", "project:left")},
            id="a-project",
        ),
    ],
)
def test_a_create_revokes_what_a_stopped_create_of_its_id_left_and_a_re_sent_one_revokes_nothing(  # noqa: PLR0913 — the fixtures and the case
    estate: GovernedCatalog,
    monkeypatch: pytest.MonkeyPatch,
    door: str,
    body: dict[str, str],
    left: list[tuple[str, str, str]],
    granted: set[tuple[str, str, str]],
) -> None:
    """Grants left by a create that died before its commit would make their holders owners of the next project's warehouse."""
    sent = {**body, "bucket": f"lake-{token_hex(4)}"} if "project" in body else body
    obj, delete_tuples = left[0][2], fga_writes.delete_tuples
    given_since = ("user:dex~erin", "describer", obj)
    estate.store.write(*left)

    def create() -> tuple[int, set[tuple[str, str, str]]]:
        answer = estate.client.post(door, json=sent, headers=estate.bearer(ROOT))
        return answer.status_code, {held for held in estate.store.tuples() if held[2] == obj}

    async def unanswered(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401 — the revoke's own arguments
        raise fga_writes.RevokeInterruptedError(removed=[])

    monkeypatch.setattr(fga_writes, "delete_tuples", unanswered)
    unrevoked = create()
    monkeypatch.setattr(fga_writes, "delete_tuples", delete_tuples)
    made = create()
    estate.store.write(given_since)
    re_sent = create()

    assert (unrevoked, made, re_sent) == ((503, set(left)), (200, granted), (200, granted | {given_since}))


class _HeldAtTheMark:
    """Logs each store call of a create by name, and holds the first create between its CreateBucket and its mark."""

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
    """A store client that logs the name of each call."""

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
    """The warehouse named by the mark on `bucket`, `None` without a mark."""
    try:
        tag_set = _store(moto_url).get_bucket_tagging(Bucket=bucket)["TagSet"]
    except botocore.exceptions.ClientError:
        return None
    return {tag["Key"]: tag["Value"] for tag in tag_set}.get(warehouses.BUCKET_MARK)


def test_only_the_create_holding_a_warehouses_claim_touches_the_store_and_another_is_told_to_retry(
    estate: GovernedCatalog, monkeypatch: pytest.MonkeyPatch, moto_url: str
) -> None:
    """The same create is sent again while the first is between its CreateBucket and its mark.

    The bucket has no mark then, so the second could not tell it from a stranger's. It is told to retry before any store
    call, and sent again it answers the warehouse the first made.
    """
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
    """The timer withdraws a claim whose lease has run out, though its create may only be slow.

    The bucket that create made carries the warehouse's mark, so the create sent again succeeds.
    """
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
    """File a claim on `warehouse_id` and `bucket` in `acme`, `ago` old, by a create that stopped."""
    since = datetime.now(UTC) - ago
    claim = {"deleted_at": since, "claim_attempt": token_hex(8), "claim_since": since, "managed_by": managed_by}
    seeding.put_warehouse(url, {"id": warehouse_id, "project": "acme", "bucket": bucket, **claim})


def _left_holding(url: str, warehouse_id: str, *, ago: timedelta) -> WarehouseRecord:
    """Seed the warehouse `warehouse_id` in `mallory`, its row held since `ago` by a create that stopped, and answer it."""
    since = datetime.now(UTC) - ago
    seeding.put_warehouse(url, {"id": warehouse_id, "project": "mallory", "bucket": f"lake-{token_hex(4)}", "held_by": token_hex(8), "held_since": since})
    seeded = seeding.read_warehouse(url, warehouse_id)
    assert seeded is not None
    return seeded


def test_a_claim_its_create_left_is_withdrawn_past_the_lease_or_taken_over_and_judged_afresh(
    estate: GovernedCatalog, catalog_database: PostgresDatabase, moto_url: str
) -> None:
    """A create that stopped, as when its pod ended, leaves the id and the bucket claimed, or a warehouse nobody can delete.

    Once its lease has run out, the catalog's timer frees them, or the next create of the warehouse takes them over.
    """
    client, admin = estate.client, estate.bearer(ROOT)
    assert client.portal is not None
    # The stopped create may have made this bucket, but without a mark nothing shows that it did.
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
    """An insert that meets a row takes no lock on it, so the row may be gone before the create reads it."""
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
