"""Creating, moving and deleting a tag is announced on the control topic. A pipeline marks a version ready with a tag.

The event's object is the table, because a consumer joins events by `object_id`. The tag is in `extra`.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest, connect

from catalog.api.dependencies import ControlEmitterDep, NamespaceDep, SettingsDep, StorageOptionsDep
from catalog.api.security import CurrentToken
from catalog.api.v1.endpoints import branches as branch_door
from catalog.api.v1.endpoints import tags as tag_door
from catalog.core.identifiers import with_minted_uuid
from catalog.services.events_owed import OwedEvent
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.problems.ns_errors import install_problem_handlers
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.callers import person
from tests.catalog_database_lifespan import catalog_database_lifespan
from tests.catalog_settings import catalog_settings
from tests.control_emitter_double import ControlEmitterDouble
from tests.door_tables import judged
from tests.lineage_emitter_double import LineageEmitterDouble


#: A person the dev Dex's password connector reports: `sub` is Dex's packing of its user id with the connector id,
#: and the principal is the user id under the idp id `local` maps to.
_SUB = "CiQwOGE4Njg0Yi1kYjg4LTRiNzMtOTBhOS0zY2QxNjYxZjU0NjY"
_CALLER = person("08a8684b-db88-4b73-90a9-3cd1661f5466", sub=_SUB)
#: In a namespace, as every table the catalog makes is.
TABLE = ["db", "alpha"]
TABLE_PATH = "db$alpha"


def _table() -> pa.Table:
    return pa.table({"id": pa.array([1, 2, 3], pa.int64())})


@pytest.fixture
def ns(tmp_path: Path, catalog_pool: Database):  # noqa: ANN201 — LanceNamespace, a runtime-only type
    root = str(tmp_path / "data")
    namespace = connect("dir", {"root": root})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE[:-1], properties=with_minted_uuid(None)))
    registry = ControlRoot(control_root=str(tmp_path / "control"), storage_options={})
    created = create_table(
        namespace,
        StorageOptions(),
        TABLE,
        table=_table(),
        root=root,
        mode="create",
        claims=judged(registry, catalog_pool),
        holder=TABLE_PATH,
    )
    # A second version for a tag to move to.
    lance.write_dataset(_table(), str(created.response.location), mode="append")
    return namespace


@pytest.fixture
def emitted() -> list[dict[str, Any]]:
    return []


class _RecordingControl(ControlEmitterDouble):
    """Records each event a door sends, as the event's fields."""

    def __init__(self, emitted: list[dict[str, Any]]) -> None:
        super().__init__()
        self._emitted = emitted

    async def emit(self, event: CatalogControlEvent) -> None:
        self._emitted.append(event.model_dump())

    async def send(self, *owed: OwedEvent | None) -> None:
        kept = len(self.events)
        await super().send(*owed)
        self._emitted.extend(event.model_dump() for event in self.events[kept:])


@pytest.fixture
def app(ns, emitted: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:  # noqa: ANN001
    application = FastAPI(lifespan=catalog_database_lifespan)
    install_problem_handlers(application, logging.getLogger(__name__))
    application.include_router(branch_door.spec_router)
    application.include_router(tag_door.spec_router)

    # Every ref door needs `registry_root`: it resolves the table and holds the table's history fence there.
    settings = catalog_settings(control_root=str(tmp_path / "control"))
    application.dependency_overrides[SettingsDep.__metadata__[0].dependency] = lambda: settings
    application.dependency_overrides[NamespaceDep.__metadata__[0].dependency] = lambda: ns
    application.dependency_overrides[StorageOptionsDep.__metadata__[0].dependency] = lambda: StorageOptions()
    application.dependency_overrides[CurrentToken.__metadata__[0].dependency] = lambda: _CALLER
    control = _RecordingControl(emitted)
    application.dependency_overrides[ControlEmitterDep.__metadata__[0].dependency] = lambda: control
    application.state.lineage_emitter = LineageEmitterDouble()
    application.state.owed_publisher = None
    # Authorization off, as the lifespan wires it where the settings name no store: the branch delete reads the context.
    application.state.fga = None
    yield application


def test_a_tag_mutation_announces_itself_including_the_move(app: FastAPI, emitted: list[dict[str, Any]]) -> None:
    """A moved tag keeps its name, so only the event's version says that it moved and where to."""
    with TestClient(app) as client:
        assert client.post(f"/v1/table/{TABLE_PATH}/tags/create", json={"id": TABLE, "tag": "ready", "version": 1}).status_code == 200
        assert client.post(f"/v1/table/{TABLE_PATH}/tags/update", json={"id": TABLE, "tag": "ready", "version": 2}).status_code == 200
        assert client.post(f"/v1/table/{TABLE_PATH}/tags/delete", json={"id": TABLE, "tag": "ready"}).status_code == 200

    assert [(event["action"], event["extra"]["tag"], event["extra"].get("version")) for event in emitted] == [
        ("table_tag_created", "ready", 1),
        ("table_tag_updated", "ready", 2),
        ("table_tag_deleted", "ready", None),
    ]


def test_a_read_of_the_ref_plane_stays_silent(app: FastAPI, emitted: list[dict[str, Any]]) -> None:
    with TestClient(app) as client:
        client.post(f"/v1/table/{TABLE_PATH}/branches/create", json={"id": TABLE, "name": "staging"})
        emitted.clear()
        assert client.post(f"/v1/table/{TABLE_PATH}/branches/list", json={"id": TABLE}).status_code == 200
        assert client.post(f"/v1/table/{TABLE_PATH}/tags/list", json={"id": TABLE}).status_code == 200

    assert emitted == [], f"a READ emitted a control event: {emitted}"
