"""Every table and namespace gets a uuid from the catalog when it is made, and describe answers it as `rask.uuid`.

Two describes must answer the same one, so it cannot be made up for the answer. A table's uuid is kept in the catalog's
database, because Lance's `register_table` keeps no properties. A namespace's is a property of the namespace.
"""

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from catalog.core.config import Settings
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.warehouse_records import WarehouseRecord
from tests import served_warehouses
from tests.postgres_server import PostgresDatabase


WAREHOUSE = "acme-bucket"
ACME = f"{WAREHOUSE}$acme"
_ROWS = pa.table({"id": pa.array([1, 2], pa.int64())})


class Estate(BaseModel):
    """The catalog, its settings, and the warehouse that holds the namespace `acme`."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: TestClient
    settings: Settings
    warehouse: WarehouseRecord


#: Makes one table or namespace and returns the path that describes it.
type Door = Callable[[Estate], str]


@pytest.fixture
def estate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, catalog_database: PostgresDatabase) -> Iterator[Estate]:
    """The catalog with warehouse `WAREHOUSE` on a bucket of its own, and the namespace `acme` in it."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(tmp_path / "estate"),
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        settings = get_settings()
        warehouse = served_warehouses.serve_warehouse(catalog_database.url, settings, {"id": WAREHOUSE, "project": "acme"})
        made = client.post(f"/v1/namespace/{ACME}/create", json={})
        assert made.status_code == 200, made.text
        yield Estate(client=client, settings=settings, warehouse=warehouse)
    get_settings.cache_clear()


def _created(estate: Estate) -> str:
    made = estate.client.post(f"/v1/table/{ACME}$t/create", content=encode_arrow_stream(_ROWS), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert made.status_code == 200, made.text
    return f"/v1/table/{ACME}$t/describe"


def _declared(estate: Estate) -> str:
    made = estate.client.post(f"/v1/table/{ACME}$t/declare", json={})
    assert made.status_code == 200, made.text
    return f"/v1/table/{ACME}$t/describe"


def _registered(estate: Estate) -> str:
    lance.write_dataset(
        _ROWS,
        f"{estate.warehouse.root_uri}/outside",
        data_storage_version="2.2",
        enable_stable_row_ids=True,
        storage_options=estate.settings.storage_options().in_clear(),
    )
    made = estate.client.post(f"/v1/table/{ACME}$t/register", json={"location": "outside"})
    assert made.status_code == 200, made.text
    return f"/v1/table/{ACME}$t/describe"


def _in_the_warehouse(estate: Estate) -> str:
    made = estate.client.post(f"/v1/namespace/{WAREHOUSE}$beta/create", json={})
    assert made.status_code == 200, made.text
    return f"/v1/namespace/{WAREHOUSE}$beta/describe"


def _through_the_namespace_door(estate: Estate) -> str:
    made = estate.client.post(f"/v1/namespace/{ACME}$lane/create", json={})
    assert made.status_code == 200, made.text
    return f"/v1/namespace/{ACME}$lane/describe"


@pytest.mark.parametrize(
    "door",
    [
        pytest.param(_created, id="table-create"),
        pytest.param(_declared, id="table-declare"),
        pytest.param(_registered, id="table-register"),
        pytest.param(_in_the_warehouse, id="namespace-in-the-warehouse"),
        pytest.param(_through_the_namespace_door, id="namespace-create"),
    ],
)
def test_the_door_that_makes_a_table_or_namespace_mints_its_uuid(estate: Estate, door: Door) -> None:
    describe = door(estate)

    answers = [estate.client.post(describe, json={}) for _ in range(2)]

    assert [answer.status_code for answer in answers] == [200, 200], [answer.text for answer in answers]
    first, second = [(answer.json().get("properties") or {}).get(UUID_PROPERTY) for answer in answers]
    assert first is not None, f"{describe} answers no rask.uuid: {answers[0].json()}"
    minted = uuid.UUID(first)
    assert (str(minted), minted.version) == (first, 4), f"{first!r} is not a canonical random uuid"
    assert second == first, "a second describe answered another uuid"
