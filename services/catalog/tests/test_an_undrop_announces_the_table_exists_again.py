"""LH-144: an undrop announces that each table it re-registers exists again.

A recoverable drop emits `drop_table`, and lineage stamps the dataset DROP from it; the reconcile then
skips it, because absence on storage is the expected state of a dropped table. The undrop re-registers
the bytes, and without a CREATE fact of its own the table stayed dropped for the sweep: a live, governed
table with no back-fill, no loss detection and no freshness check, and nothing saying so. The live
catalog runs a 7-day grace period, so every drop there is recoverable. Both undrop doors now send the
same versionless `register_table` marker the register door sends, at the location the trash record kept.
"""

import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import LanceNamespace, connect
from lance_namespace_urllib3_client.models.create_namespace_request import CreateNamespaceRequest

from catalog.api import announcing, dependencies
from catalog.api.dependencies import ControlEmitterDep, FgaClientDep, NamespaceDep, NamespaceRootDep, SettingsDep
from catalog.api.security import CurrentToken
from catalog.api.v1.endpoints import namespaces as namespace_doors
from catalog.api.v1.endpoints import tables as table_doors
from catalog.core.identifiers import with_minted_uuid
from catalog.core.lineage_emit import NoopEmitter
from catalog.core.vending import ModeBVendor
from catalog.services import warehouses
from catalog.services.owed_control import NoControl
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.problems.ns_errors import install_problem_handlers
from lakehouse.records.base_registry import BaseRegistry
from lakehouse.storage.options import StorageOptions
from tests.callers import person
from tests.catalog_database_lifespan import catalog_database_lifespan
from tests.catalog_settings import catalog_settings
from tests.door_tables import judged_at


pytest.importorskip("lance")

#: A person the dev Dex's password connector reports: `sub` is Dex's packing of its user id with the connector id,
#: and the principal is the user id under the idp id `local` maps to.
_SUB = "CiQwOGE4Njg0Yi1kYjg4LTRiNzMtOTBhOS0zY2QxNjYxZjU0NjY"
_CALLER = person("08a8684b-db88-4b73-90a9-3cd1661f5466", sub=_SUB)
NS = "lance_catalog$zone"
TABLES = (["lance_catalog", "zone", "alpha"], ["lance_catalog", "zone", "beta"])


def _returning(value: object) -> Callable[[], object]:
    """An override with no parameters: FastAPI would read a default argument as a query parameter."""
    return lambda: value


@pytest.fixture
def emitted() -> list[dict[str, Any]]:
    return []


@pytest.fixture
def client(tmp_path: Path, emitted: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, catalog_pool: Database) -> Iterator[TestClient]:
    ns = connect("dir", {"root": str(tmp_path / "data")})
    warehouses.ensure_catalog_row(ns, "lance_catalog")
    ns.create_namespace(CreateNamespaceRequest(id=NS.split("$"), properties=with_minted_uuid(None)))
    control = tmp_path / "control"
    registry = BaseRegistry(control_root=str(control), storage_options={})
    for table_id in TABLES:
        rows = pa.table({"id": pa.array([1, 2, 3], pa.int64())})
        create_table(
            ns,
            StorageOptions(),
            table_id,
            table=rows,
            root=str(tmp_path / "data"),
            mode="create",
            registry=registry,
            claims=judged_at(registry, catalog_pool),
            holder="$".join(table_id),
        )

    application = FastAPI(lifespan=catalog_database_lifespan)
    install_problem_handlers(application, logging.getLogger(__name__))
    for door in (namespace_doors, table_doors):
        application.include_router(door.spec_router)
        application.include_router(door.management_router)
    control.mkdir(exist_ok=True)
    settings = catalog_settings(control_root=str(control), trash_grace_days=7, estate_warehouse="lance_catalog", root=str(tmp_path / "data"))
    for dependency, value in (
        (SettingsDep, settings),
        (NamespaceDep, ns),
        (NamespaceRootDep, str(tmp_path / "data")),
        (CurrentToken, _CALLER),
        (FgaClientDep, None),
        (ControlEmitterDep, NoControl()),
    ):
        application.dependency_overrides[dependency.__metadata__[0].dependency] = _returning(value)
    # The lifespan's off vendor and emitter: `emit_write_event` below records what the doors hand it.
    application.state.vendor = ModeBVendor()
    application.state.lineage_emitter = NoopEmitter()
    application.state.owed_publisher = None

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _estate(*_a: Any, **_k: Any) -> LanceNamespace:
        return ns

    # The request's resolver and uuid reader route each name to the estate's connection, which the lifespan would build.
    monkeypatch.setattr(dependencies, "estate_namespace", _estate)

    async def _record(_emitter: Any, marker: Any) -> None:  # noqa: ANN401 — the emitter, and the LineageMarker the door files
        emitted.append(marker.model_dump())

    monkeypatch.setattr(namespace_doors, "emit_control", _noop)
    # Each undrop sends from the filing it files first ([[LH-576]]).
    monkeypatch.setattr(announcing, "seal_marker", _record)
    with TestClient(application) as test_client:
        yield test_client


def _registered(emitted: list[dict[str, Any]]) -> dict[str, str | None]:
    return {"$".join(call["segments"]): call.get("source_uri") for call in emitted if str(call.get("operation", "")).lower() == "register_table"}


def test_a_table_undrop_announces_the_table_exists_again(client: TestClient, emitted: list[dict[str, Any]]) -> None:
    location = client.post("/v1/table/lance_catalog$zone$alpha/describe", json={"vend_credentials": False}).json()["location"]
    assert client.post("/v1/table/lance_catalog$zone$alpha/drop", json={}).status_code == 200, "the recoverable drop failed"
    emitted.clear()

    assert client.post("/management/v1/table/lance_catalog$zone$alpha/undrop", json={}).status_code == 200

    registered = _registered(emitted)
    assert list(registered) == ["lance_catalog$zone$alpha"], f"the undrop announced {emitted}"
    assert registered["lance_catalog$zone$alpha"] == location, "the marker must carry the location the bytes are at"


def test_a_namespace_undrop_announces_every_table_it_re_registers(client: TestClient, emitted: list[dict[str, Any]]) -> None:
    assert client.post("/v1/namespace/lance_catalog$zone/drop", json={"behavior": "Cascade"}).status_code == 200, "the recoverable cascade failed"
    emitted.clear()

    assert client.post("/management/v1/namespace/lance_catalog$zone/undrop", json={}).status_code == 200

    assert sorted(_registered(emitted)) == ["lance_catalog$zone$alpha", "lance_catalog$zone$beta"], f"the undrop announced {emitted}"
