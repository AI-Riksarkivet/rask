"""[[LH-588]], [[LH-585]] A table's grants, and a namespace's, are written before it, so neither stands without them.

Every ``table`` relation resolves through a direct tuple or ``from parent``, so a table holding no tuple denies every
principal, its creator included. Create, declare and register therefore write the table's grants (its owner, and its
``parent`` and ``child`` edges, keyed by the uuid the door mints) before the backend write that records the table, and a
process killed between the two leaves either the table with its grants or the grants alone. The door owes its step on the
table's row before either write, so a kill leaves it owed: once the step has outlived the lease a request runs for, the
catalog's timer completes a table its name names at the row's location and otherwise revokes the grants and ends the row.

ONE ESTATE ON MOTO, TWO SERVICES (`catalog_and_maintenance`): the real catalog app as alice, deciding on a real OpenFGA
store of the test's own that holds what its doors write, and the real maintenance audit with drift repair armed, asking
the catalog's own grant doors for the census and the revokes. A kill is a
``BaseException`` raised where the process stops, so no ``except Exception`` compensation in the door runs after it, as none
runs after a SIGKILL: at the door's grant (its OpenFGA write) or at its backend write (the ``register_table`` call that
records the table's row). The app's middleware answers it 500, which no caller reads. A door that fails once the table
stands, and whose undo of the table fails too, keeps the table's grants with it.

A create sent again while its first try is still running (a client's retry after a read timeout) meets the table the first try declared and writes it; the first try's own write then finds the table written,
and leaves it, with its grants, to stand.

A namespace is granted the same way ([[LH-585]]): every ``namespace`` relation resolves through a direct tuple or ``from
parent`` too, so one standing with no tuple is invisible to its creator and its project's admin alike, and its name
refuses every retry.
"""

import uuid
from collections.abc import Callable, Iterator
from typing import Any

import lance
import psycopg
import pyarrow as pa
import pytest
from fastapi.concurrency import run_in_threadpool
from fastapi.testclient import TestClient
from lance_namespace import ErrorCode, ServiceUnavailableError

from catalog.api import events_relay, name_steps, owed_steps
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import get_settings
from catalog.services import table_claims, table_rows
from catalog.services.request_lease import LEASE
from catalog.services.tables import creation, registering
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed import fga_writes
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.table_rows import TableRow
from tests import seeding
from tests.app_state import app_of
from tests.governed_catalog import StoreTuples
from tests.integration.catalog_and_maintenance import audited, catalog_and_maintenance
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors
from tests.postgres_server import PostgresDatabase


PROJECT = "acme"
_ROWS = pa.table({"id": pa.array([1, 2], pa.int64())})


class Killed(BaseException):
    """The process ends here: nothing after it runs, no handler of ``Exception`` included."""


class _Estate:
    def __init__(self, catalog: TestClient, maintenance: TestClient, store: StoreTuples, namespace: str) -> None:
        self.catalog = catalog
        self.maintenance = maintenance
        self.store = store
        self.namespace = namespace

    def tables_granted(self) -> set[str]:
        """Every ``table:`` object some tuple names, as its user or as its object."""
        return {name for held in self.store.tuples for name in (held[0], held[2]) if name.startswith("table:")}

    def standing(self, table: str) -> str | None:
        """The object ``table`` is governed as while it stands, else ``None``."""
        answer = self.catalog.post(f"/v1/table/{table}/describe", json={})
        return f"table:{answer.json()['properties'][UUID_PROPERTY]}" if answer.status_code == 200 else None


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, openfga_store: Any, dex_issuer: Any) -> Iterator[_Estate]:  # noqa: ANN401 — the root conftest's fixtures
    """Namespace ``raw`` in project ``acme``'s warehouse, made by alice, and maintenance with drift repair armed."""
    env = {"MAINTENANCE_DRIFT_REPAIR_ENABLED": "true", "MAINTENANCE_DRIFT_REPAIR_DRY_RUN": "false", "MAINTENANCE_CATALOG_URL": CATALOG_URL}
    with catalog_and_maintenance(moto_url, monkeypatch, env=env, openfga_store=openfga_store, dex_issuer=dex_issuer) as both:
        warehouse = f"lh588-{uuid.uuid4().hex[:10]}-wh"
        for path, body in (("/management/v1/projects", {"id": PROJECT}), ("/management/v1/warehouses", {"id": warehouse, "project": PROJECT})):
            answer = both.catalog.post(path, json=body)
            assert answer.status_code == 200, f"{path}: {answer.text}"
        namespace = f"{warehouse}$raw"
        assert both.catalog.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
        assert isinstance(both.store, StoreTuples), "the estate decides on a real OpenFGA store"
        yield _Estate(both.catalog, both.maintenance, both.store, namespace)


def _create(estate: _Estate, table: str) -> None:
    _created(estate, table)


def _created(estate: _Estate, table: str) -> int:
    return estate.catalog.post(f"/v1/table/{table}/create", content=encode_arrow_stream(_ROWS), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE}).status_code


def _declare(estate: _Estate, table: str) -> None:
    estate.catalog.post(f"/v1/table/{table}/declare", json={})


def _register(estate: _Estate, table: str) -> None:
    """Register bytes a pipeline wrote outside the catalog's doors, beside the tables the catalog makes."""
    warehouse = table.split("$", 1)[0]
    root = estate.catalog.get(f"/management/v1/warehouses/{warehouse}").json()["root_uri"]
    relative = f"outside-{uuid.uuid4().hex[:8]}"
    options = get_settings().storage_options().in_clear()
    lance.write_dataset(_ROWS, f"{root.rstrip('/')}/{relative}", storage_options=options, data_storage_version="2.2", enable_stable_row_ids=True)
    estate.catalog.post(f"/v1/table/{table}/register", json={"location": relative})


def _at_the_grant(monkeypatch: pytest.MonkeyPatch, killed: list[str]) -> None:
    async def _killed(*_args: object, **_kwargs: object) -> None:
        killed.append("grant")
        raise Killed

    monkeypatch.setattr(fga_writes, "grant_on_create", _killed)


def _at_the_backend_write(monkeypatch: pytest.MonkeyPatch, killed: list[str]) -> None:
    call = native.call

    def _killed(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        if method == "register_table":
            killed.append(method)
            raise Killed
        return call(ns, method, *args, **kwargs)

    monkeypatch.setattr(native, "call", _killed)


def _a_vend_and_its_undo_failing(monkeypatch: pytest.MonkeyPatch, killed: list[str]) -> None:
    """Not a kill: the declaration's credential fails after the backend recorded it, and so does the drop that would undo
    it, so the declared table stands and its door answers the vend's failure."""
    from catalog.api.v1.endpoints import tables

    call = native.call

    async def _no_credential(*_args: object, **_kwargs: object) -> None:
        killed.append("vend")
        raise ServiceUnavailableError("the store's STS did not answer")

    def _no_drop(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        if method == "drop_table":
            raise ServiceUnavailableError("the store did not answer the drop")
        return call(ns, method, *args, **kwargs)

    monkeypatch.setattr(tables, "_vend_on_spec_door", _no_credential)
    monkeypatch.setattr(native, "call", _no_drop)


def _its_answer_lost(monkeypatch: pytest.MonkeyPatch, killed: list[str]) -> None:
    """Not a kill: the backend records the table and its answer never arrives, so the door cannot tell that it landed."""
    call = native.call

    def _lost(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        answer = call(ns, method, *args, **kwargs)
        if method == "register_table":
            killed.append(method)
            raise ServiceUnavailableError("the store's answer was lost")
        return answer

    monkeypatch.setattr(native, "call", _lost)


def _its_answer_lost_and_unread(monkeypatch: pytest.MonkeyPatch, killed: list[str]) -> None:
    """Not a kill: the backend records the table, its answer is lost, and ``__manifest`` answers no describe until the
    door has failed, so the door cannot tell whether the name landed."""
    call = native.call
    unread = False

    def _lost(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        nonlocal unread
        if unread and method == "describe_table":
            raise ServiceUnavailableError("the store did not answer the describe")
        answer = call(ns, method, *args, **kwargs)
        if method == "register_table":
            killed.append(method)
            unread = True
            raise ServiceUnavailableError("the store's answer was lost")
        return answer

    monkeypatch.setattr(native, "call", _lost)


@pytest.mark.parametrize(
    ("door", "kill"),
    [
        *(
            pytest.param(door, kill, id=f"{door.__name__.strip('_')}-{kill.__name__.strip('_').replace('_', '-')}")
            for door in (_create, _declare, _register)
            for kill in (_at_the_grant, _at_the_backend_write, _its_answer_lost)
        ),
        pytest.param(_declare, _a_vend_and_its_undo_failing, id="declare-whose-vend-and-undo-fail"),
        *(pytest.param(door, _its_answer_lost_and_unread, id=f"{door.__name__.strip('_')}-its-answer-lost-and-unread") for door in (_create, _declare)),
    ],
)
def test_a_door_killed_between_its_two_writes_leaves_no_table_without_its_grants(
    estate: _Estate,
    monkeypatch: pytest.MonkeyPatch,
    door: Callable[[_Estate, str], None],
    kill: Callable[[pytest.MonkeyPatch, list[str]], None],
    catalog_database: PostgresDatabase,
) -> None:
    table = f"{estate.namespace}$t"
    before = estate.tables_granted()
    killed: list[str] = []
    with pytest.MonkeyPatch.context() as killing:
        kill(killing, killed)
        door(estate, table)
    assert len(killed) == 1, killed
    standing = estate.standing(table)
    # Its owner, its parent edge and its namespace's child edge naming it.
    assert standing is None or len(estate.store.naming([standing]).get(standing, set())) == 3, f"{table} stands holding {estate.store.naming([standing])}"

    # Every step the kill left owed has outlived its lease, and the catalog's timer settles it.
    for owed in seeding.owed_tables(catalog_database.url):
        seeding.age_table_step(catalog_database.url, owed, by=2 * LEASE)
    assert estate.catalog.portal is not None
    estate.catalog.portal.call(owed_steps.tick, Tick(app_of(estate.catalog), get_settings()))
    with catalog_doors(estate.catalog):
        audited(estate.maintenance)

    settled = estate.standing(table)
    assert estate.tables_granted() - before == ({settled} if settled else set())
    # A table that does not stand leaves its name free: a name left in `__manifest` with no row refuses every create.
    assert settled is not None or _created(estate, table) == 200, f"{table} does not stand and its name is not free"


def _before_its_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _killed(*_args: object, **_kwargs: object) -> None:
        raise Killed

    monkeypatch.setattr(registering, "admit_the_registration", _killed)


def _once_its_admission_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    record = registering.record_the_admission

    async def _killed(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the record's own arguments
        await record(*args, **kwargs)
        raise Killed

    monkeypatch.setattr(registering, "record_the_admission", _killed)


@pytest.mark.parametrize(
    ("kill", "kept"), [pytest.param(_before_its_admission, False, id="unadmitted"), pytest.param(_once_its_admission_is_recorded, True, id="admitted")]
)
def test_a_register_killed_once_the_backend_recorded_it_is_completed_only_when_admitted(
    estate: _Estate, kill: Callable[[pytest.MonkeyPatch], None], kept: bool, catalog_database: PostgresDatabase
) -> None:
    """A registration the backend recorded, whose process ended before its dataset was judged, is undone by the catalog's
    timer: the name no longer resolves and nothing of it stays granted, so a dataset nobody admitted is never governed.
    One that ended once its admission was recorded is completed: it stands with its owner and both parent edges."""
    table = f"{estate.namespace}$t"
    before = estate.tables_granted()
    with pytest.MonkeyPatch.context() as killing:
        kill(killing)
        _register(estate, table)
    owed = seeding.owed_tables(catalog_database.url)
    assert len(owed) == 1, "the kill left no registration owed on the table's row"

    seeding.age_table_step(catalog_database.url, owed[0], by=2 * LEASE)
    assert estate.catalog.portal is not None
    settled = estate.catalog.portal.call(owed_steps.tick, Tick(app_of(estate.catalog), get_settings()))

    standing = estate.standing(table)
    assert (settled.settled, standing is not None, seeding.owed_tables(catalog_database.url)) == (1, kept, [])
    granted = estate.tables_granted() - before
    assert granted == ({standing} if standing else set()), granted
    assert standing is None or len(estate.store.naming([standing]).get(standing, set())) == 3, estate.store.naming([standing])


def test_an_admitted_register_a_second_tick_meets_while_the_first_judges_it_is_completed(
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    """Two replicas' ticks overlap on a registration its door left owed once its admission was recorded: the first took
    the step for a lease of its own, so the second finds nothing to settle and the first completes it."""
    table = f"{estate.namespace}$t"
    with pytest.MonkeyPatch.context() as killing:
        _once_its_admission_is_recorded(killing)
        _register(estate, table)
    resolves = name_steps._resolves_here
    overlapped: list[int] = []

    async def _a_second_tick_meanwhile(settling: Any, segments: list[str], row: TableRow) -> bool:  # noqa: ANN401 — the tick's own settling
        if not overlapped:
            overlapped.append(-1)
            overlapped[0] = (await name_steps.tick(Tick(settling.request.app, settling.settings), lease=LEASE)).settled
        return await resolves(settling, segments, row)

    monkeypatch.setattr(name_steps, "_resolves_here", _a_second_tick_meanwhile)
    _settled_by_the_catalog(estate, catalog_database)

    standing = estate.standing(table)
    held = estate.store.naming([standing]).get(standing, set()) if standing else set()
    # Its owner, its parent edge and its namespace's child edge naming it.
    assert (overlapped, len(held), seeding.owed_tables(catalog_database.url)) == ([0], 3, []), held


def _settled_by_the_catalog(estate: _Estate, database: PostgresDatabase) -> None:
    """Every step left owed has outlived its lease, and the catalog's timer settles it."""
    for owed in seeding.owed_tables(database.url):
        seeding.age_table_step(database.url, owed, by=2 * LEASE)
    assert estate.catalog.portal is not None
    estate.catalog.portal.call(owed_steps.tick, Tick(app_of(estate.catalog), get_settings()))


def test_a_deregister_killed_once_the_backend_detached_it_leaves_nothing_granted_once_the_catalog_settles_it(
    estate: _Estate, catalog_database: PostgresDatabase
) -> None:
    """The catalog's timer ends a deregister as its door would have: the table's grants revoked with its row, without
    the audit's drift repair."""
    table = f"{estate.namespace}$t"
    before = estate.tables_granted()
    _create(estate, table)
    call = native.call

    def _killed(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        answer = call(ns, method, *args, **kwargs)
        if method == "deregister_table":
            raise Killed
        return answer

    with pytest.MonkeyPatch.context() as killing:
        killing.setattr(native, "call", _killed)
        estate.catalog.post(f"/v1/table/{table}/deregister", json={})
    _settled_by_the_catalog(estate, catalog_database)

    assert (estate.standing(table), seeding.owed_tables(catalog_database.url), estate.tables_granted() - before) == (None, [], set())


def _its_drop_failing(monkeypatch: pytest.MonkeyPatch) -> None:
    call = native.call

    def _no_drop(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        if method == "drop_table":
            raise ServiceUnavailableError("the store did not answer the drop")
        return call(ns, method, *args, **kwargs)

    monkeypatch.setattr(native, "call", _no_drop)


def _killed_before_it_ends_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def _killed(*_args: Any, **_kwargs: Any) -> bool:  # noqa: ANN401 — `table_claims.end`'s own arguments
        raise Killed

    monkeypatch.setattr(creation.table_claims, "end", _killed)


@pytest.mark.parametrize(
    "stopped", [pytest.param(_its_drop_failing, id="its-drop-failing"), pytest.param(_killed_before_it_ends_the_row, id="killed-before-it-ends-the-row")]
)
def test_a_create_whose_rollback_stopped_is_undone_whole_by_the_catalog(
    estate: _Estate, stopped: Callable[[pytest.MonkeyPatch], None], catalog_database: PostgresDatabase
) -> None:
    """A first write that failed, whose rollback stopped before it dropped the name or before it ended the row, leaves a
    withdrawn create: the catalog's timer undoes it whole, the name dropped where it still resolves, the base record the
    write claimed forgotten and the grants taken back, never keeping the declared table."""
    table = f"{estate.namespace}$t"
    before = estate.tables_granted()

    def _refused(*_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401 — the write's own arguments and dataset
        raise ServiceUnavailableError("the store did not answer the write")

    with pytest.MonkeyPatch.context() as stopping:
        stopping.setattr(creation, "_write_blob", _refused)
        stopped(stopping)
        _create(estate, table)
    recorded = seeding.base_record_locations(catalog_database.url)
    _settled_by_the_catalog(estate, catalog_database)

    assert len(recorded) == 1, f"the create claimed no base record: {recorded}"
    left = (estate.standing(table), seeding.owed_tables(catalog_database.url), seeding.base_record_locations(catalog_database.url))
    assert (*left, estate.tables_granted() - before) == (None, [], [], set())


def test_a_create_retried_while_its_rollback_drops_the_name_is_refused(estate: _Estate, catalog_database: PostgresDatabase) -> None:
    """The first try's write failed and its rollback is dropping the declared name when the retry arrives: the retry is
    answered 409, never written into a table whose name is going, so no row stands that no name resolves to."""
    table = f"{estate.namespace}$t"
    call = native.call
    retried: list[tuple[int, object]] = []

    def _refused(*_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401 — the write's own arguments and dataset
        raise ServiceUnavailableError("the store did not answer the write")

    def _retried_before_the_drop(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        if method == "drop_table" and not retried:
            with pytest.MonkeyPatch.context() as writing:
                writing.setattr(creation, "_write_blob", write)
                status, body = _create_kept(estate, table)
                retried.append((status, body.get("code")))
        return call(ns, method, *args, **kwargs)

    write = creation._write_blob
    with pytest.MonkeyPatch.context() as failing:
        failing.setattr(creation, "_write_blob", _refused)
        failing.setattr(native, "call", _retried_before_the_drop)
        _create(estate, table)
    _settled_by_the_catalog(estate, catalog_database)

    assert (retried, estate.standing(table), seeding.owed_tables(catalog_database.url)) == ([(409, ErrorCode.CONCURRENT_MODIFICATION.value)], None, [])


def test_a_create_its_request_withdraws_while_the_catalog_settles_it_stays_the_catalogs(
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    """A request still running past its lease withdraws its create while the catalog's timer is judging it: the timer
    took the step over first, so the withdrawal does not land and the request drops no name the catalog keeps."""
    table = f"{estate.namespace}$t"

    def _killed(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401 — `settle_the_create`'s own arguments
        raise Killed

    with pytest.MonkeyPatch.context() as killing:
        killing.setattr(creation, "settle_the_create", _killed)
        _declare(estate, table)
    left_owed, resolves = table_rows.left_owed, name_steps._resolves_here
    read: list[TableRow] = []
    landed: list[bool] = []

    async def _read(*args: Any, **kwargs: Any) -> list[TableRow]:  # noqa: ANN401 — `left_owed`'s own arguments
        read.extend(await left_owed(*args, **kwargs))
        return read

    async def _withdrawn_meanwhile(settling: Any, segments: list[str], row: TableRow) -> bool:  # noqa: ANN401 — the tick's own settling
        answer = await resolves(settling, segments, row)
        marked = table_claims.Marked(row=read[0], step="create", by=str(read[0].owed_by))
        landed.append(await run_in_threadpool(table_claims.withdraw, settling.database, marked))
        return answer

    monkeypatch.setattr(table_rows, "left_owed", _read)
    monkeypatch.setattr(name_steps, "_resolves_here", _withdrawn_meanwhile)
    _settled_by_the_catalog(estate, catalog_database)

    assert (landed, estate.standing(table) is not None, seeding.owed_tables(catalog_database.url)) == ([False], True, [])


def _create_kept(estate: _Estate, table: str) -> tuple[int, dict[str, object]]:
    answer = estate.catalog.post(
        f"/v1/table/{table}/create?mode=exist_ok", content=encode_arrow_stream(_ROWS), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )
    return answer.status_code, answer.json()


def test_a_create_retried_while_its_first_try_is_running_leaves_a_table_its_namespace_reaches(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    table = f"{estate.namespace}$retried"
    write = creation._write_blob
    retried: list[tuple[int, dict[str, object]]] = []

    def _retried_before_the_first_write(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the write's own arguments and dataset
        monkeypatch.setattr(creation, "_write_blob", write)
        retried.append(_create_kept(estate, table))
        return write(*args, **kwargs)

    monkeypatch.setattr(creation, "_write_blob", _retried_before_the_first_write)
    first = _create_kept(estate, table)

    standing = estate.standing(table)
    # Both answer the one table the retry wrote: the first try keeps it, as ExistOk asks.
    assert [first, *retried] == [(200, retried[0][1])] * 2
    assert retried[0][1]["version"] == 1
    assert standing is not None, f"{table} does not stand after both creates answered it kept or made"
    assert {relation for _, relation, obj in estate.store.naming([standing])[standing] if obj == standing} == {"owner", "parent"}
    assert estate.catalog.post(f"/v1/table/{table}/count_rows", json={}).json() == _ROWS.num_rows


def _at_the_namespace_grant(monkeypatch: pytest.MonkeyPatch, killed: list[str]) -> None:
    async def _killed(*_args: object, **_kwargs: object) -> None:
        killed.append("grant")
        raise Killed

    monkeypatch.setattr(fga_writes, "grant_before_arrival", _killed)


def _at_the_namespace_write(monkeypatch: pytest.MonkeyPatch, killed: list[str]) -> None:
    call = native.call

    def _killed(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        if method == "create_namespace":
            killed.append(method)
            raise Killed
        return call(ns, method, *args, **kwargs)

    monkeypatch.setattr(native, "call", _killed)


@pytest.mark.parametrize("kill", [pytest.param(_at_the_namespace_grant, id="at-the-grant"), pytest.param(_at_the_namespace_write, id="at-the-backend-write")])
def test_a_namespace_create_killed_between_its_two_writes_leaves_no_namespace_without_its_grants(
    estate: _Estate, kill: Callable[[pytest.MonkeyPatch, list[str]], None]
) -> None:
    """Killed at its grant, the door has written nothing. Killed at its backend write, it leaves the owner and the
    ``parent`` edge of a uuid no namespace holds, and no ``child`` edge: nothing that names another object's side, so
    nothing anyone holds a relation through."""
    namespace = f"{estate.namespace}$cleaned"
    before = set(estate.store.tuples)
    killed: list[str] = []
    with pytest.MonkeyPatch.context() as killing:
        kill(killing, killed)
        estate.catalog.post(f"/v1/namespace/{namespace}/create", json={})
    assert len(killed) == 1, killed

    left = set(estate.store.tuples) - before

    assert [held for held in left if held[1] == "child"] == [], f"the dead create names a child of a standing object: {left}"
    created = estate.catalog.post(f"/v1/namespace/{namespace}/create", json={})
    assert created.status_code == 200, f"{namespace} stands and no tuple names it, or its name is not free: {created.text}"
    standing = f"namespace:{created.json()['properties'][UUID_PROPERTY]}"
    assert left.isdisjoint(estate.store.naming([standing]).get(standing, set())), "the namespace created since holds the dead create's grants"
    # Its owner, its parent edge and its parent's child edge naming it.
    assert len(estate.store.naming([standing]).get(standing, set())) == 3, estate.store.naming([standing])


def test_a_namespace_whose_create_answer_was_lost_is_ended_by_the_catalog(estate: _Estate, catalog_database: PostgresDatabase) -> None:
    """The backend records the namespace and its answer never arrives: the door fails, and the namespace it cannot
    disown keeps its owner and its ``parent`` edge, so its creator and its project's admin reach it. Once the request's
    lease has passed, the catalog's relay of events owed finds the namespace standing under the uuid the door minted and
    names it its parent's child, the edge the door never reached. This estate announces no control event, so the filing
    the relay judges is one the lane's switch does not decide, and it is deleted once judged, published by nobody."""
    namespace = f"{estate.namespace}$cleaned"
    call = native.call

    def _answer_lost(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        answer = call(ns, method, *args, **kwargs)
        if method == "create_namespace":
            raise ServiceUnavailableError("the store's answer was lost")
        return answer

    with pytest.MonkeyPatch.context() as losing:
        losing.setattr(native, "call", _answer_lost)
        failed = estate.catalog.post(f"/v1/namespace/{namespace}/create", json={})
    assert failed.status_code == 503, failed.text
    described = estate.catalog.post(f"/v1/namespace/{namespace}/describe", json={})
    assert described.status_code == 200, described.text
    standing = f"namespace:{described.json()['properties'][UUID_PROPERTY]}"
    left = {held[1] for held in estate.store.naming([standing]).get(standing, set())}

    with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
        superuser.execute("UPDATE rask.events_owed SET owed_at = owed_at - %s WHERE state = 'intended'", (2 * LEASE,))
        assert estate.catalog.portal is not None
        estate.catalog.portal.call(events_relay.tick, Tick(app_of(estate.catalog), get_settings()))
        rows = superuser.execute("SELECT count(*) FROM rask.events_owed").fetchone()

    ended = {held[1] for held in estate.store.naming([standing]).get(standing, set())}
    assert (left, ended, rows) == ({"owner", "parent"}, {"owner", "parent", "child"}, (0,))
