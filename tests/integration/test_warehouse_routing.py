"""The first part of a name is its warehouse, so `wh-a$raw$clips` is a table in the bucket of warehouse `wh-a`."""

import logging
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
from catalog.services.owed_lineage import LineageWiring, make_emitter
from catalog.services.owed_publisher import OwedPublisher
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import SCHEMA
from lakehouse.governed.audit import AUDIT_LOGGER
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.warehouse_records import WarehouseRecord
from lakehouse.storage.objectfs import fs_and_base
from tests import served_warehouses
from tests.app_state import app_of
from tests.bus_double import BusDouble
from tests.database_statements import statements_naming
from tests.postgres_server import PostgresDatabase


ARROW_STREAM = {"content-type": ARROW_STREAM_MEDIA_TYPE}


class Routing(BaseModel):
    """The catalog, the root it was started with, and its database."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: TestClient
    estate_root: Path
    database_url: str

    def warehouse(self, warehouse_id: str = "wh-a") -> WarehouseRecord:
        """Make a warehouse of project `acme` with a namespace `raw` in it, without going through the catalog's doors."""
        from catalog.core.config import get_settings

        settings = get_settings()
        served = served_warehouses.serve_warehouse(self.database_url, settings, {"id": warehouse_id, "project": "acme"})
        catalog = served_warehouses.catalog_of(settings, served)
        catalog.create_namespace(CreateNamespaceRequest(id=[warehouse_id, "raw"], properties=with_minted_uuid(None)))
        return served


@pytest.fixture
def routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, catalog_database: PostgresDatabase) -> Iterator[Routing]:
    """A catalog with its own root on disk and its warehouses' buckets on moto. A drop destroys at once."""
    yield from _routing_app(tmp_path, monkeypatch, moto_url, catalog_database)


@pytest.fixture
def routing_recoverable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, catalog_database: PostgresDatabase) -> Iterator[Routing]:
    """`routing`, where a drop can be undone for a week."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    yield from _routing_app(tmp_path, monkeypatch, moto_url, catalog_database)


def _routing_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, catalog_database: PostgresDatabase) -> Iterator[Routing]:
    """Start the catalog. A fixture sets its own environment variables before it calls this."""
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
    """The directories in `root` without Lance's own `__manifest`: one for each table made there."""
    from catalog.core.config import get_settings

    fs, base = fs_and_base(root, get_settings().storage_options())
    names = [Path(info.path).name for info in fs.get_file_info(pafs.FileSelector(base)) if info.type == pafs.FileType.Directory]
    return sorted(name for name in names if not name.startswith("__"))


def _rows(location: str) -> int:
    """The number of rows of the table at `location`."""
    from catalog.core.config import get_settings

    return lance.dataset(location, storage_options=get_settings().storage_options().in_clear()).count_rows()


@pytest.mark.parametrize("make", [pytest.param(_created, id="create"), pytest.param(_declared, id="declare")])
def test_a_table_the_catalog_makes_lives_in_its_warehouse_root_under_its_uuid(routing: Routing, make: Callable[[TestClient], int]) -> None:
    """The directory is the table's uuid and nothing else, so no part of its name reaches the store."""
    warehouse = routing.warehouse()
    assert make(routing.client) == 200

    described = routing.client.post("/v1/table/wh-a$raw$clips/describe", json={})

    assert described.status_code == 200, described.text
    table_uuid = described.json()["properties"][UUID_PROPERTY]
    assert described.json()["location"] == f"{warehouse.root_uri}/{table_uuid}", described.json()
    assert (_directories(warehouse.root_uri), _directories(str(routing.estate_root))) == ([table_uuid], [])


def test_two_warehouses_each_hold_the_same_names_in_their_own_roots(routing: Routing) -> None:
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

    assert _create("t_before") == 200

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

    a = client.post("/management/v1/warehouses/wh-a/activate")
    assert a.status_code == 200 and a.json()["status"] == "active"
    assert _create("t_after") == 200


def test_a_write_a_deactivated_warehouse_refuses_is_not_audited_as_allowed(routing: Routing, caplog: pytest.LogCaptureFixture) -> None:
    client = routing.client
    routing.warehouse()
    created = client.post("/v1/table/wh-a$raw$t/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM)
    assert created.status_code == 200, created.text
    assert client.post("/management/v1/warehouses/wh-a/deactivate").status_code == 200
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    caplog.clear()

    refused = client.post("/v1/table/wh-a$raw$t/delete", json={"predicate": "id = 1"})

    assert refused.status_code == 403, refused.text
    assert "deactivated" in refused.json()["detail"]
    assert [record for record in caplog.records if record.__dict__.get("audit.action") == "write_judge"] == []


def test_an_undropped_namespace_is_rebuilt_in_its_own_warehouse(routing_recoverable: Routing) -> None:
    """Rebuilt in the catalog's own root, a tenant's tables would leave its bucket with no error to tell anybody."""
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
    client = routing.client
    routing.warehouse()
    registered = client.post("/v1/table/wh-a$raw$events/register", json={"location": "medallion/raw"})

    assert registered.status_code == 200, registered.text
    described = client.post("/v1/table/wh-a$raw$events/describe", json={})
    listed = client.get("/v1/namespace/wh-a$raw/table/list")
    assert (described.status_code, listed.json().get("tables")) == (200, ["events"]), (described.text, listed.text)


def test_a_listing_reads_its_warehouse_row_once(routing: Routing) -> None:
    """Once for the request, however many tables it lists. The next request reads it again, so a deactivation counts at once."""
    client = routing.client
    routing.warehouse()
    for name in ("a", "b", "c", "d"):
        assert client.post(f"/v1/table/wh-a$raw${name}/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM).status_code == 200

    with statements_naming(f"{SCHEMA}.warehouses") as reads:
        listed = client.get("/v1/namespace/wh-a$raw/table/list", params={"include_declared": "false"})

    assert (listed.status_code, listed.json()["tables"]) == (200, ["a", "b", "c", "d"]), listed.text
    assert len(reads) == 1, f"the listing read its warehouse's row {len(reads)} times: {[read.statement for read in reads]}"


def test_a_create_names_the_project_of_its_warehouse_at_any_depth_from_the_row_that_routed_it(routing: Routing, monkeypatch: pytest.MonkeyPatch) -> None:
    """The people who watch a project are found through the event's `rask_lance.project` alone."""
    client, state, bus, read_again = routing.client, app_of(routing.client).state, BusDouble(), []

    async def project_of(warehouse_id: str) -> str | None:
        read_again.append(warehouse_id)
        return None

    publisher = OwedPublisher(bus, state.database, timeout_seconds=5.0, lineage_topic="lineage.events.v1")
    wiring = LineageWiring(job_namespace="lance-catalog", dataset_namespace="lance-namespace://localhost/api/catalog", project_resolver=project_of)
    monkeypatch.setattr(state, "lineage_emitter", make_emitter(enabled=True, publisher=publisher, wiring=wiring), raising=False)
    routing.warehouse()
    assert client.post("/v1/namespace/wh-a$raw$deep/create", json={}).status_code == 200

    created = client.post("/v1/table/wh-a$raw$deep$t/create", content=encode_arrow_stream(pa.table({"id": [1]})), headers=ARROW_STREAM)

    assert created.status_code == 200, created.text
    named = [event["run"]["facets"]["rask_lance"].get("project") for event in bus.events]
    assert (named, read_again) == (["acme"], [])


def test_a_name_whose_first_segment_is_no_warehouse_reaches_nothing_the_estate_root_holds(routing: Routing) -> None:
    """The catalog's own root holds a namespace that somebody wrote there past the doors.

    A name that starts with it must not fall back to that root, or the caller reaches everything beneath it.
    """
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
    """Lance's directory backend lists every `<name>.lance` directory in a root as a table, unless told not to.

    The catalog has no row and no grant for such a directory.
    """
    lance.write_dataset(pa.table({"id": pa.array([1], pa.int64())}), str(routing.estate_root / "stray.lance"))

    listed = routing.client.get("/v1/namespace/$/table/list")

    assert (listed.status_code, listed.json()["tables"]) == (200, [])
