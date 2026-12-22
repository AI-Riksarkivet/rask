"""However a create, declare or register ends, no table or namespace is left that nobody holds a grant on.

One with no grant is closed to everybody, its creator included, and its name refuses a retry. So the door writes the grants
first, after recording on the object's row that it has work to finish, and the catalog's timer finishes or undoes what a
killed door left. A kill is a `BaseException`, so that no `except Exception` runs after it, as after a SIGKILL.
"""

import uuid
from collections.abc import Callable, Iterator
from types import ModuleType
from typing import Any

import lance
import psycopg
import pyarrow as pa
import pytest
from fastapi.concurrency import run_in_threadpool
from lance_namespace import DropNamespaceResponse, ErrorCode, ServiceUnavailableError

from catalog.api import events_relay, name_steps, owed_steps
from catalog.api.authz import object_grants
from catalog.api.ticks import Tick
from catalog.api.v1.endpoints import tables
from catalog.core import native, table_objects
from catalog.core.config import get_settings
from catalog.services import table_claims, table_rows
from catalog.services.request_lease import LEASE
from catalog.services.tables import creation, registering, rename
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed import fga_writes
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.table_rows import TableRow
from tests import seeding
from tests.app_state import app_of
from tests.governed_catalog import GovernedCatalog, StoreTuples
from tests.integration.catalog_and_maintenance import TwoServices, audited, catalog_and_maintenance
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors
from tests.integration.stock_commits import commit_first_version
from tests.postgres_server import PostgresDatabase


PROJECT = "acme"
_ROWS = pa.table({"id": pa.array([1, 2], pa.int64())})


class Killed(BaseException):
    """The process ends here. No handler of `Exception` runs after it."""


class _Estate:
    def __init__(self, both: TwoServices, store: StoreTuples, namespace: str) -> None:
        self.catalog = both.catalog
        self.maintenance = both.maintenance
        self.s3 = both.s3
        self.store = store
        self.namespace = namespace

    def tables_granted(self) -> set[str]:
        """Every `table:` object some grant names, on either side."""
        return {name for held in self.store.tuples for name in (held[0], held[2]) if name.startswith("table:")}

    def standing(self, table: str) -> str | None:
        """The OpenFGA object of `table`, or `None` when no such table stands."""
        answer = self.catalog.post(f"/v1/table/{table}/describe", json={})
        return f"table:{answer.json()['properties'][UUID_PROPERTY]}" if answer.status_code == 200 else None


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, openfga_store: Any, dex_issuer: Any) -> Iterator[_Estate]:  # noqa: ANN401 — the root conftest's fixtures
    """Namespace `raw` in the warehouse of project `acme`, made by alice, and maintenance set to repair drift."""
    env = {"MAINTENANCE_DRIFT_REPAIR_ENABLED": "true", "MAINTENANCE_DRIFT_REPAIR_DRY_RUN": "false", "MAINTENANCE_CATALOG_URL": CATALOG_URL}
    with catalog_and_maintenance(moto_url, monkeypatch, env=env, openfga_store=openfga_store, dex_issuer=dex_issuer) as both:
        warehouse = f"granted-{uuid.uuid4().hex[:10]}-wh"
        for path, body in (("/management/v1/projects", {"id": PROJECT}), ("/management/v1/warehouses", {"id": warehouse, "project": PROJECT})):
            answer = both.catalog.post(path, json=body)
            assert answer.status_code == 200, f"{path}: {answer.text}"
        namespace = f"{warehouse}$raw"
        assert both.catalog.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
        assert isinstance(both.store, StoreTuples), "the estate decides on a real OpenFGA store"
        yield _Estate(both, both.store, namespace)


def _create(estate: _Estate, table: str) -> None:
    _created(estate, table)


def _created(estate: _Estate, table: str) -> int:
    return estate.catalog.post(f"/v1/table/{table}/create", content=encode_arrow_stream(_ROWS), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE}).status_code


def _create_kept(estate: _Estate, table: str) -> tuple[int, dict[str, object]]:
    answer = estate.catalog.post(
        f"/v1/table/{table}/create?mode=exist_ok", content=encode_arrow_stream(_ROWS), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )
    return answer.status_code, answer.json()


def _committed_by_a_stock_client(estate: _Estate, table: str) -> int:
    return _stock_commit(estate, table)[0]


def _stock_commit(estate: _Estate, table: str) -> tuple[int, dict[str, object]]:
    answer = commit_first_version(estate.catalog, estate.s3, table, _ROWS)
    return answer.status_code, answer.json()


def _declare(estate: _Estate, table: str) -> None:
    estate.catalog.post(f"/v1/table/{table}/declare", json={})


def _register(estate: _Estate, table: str) -> None:
    """Write a dataset outside the catalog's doors, beside the tables the catalog makes, and register it."""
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
    """Not a kill: the table is declared, no credential can be made for it, and the drop that would undo it fails too."""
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
    """Not a kill: the backend records the table and its answer never arrives."""
    call = native.call

    def _lost(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        answer = call(ns, method, *args, **kwargs)
        if method == "register_table":
            killed.append(method)
            raise ServiceUnavailableError("the store's answer was lost")
        return answer

    monkeypatch.setattr(native, "call", _lost)


def _its_answer_lost_and_unread(monkeypatch: pytest.MonkeyPatch, killed: list[str]) -> None:
    """Not a kill: the backend records the table and its answer never arrives, and no describe is answered until the door
    has failed, so the door cannot find out whether the table stands."""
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

    # The work the kill left has waited longer than a request may run, so the catalog's timer takes it over.
    for owed in seeding.owed_tables(catalog_database.url):
        seeding.age_table_step(catalog_database.url, owed, by=2 * LEASE)
    assert estate.catalog.portal is not None
    estate.catalog.portal.call(owed_steps.tick, Tick(app_of(estate.catalog), get_settings()))
    with catalog_doors(estate.catalog):
        audited(estate.maintenance)

    settled = estate.standing(table)
    assert estate.tables_granted() - before == ({settled} if settled else set())
    # A table that does not stand must leave its name free, or every later create is refused.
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


def _nothing_else(_estate: _Estate) -> None:
    return None


def _its_namespace_goes(estate: _Estate) -> None:
    """Leave what a drop leaves that found the namespace empty just before the table was recorded in it."""
    root = estate.catalog.get(f"/management/v1/warehouses/{estate.namespace.split('$', 1)[0]}").json()["root_uri"]
    index = lance.dataset(f"{root.rstrip('/')}/__manifest", storage_options=get_settings().storage_options().in_clear())
    index.delete(f"object_id = '{estate.namespace}'")


def _its_namespace_is_replaced(estate: _Estate) -> None:
    _its_namespace_goes(estate)
    assert estate.catalog.post(f"/v1/namespace/{estate.namespace}/create", json={}).status_code == 200


def _before_its_step_is_settled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A create's rows are committed by then, and a declare has written none."""

    def _killed(*_args: object, **_kwargs: object) -> None:
        raise Killed

    monkeypatch.setattr(table_claims, "settle_the_create", _killed)


def _its_parent_edge_goes(estate: _Estate) -> None:
    edges = [held for held in estate.store.tuples if held[1] == "parent" and held[2].startswith("table:")]
    assert len(edges) == 1, edges
    estate.store.delete(*edges)


@pytest.mark.parametrize(
    ("door", "kill", "meanwhile", "kept"),
    [
        pytest.param(_register, _before_its_admission, _nothing_else, False, id="register-unadmitted"),
        pytest.param(_register, _once_its_admission_is_recorded, _nothing_else, True, id="register-admitted"),
        pytest.param(_register, _once_its_admission_is_recorded, _its_namespace_goes, False, id="register-admitted-and-its-namespace-dropped"),
        pytest.param(_register, _once_its_admission_is_recorded, _its_namespace_is_replaced, False, id="register-admitted-and-its-namespace-replaced"),
        pytest.param(_register, _once_its_admission_is_recorded, _its_parent_edge_goes, True, id="register-admitted-and-its-parent-edge-gone"),
        pytest.param(_create, _before_its_step_is_settled, _its_namespace_goes, True, id="create-committed-and-its-namespace-dropped"),
        pytest.param(_create, _before_its_step_is_settled, _its_namespace_is_replaced, True, id="create-committed-and-its-namespace-replaced"),
        pytest.param(_declare, _before_its_step_is_settled, _its_namespace_goes, False, id="declare-and-its-namespace-dropped"),
    ],
)
def test_a_table_the_backend_recorded_before_its_door_was_killed_is_kept_only_when_it_may_stand(
    estate: _Estate,
    door: Callable[[_Estate, str], None],
    kill: Callable[[pytest.MonkeyPatch], None],
    meanwhile: Callable[[_Estate], None],
    kept: bool,
    catalog_database: PostgresDatabase,
) -> None:
    """A register killed before its dataset was checked is undone, so a dataset nobody checked never becomes a table.

    One killed before it looked for a drop of its namespace is undone if the namespace is gone, and so is a declare. A
    missing `parent` edge does not show that the table belongs elsewhere. A create that committed its rows is kept
    whatever became of its namespace, since undoing it deletes them.
    """
    table = f"{estate.namespace}$t"
    before = estate.tables_granted()
    with pytest.MonkeyPatch.context() as killing:
        kill(killing)
        door(estate, table)
    owed = seeding.owed_tables(catalog_database.url)
    assert len(owed) == 1, "the kill left no step owed on the table's row"
    meanwhile(estate)
    obj = f"table:{owed[0]}"
    held = estate.store.naming([obj])

    seeding.age_table_step(catalog_database.url, owed[0], by=2 * LEASE)
    assert estate.catalog.portal is not None
    settled = estate.catalog.portal.call(owed_steps.tick, Tick(app_of(estate.catalog), get_settings()))

    standing = estate.standing(table)
    assert (settled.settled, standing is not None, seeding.owed_tables(catalog_database.url)) == (1, kept, [])
    granted = estate.tables_granted() - before
    assert granted == ({standing} if standing else set()), granted
    if kept:
        rows = estate.catalog.post(f"/v1/table/{table}/count_rows", json={})
        assert (standing, estate.store.naming([obj]), rows.text) == (obj, held, str(_ROWS.num_rows)), rows.text


def test_a_create_whose_rows_the_store_does_not_answer_for_is_left_for_the_next_tick(estate: _Estate, catalog_database: PostgresDatabase) -> None:
    """Read as a create that committed nothing, it would be undone with its rows, since its namespace is gone."""
    table = f"{estate.namespace}$t"
    with pytest.MonkeyPatch.context() as killing:
        _before_its_step_is_settled(killing)
        _create(estate, table)
    _its_namespace_goes(estate)

    def _unanswered(*_args: object, **_kwargs: object) -> None:
        raise OSError("the store did not answer the listing")

    with pytest.MonkeyPatch.context() as failing:
        failing.setattr(table_objects, "dataset_fs", _unanswered)
        _settled_by_the_catalog(estate, catalog_database)

    rows = estate.catalog.post(f"/v1/table/{table}/count_rows", json={})
    assert (len(seeding.owed_tables(catalog_database.url)), rows.text) == (1, str(_ROWS.num_rows))


def _drop_the_namespace(estate: _Estate) -> int:
    return estate.catalog.post(f"/v1/namespace/{estate.namespace}/drop", json={}).status_code


def _dropped_once_a_create_it_did_not_see_was_killed(estate: _Estate, table: str, creator: dict[str, str]) -> int:
    """Lance's own look at the namespace is answered as it was before the table was recorded there."""
    with pytest.MonkeyPatch.context() as killing:
        _before_its_step_is_settled(killing)
        estate.catalog.post(f"/v1/table/{table}/create", content=encode_arrow_stream(_ROWS), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE, **creator})
    call = native.call

    def _found_empty(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        if method != "drop_namespace":
            return call(ns, method, *args, **kwargs)
        _its_namespace_goes(estate)
        return DropNamespaceResponse()

    with pytest.MonkeyPatch.context() as dropping:
        dropping.setattr(native, "call", _found_empty)
        return _drop_the_namespace(estate)


def _dropped_while_a_rename_has_neither_name(estate: _Estate, table: str, creator: dict[str, str]) -> int:
    """The namespace is made again afterwards, or the table could be given neither name."""
    origin = f"{estate.namespace}$before"
    made = estate.catalog.post(f"/v1/table/{origin}/create", content=encode_arrow_stream(_ROWS), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE, **creator})
    assert made.status_code == 200, made.text
    register = rename._register_destination
    dropped: list[int] = []

    def _once_it_is_dropped(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the register's own arguments
        dropped.append(_drop_the_namespace(estate))
        register(*args, **kwargs)

    with pytest.MonkeyPatch.context() as renaming:
        renaming.setattr(rename, "_register_destination", _once_it_is_dropped)
        estate.catalog.post(f"/v1/table/{origin}/rename", json={"new_table_name": table.rsplit("$", 1)[1]})
    assert estate.catalog.post(f"/v1/namespace/{estate.namespace}/create", json={}).status_code == 200
    return dropped[0]


@pytest.mark.parametrize(
    "dropped",
    [
        pytest.param(_dropped_once_a_create_it_did_not_see_was_killed, id="created"),
        pytest.param(_dropped_while_a_rename_has_neither_name, id="renamed-within-it"),
    ],
)
def test_a_table_a_drop_of_its_namespace_did_not_remove_stays_its_creators(
    estate: _Estate,
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    dropped: Callable[[_Estate, str, dict[str, str]], int],
    catalog_database: PostgresDatabase,
) -> None:
    """The namespace's `child` edge still names the table, though the drop did not remove it."""
    table = f"{estate.namespace}$t"
    namespace = estate.catalog.post(f"/v1/namespace/{estate.namespace}/describe", json={}).json()["properties"][UUID_PROPERTY]
    estate.store.write((f"user:{GovernedCatalog.IDP}~bob", "creator", f"namespace:{namespace}"))
    creator = {"Authorization": f"Bearer {dex_issuer.mint('bob', connector=GovernedCatalog.CONNECTOR, audience='lance-catalog')}"}

    answered = dropped(estate, table, creator)
    _settled_by_the_catalog(estate, catalog_database)

    rows = estate.catalog.post(f"/v1/table/{table}/count_rows", json={}, headers=creator)
    ended = estate.catalog.post(f"/v1/table/{table}/drop", json={}, headers=creator)
    assert (answered, rows.text, ended.status_code) == (200, str(_ROWS.num_rows), 200)


def test_an_admitted_register_a_second_tick_meets_while_the_first_judges_it_is_completed(
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    """The timers of two replicas run at once. The first takes the work over, and the second finds none."""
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
    """Age the work doors left unfinished past the time a request may run, then run the catalog's timer once."""
    for owed in seeding.owed_tables(database.url):
        seeding.age_table_step(database.url, owed, by=2 * LEASE)
    assert estate.catalog.portal is not None
    estate.catalog.portal.call(owed_steps.tick, Tick(app_of(estate.catalog), get_settings()))


def test_a_deregister_killed_once_the_backend_detached_it_leaves_nothing_granted_once_the_catalog_settles_it(
    estate: _Estate, catalog_database: PostgresDatabase
) -> None:
    """The catalog's timer finishes it alone, without maintenance's drift repair."""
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
    """The first write failed and undoing the create stopped halfway. The catalog's timer finishes undoing it and never
    keeps the empty table."""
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


@pytest.mark.parametrize("retry", [pytest.param(_create_kept, id="by-a-create"), pytest.param(_stock_commit, id="by-a-stock-clients-commit")])
def test_a_write_arriving_while_a_creates_rollback_drops_the_name_is_refused(
    estate: _Estate, catalog_database: PostgresDatabase, retry: Callable[[_Estate, str], tuple[int, dict[str, object]]]
) -> None:
    """The table's name is about to be dropped. Rows accepted now would be reported as stored and then lost with it."""
    table = f"{estate.namespace}$t"
    call = native.call
    retried: list[tuple[int, object]] = []

    def _refused(*_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401 — the write's own arguments and dataset
        raise ServiceUnavailableError("the store did not answer the write")

    def _retried_before_the_drop(ns: Any, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the backend's own request and answer
        if method == "drop_table" and not retried:
            with pytest.MonkeyPatch.context() as writing:
                writing.setattr(creation, "_write_blob", write)
                status, body = retry(estate, table)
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
    """A slow request undoes its create after the catalog's timer took it over. The timer keeps the table, so the request
    must not drop its name."""
    table = f"{estate.namespace}$t"

    def _killed(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401 — `settle_the_create`'s own arguments
        raise Killed

    with pytest.MonkeyPatch.context() as killing:
        killing.setattr(table_claims, "settle_the_create", _killed)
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
    # Both answer the table the retry wrote. The first try finds it written and keeps it, as ExistOk asks.
    assert [first, *retried] == [(200, retried[0][1])] * 2
    assert retried[0][1]["version"] == 1
    assert standing is not None, f"{table} does not stand after both creates answered it kept or made"
    assert {relation for _, relation, obj in estate.store.naming([standing])[standing] if obj == standing} == {"owner", "parent"}
    assert estate.catalog.post(f"/v1/table/{table}/count_rows", json={}).json() == _ROWS.num_rows


@pytest.mark.parametrize(
    ("module", "step", "write"),
    [
        pytest.param(tables, "_vend_on_spec_door", _created, id="its-vend"),
        pytest.param(object_grants, "require_no_drop_above", _created, id="its-parents-check"),
        pytest.param(tables, "_vend_on_spec_door", _committed_by_a_stock_client, id="its-vend-once-a-stock-client-committed"),
    ],
)
def test_a_declaration_that_fails_once_another_request_wrote_the_table_leaves_its_rows(
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, module: ModuleType, step: str, write: Callable[[_Estate, str], int]
) -> None:
    """The other caller was told its rows are stored, so the failed declare must not take the table back."""
    table = f"{estate.namespace}$t"
    unbroken = getattr(module, step)
    written: list[int] = []

    async def _failing_once_it_is_written(*_args: object, **_kwargs: object) -> None:
        monkeypatch.setattr(module, step, unbroken)
        written.append(await run_in_threadpool(write, estate, table))
        raise ServiceUnavailableError("the step did not answer")

    monkeypatch.setattr(module, step, _failing_once_it_is_written)
    failed = estate.catalog.post(f"/v1/table/{table}/declare", json={})

    counted = estate.catalog.post(f"/v1/table/{table}/count_rows", json={})
    assert (failed.status_code, written, counted.status_code, counted.text) == (503, [200], 200, str(_ROWS.num_rows))
    standing = estate.standing(table)
    assert standing is not None
    # Its owner, its parent edge and its namespace's child edge naming it.
    assert len(estate.store.naming([standing]).get(standing, set())) == 3


def _as_its_write_runs(monkeypatch: pytest.MonkeyPatch, commit: Callable[[], None]) -> None:
    def _refused(*_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401 — the write's own arguments and dataset
        commit()
        raise ServiceUnavailableError("the store did not answer the write")

    monkeypatch.setattr(creation, "_write_blob", _refused)


def _before_it_takes_the_step(monkeypatch: pytest.MonkeyPatch, commit: Callable[[], None]) -> None:
    _as_its_write_runs(monkeypatch, lambda: None)
    take = table_claims.take_declared

    def _taken(*args: Any, **kwargs: Any) -> table_claims.Marked:  # noqa: ANN401 — the takeover's own arguments
        commit()
        return take(*args, **kwargs)

    monkeypatch.setattr(creation.table_claims, "take_declared", _taken)


@pytest.mark.parametrize(
    ("declared", "meets"),
    [
        pytest.param(False, _as_its_write_runs, id="on-the-table-it-declared"),
        pytest.param(True, _before_it_takes_the_step, id="on-a-table-declared-before-it"),
    ],
)
def test_a_create_that_fails_once_a_stock_client_committed_leaves_its_rows(
    estate: _Estate, monkeypatch: pytest.MonkeyPatch, declared: bool, meets: Callable[[pytest.MonkeyPatch, Callable[[], None]], None]
) -> None:
    """A failed first write drops the table only while no other request has committed to it."""
    table = f"{estate.namespace}$t"
    if declared:
        _declare(estate, table)
    committed: list[int] = []

    meets(monkeypatch, lambda: committed.append(_committed_by_a_stock_client(estate, table)))
    failed = _created(estate, table)

    counted = estate.catalog.post(f"/v1/table/{table}/count_rows", json={})
    assert (failed, committed, counted.status_code, counted.text) == (503, [200], 200, str(_ROWS.num_rows))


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
    """Killed at its backend write, the door leaves grants on a uuid no namespace has, through which nobody reaches
    anything. The parent's `child` edge comes last, so none is left."""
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
    """The namespace stands though its door failed, so its creator and the project's admin must still reach it. The
    catalog's relay later adds the `child` edge the door never wrote. Control events are off here, so it announces nothing."""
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
