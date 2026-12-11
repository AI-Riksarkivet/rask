"""Every branch and tag MUTATION announces itself on the control lane; the reads stay silent.

[[LH-056]]. A tag is how a pipeline marks a version ready and a branch is where it stages work, so each of the five
ref mutations is announced: a console holding a branch or tag list learns one appeared, moved or vanished, and a
reader of a tag need not discover its move by polling.

UNTARGETED: a control event names a person to tell when it changes what a specific person may do or
must do, not when it changes an object. A branch or tag is an object, so these five name nobody -- they
reach a feed, not a person.

DRIVEN THROUGH THE ROUTES against a real `dir` namespace and real pylance refs, because the subject is
whether the DOOR emits. A unit test on the emitter would pass with no route calling it, which is the
state this file was written to end.

THE OBJECT ID IS THE TABLE, not the ref. A consumer joins events by `object_id`, so a branch event has to
carry the same id a publication for that table carries, with the ref itself in `extra`. Naming the branch there instead would give every
branch its own object and join nothing.

`fga_ids.canonical_object_id(segments, ...)` is used for consistency with every other table emitter here, not
because it corrects anything: it is `delimiter.join(segments)` against `parse_identifier`'s split, so it
round-trips the raw path parameter byte-for-byte. Checked, because the difference looked load-bearing and
is not.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest, connect
from sqlmodel.ext.asyncio.session import AsyncSession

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
from tests.door_tables import judged


lance = pytest.importorskip("lance")

#: A person the dev Dex's password connector reports: `sub` is Dex's packing of its user id with the connector id,
#: and the principal is the user id under the idp id `local` maps to.
_SUB = "CiQwOGE4Njg0Yi1kYjg4LTRiNzMtOTBhOS0zY2QxNjYxZjU0NjY"
_CALLER = person("08a8684b-db88-4b73-90a9-3cd1661f5466", sub=_SUB)
#: In a namespace, because a table the catalog makes lives in one (ADR 0173 §5).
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
    create_table(
        namespace,
        StorageOptions(),
        TABLE,
        table=_table(),
        root=root,
        mode="create",
        control=registry,
        claims=judged(registry, catalog_pool),
        holder=TABLE_PATH,
    )
    return namespace


@pytest.fixture
def emitted() -> list[dict[str, Any]]:
    return []


class _RecordingControl:
    """The control lane, recording each event a door emits or owes with its change, as the event's fields."""

    def __init__(self, emitted: list[dict[str, Any]]) -> None:
        self._emitted = emitted

    async def emit(self, event: CatalogControlEvent) -> None:
        self._emitted.append(event.model_dump())

    async def named(self, event: CatalogControlEvent) -> CatalogControlEvent:
        return event

    async def owe(self, session: AsyncSession, event: CatalogControlEvent) -> OwedEvent | None:
        del session
        self._emitted.append(event.model_dump())
        return None

    async def send(self, *owed: OwedEvent | None) -> None:
        del owed

    def seal(self, event: CatalogControlEvent) -> OwedEvent | None:
        del event


@pytest.fixture
def app(ns, emitted: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:  # noqa: ANN001
    application = FastAPI(lifespan=catalog_database_lifespan)
    install_problem_handlers(application, logging.getLogger(__name__))
    application.include_router(branch_door.spec_router)
    application.include_router(tag_door.spec_router)

    # `registry_root` is not decoration: every ref door resolves the table's claim and holds its history fence on the
    # control root ([[LH-308]]), and a double without it fails inside the handler rather than at the assertion.
    settings = catalog_settings(control_root=str(tmp_path / "control"))
    application.dependency_overrides[SettingsDep.__metadata__[0].dependency] = lambda: settings
    application.dependency_overrides[NamespaceDep.__metadata__[0].dependency] = lambda: ns
    application.dependency_overrides[StorageOptionsDep.__metadata__[0].dependency] = lambda: StorageOptions()
    application.dependency_overrides[CurrentToken.__metadata__[0].dependency] = lambda: _CALLER
    control = _RecordingControl(emitted)
    application.dependency_overrides[ControlEmitterDep.__metadata__[0].dependency] = lambda: control
    # Authorization off, as the lifespan wires it where the settings name no store: the branch delete reads the context.
    application.state.fga = None
    yield application


def _actions(emitted: list[dict[str, Any]]) -> list[str]:
    return [str(call.get("action")) for call in emitted]


def test_a_branch_mutation_announces_itself(app: FastAPI, emitted: list[dict[str, Any]]) -> None:
    with TestClient(app) as client:
        assert client.post(f"/v1/table/{TABLE_PATH}/branches/create", json={"id": TABLE, "name": "staging"}).status_code == 200
        assert client.post(f"/v1/table/{TABLE_PATH}/branches/delete", json={"id": TABLE, "name": "staging"}).status_code == 200

    assert _actions(emitted) == ["table_branch_created", "table_branch_deleted"], (
        f"a branch appeared and vanished with no control event, so a console holding a branch list learns neither: {emitted}"
    )
    assert [c["extra"]["branch"] for c in emitted] == ["staging", "staging"], (
        f"the event does not name the branch it is about, which makes it unactionable: {emitted}"
    )


def test_a_tag_mutation_announces_itself_including_the_move(app: FastAPI, emitted: list[dict[str, Any]]) -> None:
    """The move is the one a consumer cannot otherwise detect: the name survives, the version changes."""
    with TestClient(app) as client:
        assert client.post(f"/v1/table/{TABLE_PATH}/tags/create", json={"id": TABLE, "tag": "ready", "version": 1}).status_code == 200
        assert client.post(f"/v1/table/{TABLE_PATH}/tags/update", json={"id": TABLE, "tag": "ready", "version": 1}).status_code == 200
        assert client.post(f"/v1/table/{TABLE_PATH}/tags/delete", json={"id": TABLE, "tag": "ready"}).status_code == 200

    assert _actions(emitted) == ["table_tag_created", "table_tag_updated", "table_tag_deleted"], f"a tag moved with no control event: {emitted}"


def test_a_read_of_the_ref_plane_stays_silent(app: FastAPI, emitted: list[dict[str, Any]]) -> None:
    """A list or a resolve changes nothing, and an event per read is a feed nobody can use."""
    with TestClient(app) as client:
        client.post(f"/v1/table/{TABLE_PATH}/branches/create", json={"id": TABLE, "name": "staging"})
        emitted.clear()
        assert client.post(f"/v1/table/{TABLE_PATH}/branches/list", json={"id": TABLE}).status_code == 200
        assert client.post(f"/v1/table/{TABLE_PATH}/tags/list", json={"id": TABLE}).status_code == 200

    assert emitted == [], f"a READ emitted a control event: {emitted}"
