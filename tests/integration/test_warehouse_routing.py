"""The routing a request's first segment decides ([[LH-593]], ADR 0206): a real app, real directory catalogs, the resolver
not overridden.

A warehouse is the first segment of every identifier, so ``wh-a$raw$clips`` is served from warehouse ``wh-a``'s own root,
its bucket's, and its own directory catalog there; the estate's own root is a directory of the test's. The control-plane
doors (create, list, get) are ``test_warehouses.py``'s.
"""

from collections.abc import Callable, Iterator
from pathlib import Path

import lance
import pyarrow as pa
import pyarrow.fs as pafs
import pytest
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest, connect
from pydantic import BaseModel, ConfigDict

from catalog.core.identifiers import with_minted_uuid
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import SCHEMA
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.warehouse_records import WarehouseRecord
from lakehouse.storage.objectfs import fs_and_base
from tests import served_warehouses
from tests.database_statements import statements_naming
from tests.postgres_server import PostgresDatabase


ARROW_STREAM = {"content-type": ARROW_STREAM_MEDIA_TYPE}


class Routing(BaseModel):
    """The real app, the estate's own root, and the catalog's database a warehouse's row is put in."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: TestClient
    estate_root: Path
    database_url: str

    def warehouse(self, warehouse_id: str = "wh-a") -> WarehouseRecord:
        """Warehouse ``warehouse_id`` of acme as its create door provisions one, holding a namespace ``raw`` as
        CreateNamespace makes one."""
        from catalog.core.config import get_settings

        settings = get_settings()
        served = served_warehouses.serve_warehouse(self.database_url, settings, {"id": warehouse_id, "project": "acme"})
        catalog = served_warehouses.catalog_of(settings, served)
        catalog.create_namespace(CreateNamespaceRequest(id=[warehouse_id, "raw"], properties=with_minted_uuid(None)))
        return served


@pytest.fixture
def routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, catalog_database: PostgresDatabase) -> Iterator[Routing]:
    """A real app over a real estate root and a local control root, its warehouses' buckets on a moto server."""
    yield from _routing_app(tmp_path, monkeypatch, moto_url, catalog_database)


@pytest.fixture
def routing_recoverable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, catalog_database: PostgresDatabase) -> Iterator[Routing]:
    """`routing` with a GRACE PERIOD, so a cascade DETACHES instead of destroying (#96)."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    yield from _routing_app(tmp_path, monkeypatch, moto_url, catalog_database)


def _routing_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, catalog_database: PostgresDatabase) -> Iterator[Routing]:
    """The fixtures' body, shared so a variant sets its own environment before the one app build."""
    estate_root, registry = tmp_path / "default", tmp_path / "registry"
    for directory in (estate_root, registry):
        directory.mkdir()
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(estate_root),
        "LANCE_CONTROL_ROOT": f"file://{registry}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "x",
        "LANCE_S3_SECRET_ACCESS_KEY": "x",
    }.items():
        monkeypatch.setenv(key, value)

    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        yield Routing(client=client, estate_root=estate_root, database_url=catalog_database.url)
    get_settings.cache_clear()


def _created(client: TestClient) -> int:
    return client.post("/v1/table/wh-a$raw$clips/create", content=encode_arrow_stream(pa.table({"id": [1, 2, 3]})), headers=ARROW_STREAM).status_code


def _declared(client: TestClient) -> int:
    return client.post("/v1/table/wh-a$raw$clips/declare", json={}).status_code


def _directories(root: str) -> list[str]:
    """The directories ``root`` holds beside its ``__manifest``: one per table the catalog laid out there."""
    from catalog.core.config import get_settings

    fs, base = fs_and_base(root, get_settings().storage_options())
    names = [Path(info.path).name for info in fs.get_file_info(pafs.FileSelector(base)) if info.type == pafs.FileType.Directory]
    return sorted(name for name in names if not name.startswith("__"))


def _rows(location: str) -> int:
    """The rows the table at ``location`` holds, opened on the catalog's own store options."""
    from catalog.core.config import get_settings

    return lance.dataset(location, storage_options=get_settings().storage_options().in_clear()).count_rows()


@pytest.mark.parametrize("make", [pytest.param(_created, id="create"), pytest.param(_declared, id="declare")])
def test_a_table_the_catalog_makes_lives_in_its_warehouse_root_under_its_uuid(routing: Routing, make: Callable[[TestClient], int]) -> None:
    """[[LH-520]] A table the catalog creates or declares lives at ``<warehouse root>/<table uuid>`` (ADR 0173 §5).

    Through the real resolver, which routes the identifier's first segment to that warehouse's root and never to the
    estate's own. The directory is the uuid the table's describe answers and nothing else: no part of the table's name
    reaches the store.
    """
    warehouse = routing.warehouse()
    assert make(routing.client) == 200

    described = routing.client.post("/v1/table/wh-a$raw$clips/describe", json={})

    assert described.status_code == 200, described.text
    table_uuid = described.json()["properties"][UUID_PROPERTY]
    assert described.json()["location"] == f"{warehouse.root_uri}/{table_uuid}", described.json()
    assert (_directories(warehouse.root_uri), _directories(str(routing.estate_root))) == ([table_uuid], [])


def test_two_warehouses_each_hold_the_same_names_in_their_own_roots(routing: Routing) -> None:
    """[[LH-593]] A name belongs to its warehouse: ``wh-a$raw$t`` and ``wh-b$raw$t`` are two tables in two roots."""
    roots = {warehouse_id: routing.warehouse(warehouse_id).root_uri for warehouse_id in ("wh-a", "wh-b")}
    for warehouse_id, rows in (("wh-a", [1]), ("wh-b", [1, 2])):
        made = routing.client.post(f"/v1/table/{warehouse_id}$raw$t/create", content=encode_arrow_stream(pa.table({"id": rows})), headers=ARROW_STREAM)
        assert made.status_code == 200, made.text

    described = {warehouse_id: routing.client.post(f"/v1/table/{warehouse_id}$raw$t/describe", json={}).json() for warehouse_id in roots}

    held = {warehouse_id: (answer["location"].rsplit("/", 1)[0], _rows(answer["location"])) for warehouse_id, answer in described.items()}
    assert held == {"wh-a": (roots["wh-a"], 1), "wh-b": (roots["wh-b"], 2)}


def test_deactivate_quarantines_then_activate_restores(routing: Routing) -> None:
    client = routing.client
    routing.warehouse()

    def _create(name: str) -> int:
        return client.post(
            f"/v1/table/wh-a$raw${name}/create?mode=overwrite",
            content=encode_arrow_stream(pa.table({"id": [1]})),
            headers=ARROW_STREAM,
        ).status_code

    # Active → a create routes and succeeds.
    assert _create("t_before") == 200

    # Deactivate → the resolver quarantines EVERY op under the warehouse (403), so no new table lands.
    d = client.post("/management/v1/warehouses/wh-a/deactivate")
    assert d.status_code == 200, d.text
    assert d.json()["status"] == "deactivated"
    blocked = client.post(
        "/v1/table/wh-a$raw$t_during/create?mode=overwrite",
        content=encode_arrow_stream(pa.table({"id": [1]})),
        headers=ARROW_STREAM,
    )
    assert blocked.status_code == 403, blocked.text
    assert "deactivated" in blocked.text.lower()

    # Activate → routing is restored; a create succeeds again (status is read live).
    a = client.post("/management/v1/warehouses/wh-a/activate")
    assert a.status_code == 200 and a.json()["status"] == "active"
    assert _create("t_after") == 200


def test_an_undropped_namespace_is_rebuilt_in_its_own_warehouse(routing_recoverable: Routing) -> None:
    """A recoverable cascade's undrop rebuilds the subtree in the warehouse its name routes to, never in the estate's
    own root: rebuilding there would be a tenant-isolation break with no error, so it is asserted physically."""
    client = routing_recoverable.client
    warehouse = routing_recoverable.warehouse()
    created = client.post("/v1/table/wh-a$raw$clips/create?mode=overwrite", content=encode_arrow_stream(pa.table({"id": [1, 2, 3]})), headers=ARROW_STREAM)
    assert created.status_code == 200, created.text
    dropped = client.post("/v1/namespace/wh-a$raw/drop", json={"behavior": "cascade"})
    assert dropped.status_code == 200, dropped.text

    recovered = client.post("/management/v1/namespace/wh-a$raw/undrop", json={})

    assert recovered.status_code == 200, recovered.text
    described = client.post("/v1/table/wh-a$raw$clips/describe", json={})
    assert described.status_code == 200, described.text
    location = described.json()["location"]
    held = (location.startswith(f"{warehouse.root_uri}/"), _directories(str(routing_recoverable.estate_root)), _rows(location))
    assert held == (True, [], 3), location


def test_a_table_registered_in_a_warehouse_is_then_described(routing: Routing) -> None:
    """[[LH-463]] `RegisterTable` answers for the table it registered: describe and list find it afterwards."""
    client = routing.client
    routing.warehouse()
    registered = client.post("/v1/table/wh-a$raw$events/register", json={"location": "medallion/raw"})

    assert registered.status_code == 200, registered.text
    described = client.post("/v1/table/wh-a$raw$events/describe", json={})
    listed = client.get("/v1/namespace/wh-a$raw/table/list")
    assert (described.status_code, listed.json().get("tables")) == (200, ["events"]), (described.text, listed.text)


def test_a_listing_reads_its_warehouse_row_once(routing: Routing) -> None:
    """[[LH-576]] E10h: a request resolves its warehouse once, so a listing judging each of its tables through that
    warehouse reads the warehouse's row once, where it read it once per listed table. Counted at the database driver; the
    row is still read on every request, so a deactivation is in force from the next one."""
    client = routing.client
    routing.warehouse()
    for name in ("a", "b", "c", "d"):
        assert client.post(f"/v1/table/wh-a$raw${name}/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM).status_code == 200

    with statements_naming(f"{SCHEMA}.warehouses") as reads:
        listed = client.get("/v1/namespace/wh-a$raw/table/list", params={"include_declared": "false"})

    assert (listed.status_code, listed.json()["tables"]) == (200, ["a", "b", "c", "d"]), listed.text
    assert len(reads) == 1, f"the listing read its warehouse's row {len(reads)} times: {[read.statement for read in reads]}"


def test_a_name_whose_first_segment_is_no_warehouse_reaches_nothing_the_estate_root_holds(routing: Routing) -> None:
    """A first segment naming no warehouse is served from no catalog at all. The estate's own root may hold a row under
    that segment (a namespace made before names began with a warehouse, or planted past the doors), and a name routed
    there would reach it and every table beneath it."""
    estate = connect("dir", {"root": str(routing.estate_root)})
    estate.create_namespace(CreateNamespaceRequest(id=["stray"], properties=with_minted_uuid(None)))
    estate.create_namespace(CreateNamespaceRequest(id=["stray", "sales"], properties=with_minted_uuid(None)))

    answers = (
        routing.client.post("/v1/namespace/stray$sales/describe", json={}),
        routing.client.get("/v1/namespace/stray/list"),
        routing.client.post("/v1/table/stray$sales$t/declare", json={}),
    )

    assert [(answer.status_code, answer.json()["code"]) for answer in answers] == [(404, 1), (404, 1), (404, 1)], [a.text for a in answers]


def test_a_dataset_directory_no_row_names_is_no_table(routing: Routing) -> None:
    """A table is a row of its root's catalog. The `dir` backend also reads any `<name>.lance` directory at a root as a
    table of the root namespace unless told not to (`lance_docs/ns_catalog/namespace/supported-catalogs/lance-dir.md`
    § ListTables, compatibility mode; measured on pylance 13.0.0, 2026-11-17), which would have the root listing name
    bytes the catalog holds no record, claim or grant for ([[LH-295]])."""
    lance.write_dataset(pa.table({"id": pa.array([1], pa.int64())}), str(routing.estate_root / "stray.lance"))

    listed = routing.client.get("/v1/namespace/$/table/list")

    assert (listed.status_code, listed.json()["tables"]) == (200, [])
