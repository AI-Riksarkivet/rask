"""A CASCADE drop records the deletion of every table it destroys, as the table door does.

[[LH-144]]. The single-table door emits a `drop_table` lineage run — its own comment says why: "the
dataset node persists in the graph, named a `drop_table` run". A CASCADE destroys its children inside
one native call, and those children never reach that door, so nothing recorded their deletion.

WHAT THAT COSTS IS A GRAPH THAT NEVER FORGETS. `repository.dropped_at` reads a drop from the events
that record it; a table nothing records stays indistinguishable from a live one, so
`lineage_reconcile_ungoverned` names it on every tick, for bytes that no longer exist. Measured on the live estate 2026-09-18: 20 datasets reported
ungoverned, 8 of them tables this repo's own suites had cascade-dropped hours earlier.

It is also condition 1 read backwards. A write's provenance is supposed to survive it; a DELETE is a
write, and a cascade's deletions were leaving none.

EMITTED BEFORE THE REVOKE, the same ordering the table door states and for the same reason: a revoke
that fails ends the request with the event that records who dropped the table already published.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import connect
from lance_namespace_urllib3_client.models.create_namespace_request import CreateNamespaceRequest

from catalog.api import announcing
from catalog.api.dependencies import ControlEmitterDep, FgaClientDep, NamespaceDep, SettingsDep
from catalog.api.security import CurrentToken
from catalog.api.v1.endpoints import namespaces as door
from catalog.core.identifiers import with_minted_uuid
from catalog.core.lineage_emit import NoopEmitter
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


lance = pytest.importorskip("lance")

#: A person the dev Dex's password connector reports: `sub` is Dex's packing of its user id with the connector id,
#: and the principal is the user id under the idp id `local` maps to.
_SUB = "CiQwOGE4Njg0Yi1kYjg4LTRiNzMtOTBhOS0zY2QxNjYxZjU0NjY"
_CALLER = person("08a8684b-db88-4b73-90a9-3cd1661f5466", sub=_SUB)
NS = "zone"
TABLES = (["zone", "alpha"], ["zone", "beta"])


def _table() -> pa.Table:
    return pa.table({"id": pa.array([1, 2, 3], pa.int64())})


@pytest.fixture
def ns(tmp_path: Path, catalog_pool: Database):  # noqa: ANN201 — LanceNamespace, a runtime-only type
    namespace = connect("dir", {"root": str(tmp_path / "data")})
    namespace.create_namespace(CreateNamespaceRequest(id=[NS], properties=with_minted_uuid(None)))
    registry = BaseRegistry(control_root=str(tmp_path / "control"), storage_options={})
    for table_id in TABLES:
        create_table(
            namespace,
            StorageOptions(),
            table_id,
            table=_table(),
            root=str(tmp_path / "data"),
            mode="create",
            registry=registry,
            claims=judged_at(registry, catalog_pool),
            holder="$".join(table_id),
        )
    return namespace


@pytest.fixture
def emitted() -> list[dict[str, Any]]:
    return []


@pytest.fixture
def app(ns, emitted: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:  # noqa: ANN001
    application = FastAPI(lifespan=catalog_database_lifespan)
    install_problem_handlers(application, logging.getLogger(__name__))
    application.include_router(door.spec_router)

    control = tmp_path / "control"
    control.mkdir(exist_ok=True)
    settings = catalog_settings(control_root=str(control), root=str(tmp_path / "data"), trash_grace_days=0)
    application.dependency_overrides[SettingsDep.__metadata__[0].dependency] = lambda: settings
    application.dependency_overrides[NamespaceDep.__metadata__[0].dependency] = lambda: ns
    application.dependency_overrides[CurrentToken.__metadata__[0].dependency] = lambda: _CALLER
    application.dependency_overrides[FgaClientDep.__metadata__[0].dependency] = lambda: None
    application.dependency_overrides[ControlEmitterDep.__metadata__[0].dependency] = NoControl
    # The lifespan's off emitter: `seal_marker` below records each marker the door files.
    application.state.lineage_emitter = NoopEmitter()
    application.state.owed_publisher = None

    async def _record(_emitter: Any, marker: Any) -> None:  # noqa: ANN401 — the emitter, and the LineageMarker the door files
        emitted.append(marker.model_dump())

    # The cascade sends each table's marker from the filing it files before it removes anything ([[LH-576]]).
    monkeypatch.setattr(announcing, "seal_marker", _record)
    yield application


def _dropped(emitted: list[dict[str, Any]]) -> set[str]:
    return {"$".join(call["segments"]) for call in emitted if str(call.get("operation", "")).lower().endswith("drop_table")}


def test_a_cascade_records_a_drop_for_every_table_it_destroys(app: FastAPI, emitted: list[dict[str, Any]]) -> None:
    with TestClient(app) as client:
        response = client.post(f"/v1/namespace/{NS}/drop", json={"id": [NS], "behavior": "CASCADE"})

    assert response.status_code == 200, response.text
    assert _dropped(emitted) == {"zone$alpha", "zone$beta"}, (
        "the cascade destroyed tables without recording their deletion, so `dropped_at` derives nothing "
        f"and the reconcile reports them ungoverned forever: {emitted}"
    )


def test_a_restrict_drop_records_nothing_because_it_destroys_nothing(app: FastAPI, ns, emitted: list[dict[str, Any]]) -> None:  # noqa: ANN001
    """The control. A non-cascade drop of a non-empty namespace is refused, so there is no deletion to
    record — and a door that emitted regardless would mark live tables dropped."""
    with TestClient(app) as client:
        client.post(f"/v1/namespace/{NS}/drop", json={"id": [NS], "behavior": "RESTRICT"})

    assert _dropped(emitted) == set(), f"a refused drop recorded deletions for tables that still exist: {emitted}"
