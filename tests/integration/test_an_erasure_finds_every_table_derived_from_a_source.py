"""Erasing somebody from a table is not done while a table written from it may still hold them.

The catalog finds those tables from the inputs each write declares, and keeps the erasure open until each has an
obligation of its own, because the source's predicate cannot judge another table's columns. An input is recorded before
the commit, so a door that stops after its commit hides nothing.
"""

import json
import shutil
import threading
import uuid
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
import lance
import lance_namespace
import psycopg
import pyarrow as pa
import pytest
from lance_namespace import ServiceUnavailableError

from catalog.services.owed_lineage import LineageWiring, make_emitter
from catalog.services.owed_publisher import Delivery, OwedPublisher
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.naming import UUID_PROPERTY
from tests.app_state import app_of
from tests.bus_double import BusDouble
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.governed_catalog import GovernedCatalog
from tests.integration.live_catalog import catalog_bus, catalog_tick, live_catalog
from tests.postgres_server import PostgresDatabase


_ARROW: Final = {"Content-Type": ARROW_STREAM_MEDIA_TYPE}
_RAW, _CLEANED = "lance_catalog$db$raw", "lance_catalog$db$cleaned"

#: A subject no table holds a row of (`_rows` writes ids 0 to 2), so only derived tables can keep an erasure open.
_GONE: Final = "id = 99"


def _rows() -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(range(3), pa.int64())}))


def _run(label: str, *inputs: str) -> dict[str, str]:
    """The headers that name a write's run, its UUID derived from `label`, and its `inputs`, each read at version 1."""
    named = [{"table": name.split("$"), "version": 1} for name in inputs]
    run = {"x-rask-run-id": str(uuid.uuid5(uuid.NAMESPACE_URL, label)), "x-rask-job-namespace": "pipelines", "x-rask-job": "daily"}
    return {**_ARROW, **run, **({"x-rask-inputs": json.dumps(named)} if named else {})}


@pytest.fixture
def bus() -> BusDouble:
    """The bus the catalog publishes on. Nothing consumes it."""
    return BusDouble()


@pytest.fixture
def catalog(governed_catalog: GovernedCatalog, bus: BusDouble, monkeypatch: pytest.MonkeyPatch) -> Iterator[GovernedCatalog]:
    """The catalog with authorization on, announcing its writes on `bus`. alice owns namespace `lance_catalog$db`."""
    state = app_of(governed_catalog.client).state
    publisher = OwedPublisher(bus, state.database, timeout_seconds=5.0, lineage_topic="lineage.events.v1")
    wiring = LineageWiring(job_namespace="lance-catalog", dataset_namespace="lance-namespace://localhost/api/catalog")
    monkeypatch.setattr(state, "lineage_emitter", make_emitter(enabled=True, publisher=publisher, wiring=wiring), raising=False)
    monkeypatch.setattr(state, "owed_publisher", publisher, raising=False)
    assert governed_catalog.create_in_the_estate("alice", "db").status_code == 200
    yield governed_catalog


def _create(catalog: GovernedCatalog, table: str, headers: dict[str, str] | None = None) -> None:
    catalog.ok(f"/v1/table/{table}/create", "alice", content=_rows(), headers=headers or _ARROW)


def _obligation(catalog: GovernedCatalog, table: str, *, follows: str | None = None) -> str:
    """Record, as alice, an erasure obligation on `table`, following `follows`, and return its id."""
    recorded = catalog.client.post(
        f"/management/v1/table/{table}/erasure", json={"predicate": _GONE, **({"follows": follows} if follows else {})}, headers=catalog.bearer("alice")
    )
    assert recorded.status_code == 202, recorded.text
    return str(recorded.json()["obligation_id"])


def _verify(catalog: GovernedCatalog, table: str, obligation: str) -> dict[str, Any]:
    verified = catalog.client.post(f"/management/v1/table/{table}/erasure/{obligation}/verify", json={"predicate": _GONE}, headers=catalog.bearer("alice"))
    assert verified.status_code == 200, verified.text
    return dict(verified.json())


def _derived(verified: dict[str, Any]) -> list[tuple[str, str]]:
    return [(surface["surface"], surface["outcome"]) for surface in verified["report"]["surfaces"] if surface["surface"].startswith("derived")]


def _open(verified: dict[str, Any]) -> tuple[list[str], str]:
    return [surface["surface"] for surface in verified["obligation"]["open_surfaces"]], verified["obligation"]["state"]


type _Served = Callable[[httpx.Client, str], None]

_ACME_RAW, _ACME_CLEANED, _ACME_SERVED = "lance_catalog$acme$raw", "lance_catalog$acme$cleaned", "lance_catalog$acme$served"


def _recorded(catalog: httpx.Client, table: str, *, follows: str | None = None) -> str:
    """Record an erasure obligation on `table`, following `follows`, and return its id."""
    recorded = catalog.post(f"/management/v1/table/{table}/erasure", json={"predicate": _GONE, **({"follows": follows} if follows else {})})
    assert recorded.status_code == 202, recorded.text
    return str(recorded.json()["obligation_id"])


def _served_holds_none(catalog: httpx.Client, cleaned: str) -> None:
    """Nobody has recorded an obligation on `served`."""


def _served_follows_cleaned(catalog: httpx.Client, cleaned: str) -> None:
    """The obligation on `served` follows the one on `cleaned`, which follows the one on `raw`."""
    _recorded(catalog, _ACME_SERVED, follows=cleaned)


def _served_is_dropped(catalog: httpx.Client, cleaned: str) -> None:
    """`served` is dropped. Its bytes wait for the purge and may still hold the subject."""
    assert catalog.post(f"/v1/table/{_ACME_SERVED}/drop", json={}).status_code == 200


def _served_is_dropped_and_purged(catalog: httpx.Client, cleaned: str) -> None:
    """`served` is dropped and purged, so nothing of it is left to hold the subject.

    The purge's steps are taken here, since a catalog on a directory gives maintenance no credentials to run it.
    """
    described = catalog.post(f"/v1/table/{_ACME_SERVED}/describe", json={}).json()
    _served_is_dropped(catalog, cleaned)
    table_uuid = described["properties"][UUID_PROPERTY]
    door = f"/management/v1/trash/table/{table_uuid}"
    assert catalog.post(f"{door}/release").status_code == 200
    shutil.rmtree(urlsplit(str(described["location"])).path)
    purged = CatalogControlEvent(action="table_purged", object_type="table", object_id=f"table:{table_uuid}")
    assert catalog.request("DELETE", door, json={"event": purged.model_dump(mode="json")}).status_code == 200


def _served_is_deregistered(catalog: httpx.Client, cleaned: str) -> None:
    """`served` is deregistered. Its bytes stay, and no obligation can be recorded on it."""
    assert catalog.post(f"/v1/table/{_ACME_SERVED}/deregister", json={}).status_code == 200


@pytest.mark.parametrize(
    ("arrange", "served", "state"),
    [
        pytest.param(_served_holds_none, "failed", "open", id="a-derived-table-no-obligation-follows"),
        pytest.param(_served_follows_cleaned, "followed", "released", id="an-obligation-following-through-a-chain"),
        pytest.param(_served_is_dropped, "held", "open", id="a-derived-table-dropped-whose-bytes-await-the-purge"),
        pytest.param(_served_is_dropped_and_purged, "gone", "released", id="a-derived-table-dropped-and-purged"),
        pytest.param(_served_is_deregistered, "held", "open", id="a-derived-table-deregistered-with-its-bytes"),
    ],
)
def test_an_erasure_is_held_until_every_table_derived_from_its_source_has_an_obligation_following_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arrange: _Served, served: str, state: str
) -> None:
    """`raw` feeds `cleaned`, which feeds `served`. `other` has another source and is never named.

    Authorization is off, since a dropped or deregistered table has no grant left through which to see it.
    """
    catalog_bus(monkeypatch)
    with live_catalog(tmp_path / "catalog", monkeypatch) as catalog_url, httpx.Client(base_url=catalog_url, timeout=60) as catalog:
        assert catalog.post("/v1/namespace/lance_catalog$acme/create", json={}).status_code == 200
        for table, headers in (
            (_ACME_RAW, _ARROW),
            (_ACME_CLEANED, _run("cleaned-1", _ACME_RAW)),
            (_ACME_SERVED, _run("served-1", _ACME_CLEANED)),
            ("lance_catalog$acme$elsewhere", _ARROW),
            ("lance_catalog$acme$other", _run("other-1", "lance_catalog$acme$elsewhere")),
        ):
            created = catalog.post(f"/v1/table/{table}/create", content=_rows(), headers=headers)
            assert created.status_code == 200, created.text
        uuid_of = {name: catalog.post(f"/v1/table/{name}/describe", json={}).json()["properties"][UUID_PROPERTY] for name in (_ACME_CLEANED, _ACME_SERVED)}
        source = _recorded(catalog, _ACME_RAW)
        arrange(catalog, _recorded(catalog, _ACME_CLEANED, follows=source))

        verified = catalog.post(f"/management/v1/table/{_ACME_RAW}/erasure/{source}/verify", json={"predicate": _GONE})

    assert verified.status_code == 200, verified.text
    assert _derived(verified.json()) == [(f"derived:{uuid_of[_ACME_CLEANED]}", "followed"), (f"derived:{uuid_of[_ACME_SERVED]}", served)]
    assert _open(verified.json()) == ([f"derived:{uuid_of[_ACME_SERVED]}"] if state == "open" else [], state)


def _cleaned_created(catalog: httpx.Client, url: str) -> None:
    created = catalog.post("/v1/table/lance_catalog$acme$cleaned/create", content=_rows(), headers=_run("cleaned-1", "lance_catalog$acme$raw"))
    assert created.status_code == 200, created.text


def _cleaned_inserted(catalog: httpx.Client, url: str) -> None:
    assert catalog.post("/v1/table/lance_catalog$acme$cleaned/create", content=_rows(), headers=_ARROW).status_code == 200
    inserted = catalog.post("/v1/table/lance_catalog$acme$cleaned/insert", content=_rows(), headers=_run("cleaned-1", "lance_catalog$acme$raw"))
    assert inserted.status_code == 200, inserted.text


def _cleaned_merged(catalog: httpx.Client, url: str) -> None:
    assert catalog.post("/v1/table/lance_catalog$acme$cleaned/create", content=_rows(), headers=_ARROW).status_code == 200
    merged = catalog.post(
        "/v1/table/lance_catalog$acme$cleaned/merge_insert",
        params={"on": "id", "when_matched_update_all": "true", "when_not_matched_insert_all": "true"},
        content=_rows(),
        headers=_run("cleaned-1", "lance_catalog$acme$raw"),
    )
    assert merged.status_code == 200, merged.text


def _cleaned_appended_by_a_stock_client(catalog: httpx.Client, url: str) -> None:
    """Append with stock pylance through the catalog, naming the run in the transaction's properties."""
    assert catalog.post("/v1/table/lance_catalog$acme$cleaned/create", content=_rows(), headers=_ARROW).status_code == 200
    lance.write_dataset(
        pa.table({"id": pa.array([7], pa.int64())}),
        namespace_client=lance_namespace.connect("rest", {"uri": url}),
        table_id=["lance_catalog", "acme", "cleaned"],
        mode="append",
        transaction_properties={
            "rask.run_id": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07",
            "rask.job_namespace": "pipelines",
            "rask.job": "daily",
            "rask.inputs": json.dumps([{"table": ["lance_catalog", "acme", "raw"], "version": 1}]),
        },
    )


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(_cleaned_created, id="create"),
        pytest.param(_cleaned_inserted, id="insert"),
        pytest.param(_cleaned_merged, id="merge-insert"),
        pytest.param(_cleaned_appended_by_a_stock_client, id="version-create"),
    ],
)
def test_a_table_written_from_the_source_while_nothing_else_runs_holds_the_erasure_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: Callable[[httpx.Client, str], None]
) -> None:
    """Nothing reads the bus, so only what the write itself declared can name `cleaned`."""
    catalog_bus(monkeypatch)
    with live_catalog(tmp_path / "catalog", monkeypatch) as catalog_url, httpx.Client(base_url=catalog_url, timeout=60) as catalog:
        assert catalog.post("/v1/namespace/lance_catalog$acme/create", json={}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$acme$raw/create", content=_rows(), headers=_ARROW).status_code == 200
        write(catalog, catalog_url)
        cleaned = catalog.post("/v1/table/lance_catalog$acme$cleaned/describe", json={}).json()["properties"][UUID_PROPERTY]
        recorded = catalog.post("/management/v1/table/lance_catalog$acme$raw/erasure", json={"predicate": _GONE})
        assert recorded.status_code == 202, recorded.text

        verified = catalog.post(f"/management/v1/table/lance_catalog$acme$raw/erasure/{recorded.json()['obligation_id']}/verify", json={"predicate": _GONE})

    assert verified.status_code == 200, verified.text
    assert _derived(verified.json()) == [(f"derived:{cleaned}", "failed")]
    assert _open(verified.json()) == ([f"derived:{cleaned}"], "open")
    assert "A write that declared no inputs derives from nothing" in verified.json()["report"]["derived_scope"]


@contextmanager
def _doors_stop_after_their_commits(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """While the block runs, each door stops after its commit, before it records the commit's announcement and links."""

    async def stopped(self: OwedPublisher, *args: object) -> Delivery:
        return Delivery(owing=False)

    with monkeypatch.context() as stopping:
        stopping.setattr(OwedPublisher, "owe", stopped)
        yield


def test_a_table_whose_door_stopped_after_its_commit_holds_the_erasure(catalog: GovernedCatalog, monkeypatch: pytest.MonkeyPatch) -> None:
    """No link from `raw` to `cleaned` was recorded. The inputs the door wrote down before its commit still name it."""
    _create(catalog, _RAW)
    with _doors_stop_after_their_commits(monkeypatch):
        _create(catalog, _CLEANED, _run("cleaned-1", _RAW))
    cleaned = catalog.uuid("table", _CLEANED, "alice")

    verified = _verify(catalog, _RAW, _obligation(catalog, _RAW))

    assert (_derived(verified), _open(verified)) == ([(f"derived:{cleaned}", "failed")], ([f"derived:{cleaned}"], "open"))


@pytest.fixture
def two_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two connections in the catalog's pool, for two requests at once. Ask for it before the catalog."""
    monkeypatch.setenv("RASK_DATABASE_POOL_SIZE", "2")


class _Counter:
    """Stands in for a counter and keeps what each `add` counted."""

    def __init__(self) -> None:
        self.added: list[int] = []

    def add(self, amount: int, attributes: Mapping[str, str] | None = None, context: object = None) -> None:
        self.added.append(amount)


@pytest.fixture
def late_derived_counter(monkeypatch: pytest.MonkeyPatch) -> _Counter:
    """The counter `catalog.erasure.late_derived`. Ask for it before the catalog, whose start counts 0 on it."""
    from catalog.api import commit_reconcile

    counted = _Counter()
    monkeypatch.setattr(commit_reconcile, "_late_derived", counted)
    return counted


def test_a_table_declared_before_the_release_and_found_after_it_is_listed_late(
    two_connections: None, late_derived_counter: _Counter, catalog: GovernedCatalog, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`cleaned` declares `raw` as its input while the erasure is verified, too late to be seen, and the erasure is released.
    The reconcile timer then lists `cleaned` on it, once, and raises the alert's counter.

    `after` is written once the subject is gone from `raw`, so it is never listed. A lock on the database keeps the
    declaration waiting until the verification has answered.
    """
    from catalog import main
    from catalog.api import commit_reconcile
    from catalog.api.ticks import Tick
    from catalog.core.config import get_settings

    _create(catalog, _RAW)
    _create(catalog, _CLEANED)
    source = _obligation(catalog, _RAW)
    written: list[tuple[int, str]] = []

    def _insert() -> None:
        answer = catalog.client.post(f"/v1/table/{_CLEANED}/insert", content=_rows(), headers={**catalog.bearer("alice"), **_run("cleaned-1", _RAW)})
        written.append((answer.status_code, answer.text))

    with _doors_stop_after_their_commits(monkeypatch):
        with psycopg.connect(catalog_database.url) as holder:
            holder.execute("LOCK TABLE rask.provenance_declared IN SHARE MODE")
            insert = threading.Thread(target=_insert)
            insert.start()
            until_waiting_on_a_lock(catalog_database, 1)
            released = _verify(catalog, _RAW, source)
        insert.join(timeout=60)
        assert released["obligation"]["state"] == "released", released
        assert [status for status, _ in written] == [200], written
        _create(catalog, "lance_catalog$db$after", _run("after-1", _RAW))
    portal = catalog.client.portal
    assert portal is not None

    ticks = [portal.call(commit_reconcile.tick, Tick(main.app, get_settings())).late_derived for _ in range(2)]
    listed = catalog.client.get("/management/v1/erasures", headers=catalog.bearer("alice")).json()["obligations"]

    # The catalog counts 0 when it starts, since the alert needs a series to see an increase in.
    assert (ticks, late_derived_counter.added) == ([1, 0], [0, 1])
    assert [(entry["obligation_id"], entry["late_derived"]) for entry in listed] == [(source, [catalog.uuid("table", _CLEANED, "alice")])]


def _aged_declarations(database_url: str) -> None:
    """Make every declaration older than a door's lease and the grace together."""
    with psycopg.connect(database_url, autocommit=True) as superuser:
        superuser.execute("UPDATE rask.provenance_declared SET declared_at = declared_at - %s", (timedelta(hours=1),))


def test_a_commit_that_failed_after_declaring_confirms_no_link_and_holds_the_erasure_through_every_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    """The lineage doors name no link for a commit that failed. The declaration is kept for good, because a commit that
    failed cannot always be told from one that landed with its answer lost."""
    from catalog.api import commit_reconcile

    catalog_bus(monkeypatch)
    env = {"LANCE_COMMIT_RECONCILE_GRACE_SECONDS": "0", "LANCE_COMMIT_RECONCILE_PERIOD_SECONDS": "86400"}
    with (
        live_catalog(tmp_path / "catalog", monkeypatch, **env) as catalog_url,
        httpx.Client(base_url=catalog_url, timeout=60) as catalog,
    ):
        assert catalog.post("/v1/namespace/lance_catalog$acme/create", json={}).status_code == 200
        for table in ("raw", "cleaned"):
            assert catalog.post(f"/v1/table/lance_catalog$acme${table}/create", content=_rows(), headers=_ARROW).status_code == 200
        cleaned = catalog.post("/v1/table/lance_catalog$acme$cleaned/describe", json={}).json()["properties"][UUID_PROPERTY]

        def failed(*args: object, **kwargs: object) -> None:
            raise ServiceUnavailableError("the store did not answer the commit")

        with monkeypatch.context() as failing:
            failing.setattr(lance.LanceDataset, "insert", failed)
            refused = catalog.post("/v1/table/lance_catalog$acme$cleaned/insert", content=_rows(), headers=_run("append", "lance_catalog$acme$raw"))
        assert refused.status_code == 503, refused.text
        _aged_declarations(catalog_database.url)
        ticks = [catalog_tick(catalog_url, commit_reconcile.tick) for _ in range(2)]
        walked = catalog_tick(catalog_url, commit_reconcile.walk)
        upstream = catalog.get("/management/v1/table/lance_catalog$acme$cleaned/upstream").json()
        downstream = catalog.get("/management/v1/table/lance_catalog$acme$raw/downstream").json()
        recorded = catalog.post("/management/v1/table/lance_catalog$acme$raw/erasure", json={"predicate": _GONE})
        assert recorded.status_code == 202, recorded.text

        verified = catalog.post(f"/management/v1/table/lance_catalog$acme$raw/erasure/{recorded.json()['obligation_id']}/verify", json={"predicate": _GONE})

    assert [(tick.skipped, tick.unreadable) for tick in [*ticks, walked]] == [(False, 0)] * 3
    assert (upstream["tables"], upstream["links"], downstream["tables"]) == ([], [], [])
    assert (_derived(verified.json()), _open(verified.json())) == ([(f"derived:{cleaned}", "failed")], ([f"derived:{cleaned}"], "open"))
