"""[[LH-519]] Every door that brings a table or namespace into being gives it a uuid the catalog mints (ADR 0173 §2, §6, §11).

A table's uuid lives in its location's claim, outside Lance context, because RegisterTable keeps no properties
(measured on pylance 13.0.0: a `register_table` naming `properties` answers and describes none), and the rename and
both undrops re-register. A namespace's lives in its own `__manifest` row as the `rask.uuid` property. DescribeTable
and DescribeNamespace answer each as `rask.uuid`, and two describes answer the same one: the uuid is read, never
minted on the way out.

The real catalog app over a real `dir` namespace on pylance, in a registered warehouse whose own row the warehouse
create door leaves ([[LH-593]]): a namespace directly in the warehouse and a nested one are both made through the
namespace door.
"""

import uuid
from collections.abc import Callable
from functools import partial
from pathlib import Path

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from catalog.api.dependencies import get_namespace, request_settings
from catalog.core.config import Settings
from catalog.services import warehouses
from catalog.services.provenance_namespace import ensure_provenance_namespace
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.app_state import app_of
from tests.catalog_settings import catalog_settings


WAREHOUSE = "acme-bucket"
ACME = f"{WAREHOUSE}$acme"
_ROWS = pa.table({"id": pa.array([1, 2], pa.int64())})

#: Makes one table or namespace through its door and answers the path that describes it.
type Door = Callable[[TestClient, Settings], str]


@pytest.fixture
def estate(real_ns_client: TestClient, tmp_path: Path) -> tuple[TestClient, Settings]:
    """The catalog with warehouse ``WAREHOUSE`` at its root, its row there, and the namespace ``acme`` in it."""
    settings = catalog_settings(root=str(tmp_path))
    app_of(real_ns_client).dependency_overrides[request_settings] = lambda: settings
    seeding.put_warehouse(
        str(tmp_path),
        StorageOptions(),
        {"id": WAREHOUSE, "bucket": WAREHOUSE, "root_uri": str(tmp_path), "project": "acme", "status": "active", "created_at": "t"},
    )
    warehouses.ensure_catalog_row(app_of(real_ns_client).dependency_overrides[get_namespace](), WAREHOUSE)
    made = real_ns_client.post(f"/v1/namespace/{ACME}/create", json={})
    assert made.status_code == 200, made.text
    return real_ns_client, settings


def _created(client: TestClient, _settings: Settings) -> str:
    made = client.post(f"/v1/table/{ACME}$t/create", content=encode_arrow_stream(_ROWS), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert made.status_code == 200, made.text
    return f"/v1/table/{ACME}$t/describe"


def _declared(client: TestClient, _settings: Settings) -> str:
    made = client.post(f"/v1/table/{ACME}$t/declare", json={})
    assert made.status_code == 200, made.text
    return f"/v1/table/{ACME}$t/describe"


def _registered(client: TestClient, settings: Settings) -> str:
    lance.write_dataset(_ROWS, f"{settings.root}/outside", data_storage_version="2.2", enable_stable_row_ids=True)
    made = client.post(f"/v1/table/{ACME}$t/register", json={"location": "outside"})
    assert made.status_code == 200, made.text
    return f"/v1/table/{ACME}$t/describe"


def _in_the_warehouse(client: TestClient, _settings: Settings) -> str:
    made = client.post(f"/v1/namespace/{WAREHOUSE}$beta/create", json={})
    assert made.status_code == 200, made.text
    return f"/v1/namespace/{WAREHOUSE}$beta/describe"


def _through_the_namespace_door(client: TestClient, _settings: Settings) -> str:
    made = client.post(f"/v1/namespace/{ACME}$lane/create", json={})
    assert made.status_code == 200, made.text
    return f"/v1/namespace/{ACME}$lane/describe"


def _at_boot(client: TestClient, settings: Settings) -> str:
    """The provenance namespace, made by the function the catalog's lifespan runs at boot."""
    ns = app_of(client).dependency_overrides[get_namespace]()
    declared = settings.model_copy(update={"provenance_namespace": "lance_catalog$prov"})
    portal = client.portal
    assert portal is not None, "the client runs no lifespan, so the app holds no database"
    assert portal.call(partial(ensure_provenance_namespace, ns, declared, None, database=app_of(client).state.database)) is True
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
def test_the_door_that_makes_a_table_or_namespace_mints_its_uuid(estate: tuple[TestClient, Settings], door: Door) -> None:
    client, settings = estate
    describe = door(client, settings)

    answers = [client.post(describe, json={}) for _ in range(2)]

    assert [answer.status_code for answer in answers] == [200, 200], [answer.text for answer in answers]
    first, second = [(answer.json().get("properties") or {}).get(UUID_PROPERTY) for answer in answers]
    assert first is not None, f"{describe} answers no rask.uuid: {answers[0].json()}"
    minted = uuid.UUID(first)
    assert (str(minted), minted.version) == (first, 4), f"{first!r} is not a canonical random uuid"
    assert second == first, "a second describe answered another uuid"
