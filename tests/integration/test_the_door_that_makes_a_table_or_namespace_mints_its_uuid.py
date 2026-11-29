"""[[LH-519]] Every door that brings a table or namespace into being gives it a uuid the catalog mints (ADR 0173 §2, §6, §11).

A table's uuid lives in its location's claim, outside Lance context, because RegisterTable keeps no properties
(measured on pylance 13.0.0: a `register_table` naming `properties` answers and describes none), and the rename and
both undrops re-register. A namespace's lives in its own `__manifest` row as the `rask.uuid` property. DescribeTable
and DescribeNamespace answer each as `rask.uuid`, and two describes answer the same one: the uuid is read, never
minted on the way out.

The real catalog app over a real `dir` namespace on pylance, in a warehouse as its create door provisions one, on its
bucket with its own row there ([[LH-593]]): a namespace directly in the warehouse and a nested one are both made through
the namespace door.
"""

import uuid
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance_namespace import connect
from pydantic import BaseModel, ConfigDict

from catalog.core.config import Settings
from catalog.services.provenance_namespace import ensure_provenance_namespace
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.warehouse_records import WarehouseRecord
from tests import served_warehouses
from tests.app_state import app_of
from tests.postgres_server import PostgresDatabase


WAREHOUSE = "acme-bucket"
ACME = f"{WAREHOUSE}$acme"
_ROWS = pa.table({"id": pa.array([1, 2], pa.int64())})


class Estate(BaseModel):
    """The catalog app, its settings, and the warehouse it holds the namespace ``acme`` in."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: TestClient
    settings: Settings
    warehouse: WarehouseRecord


#: Makes one table or namespace through its door and answers the path that describes it.
type Door = Callable[[Estate], str]


@pytest.fixture
def estate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, catalog_database: PostgresDatabase) -> Iterator[Estate]:
    """The catalog over a ``dir`` estate root, with warehouse ``WAREHOUSE`` on its bucket as its create door provisions
    one, and the namespace ``acme`` in it."""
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


def _at_boot(estate: Estate) -> str:
    """The provenance namespace, made by the function the catalog's lifespan runs at boot, in the estate's own catalog."""
    declared = estate.settings.model_copy(update={"provenance_namespace": "lance_catalog$prov"})
    portal = estate.client.portal
    assert portal is not None, "the client runs no lifespan, so the app holds no database"
    own = connect("dir", estate.settings.namespace_properties())
    assert portal.call(partial(ensure_provenance_namespace, own, declared, None, database=app_of(estate.client).state.database)) is True
    return "/v1/namespace/lance_catalog$prov/describe"


@pytest.mark.parametrize(
    "door",
    [
        pytest.param(_created, id="table-create"),
        pytest.param(_declared, id="table-declare"),
        pytest.param(_registered, id="table-register"),
        pytest.param(_in_the_warehouse, id="namespace-in-the-warehouse"),
        pytest.param(_through_the_namespace_door, id="namespace-create"),
        pytest.param(_at_boot, id="namespace-provenance-at-boot"),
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
