"""After a rename or a register, a live table may stand at the location of a dropped one, under another name.

The purge and a destroying drop both delete a location, so they must ask what lies there and not only for the name.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pyarrow as pa
import pytest
import respx
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest, CreateTableRequest, DeregisterTableRequest, DescribeTableRequest, RegisterTableRequest, connect
from pydantic import SecretStr
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import PostgresDatabase

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.events.control_emit import NoopControlEmitter
from maintenance.core.config import MaintenanceSettings
from maintenance.services.purge import purge_expired_trash
from maintenance.services.reconcile import CATEGORIES, ReconcileReport
from tests import seeding


CATALOG = "http://catalog.test"


def test_an_expired_record_whose_bytes_another_id_resolves_to_is_refused(
    tmp_path: Path, opened_maintenance_pool: OpenedPool, catalog_database: PostgresDatabase
) -> None:
    data = tmp_path / "data"
    control_root = f"file://{tmp_path / 'control'}"
    ns = connect("dir", {"root": str(data)})
    ns.create_namespace(CreateNamespaceRequest(id=["lance_catalog"]))
    ns.create_namespace(CreateNamespaceRequest(id=["lance_catalog", "team"]))
    ns.create_table(CreateTableRequest(id=["lance_catalog", "team", "orders"]), encode_arrow_stream(pa.table({"a": [1, 2, 3]})))
    location = str(ns.describe_table(DescribeTableRequest(id=["lance_catalog", "team", "orders"])).location)
    ns.deregister_table(DeregisterTableRequest(id=["lance_catalog", "team", "orders"]))
    dropped_at = datetime.now(UTC) - timedelta(days=30)
    # Released, since the purge acts on no other record.
    seeding.put_trash(
        catalog_database.url,
        str(uuid4()),
        name="lance_catalog$team$orders",
        location=location,
        dropped_at=dropped_at,
        deadline=dropped_at + timedelta(days=7),
        released_at=datetime.now(UTC) - timedelta(days=1),
    )
    ns.register_table(RegisterTableRequest(id=["lance_catalog", "team", "renamed"], location=location.rstrip("/").rsplit("/", 1)[-1]))
    report = ReconcileReport(
        checked_at=datetime.now(UTC).isoformat(),
        counts=dict.fromkeys(CATEGORIES, 0),
        total=0,
    )
    settings = MaintenanceSettings(
        s3_bucket="lance-catalog", s3_secret_access_key=SecretStr("unit"), control_root=control_root, trash_purge_enabled=True, catalog_url=CATALOG
    )

    # Maintenance refuses by itself, so the only request it makes has the catalog note the refusal on the record.
    with respx.mock() as door:
        door.post(url__regex=rf"^{CATALOG}/management/v1/trash/table/[^/]+/refusals").mock(return_value=httpx.Response(200, json={"attempts": 1}))
        out = opened_maintenance_pool.run(purge_expired_trash, settings, report=report, control=NoopControlEmitter(), data_roots={f"file://{data}"})

    assert out.purged == [], f"the purge deleted bytes table lance_catalog$team$renamed resolves to: {out.purged}"
    assert [(refused.id, "still registered" in refused.reason) for refused in out.refused] == [("lance_catalog$team$orders", True)], out.refused
    assert Path(location.removeprefix("file://"), "_versions").is_dir()
    assert [row["dropped_as"] for row in seeding.trashed(catalog_database.url)] == ["lance_catalog$team$orders"]


@pytest.mark.parametrize(
    ("door", "params", "body"),
    [
        pytest.param("/v1/table/lance_catalog$other$alias/drop", {"purge": "true"}, None, id="table-drop"),
        pytest.param("/v1/namespace/lance_catalog$other/drop", {"purge": "true"}, {"behavior": "Cascade"}, id="namespace-cascade"),
    ],
)
def test_a_destructive_drop_of_an_alias_spares_the_bytes_the_claim_holder_resolves_to(
    catalog: TestClient, tmp_path: Path, door: str, params: dict[str, str], body: dict[str, str] | None
) -> None:
    for name in ("team", "other"):
        assert catalog.post(f"/v1/namespace/lance_catalog${name}/create", json={}).status_code == 200
    created = catalog.post(
        "/v1/table/lance_catalog$team$src/create?mode=create",
        content=encode_arrow_stream(pa.table({"a": [1, 2, 3]})),
        headers={"content-type": ARROW_STREAM_MEDIA_TYPE},
    )
    assert created.status_code == 200, created.text
    assert catalog.post("/v1/table/lance_catalog$team$src/rename", json={"new_table_name": "dst"}).status_code == 200
    location = str(catalog.post("/v1/table/lance_catalog$team$dst/describe", json={}).json()["location"])
    connect("dir", {"root": str(tmp_path / "catalog")}).register_table(
        RegisterTableRequest(id=["lance_catalog", "other", "alias"], location=location.rstrip("/").rsplit("/", 1)[-1])
    )

    refused = catalog.post(door, params=params, json=body)

    assert refused.status_code == 409, refused.text
    assert Path(location.removeprefix("file://"), "_versions").is_dir(), "the drop destroyed bytes lance_catalog$team$dst resolves to"
    assert catalog.post("/v1/table/lance_catalog$team$dst/describe", json={}).status_code == 200
