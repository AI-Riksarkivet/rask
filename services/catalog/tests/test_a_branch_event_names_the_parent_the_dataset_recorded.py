"""A branch's announcement names the parent the dataset recorded.

A request that names no source carries `from_version=None` while the branch records main's current version, so the door
reads the parent back after the create. If that read fails, the event omits the fields.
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
from catalog.core.identifiers import with_minted_uuid
from catalog.services.events_owed import OwedEvent
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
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
TABLE = ["db", "alpha"]
TABLE_PATH = "db$alpha"


def _table(start: int) -> pa.Table:
    return pa.table({"id": pa.array([start, start + 1, start + 2], pa.int64())})


@pytest.fixture
def ns(tmp_path: Path, catalog_pool: Database):  # noqa: ANN201 — LanceNamespace, a runtime-only type
    namespace = connect("dir", {"root": str(tmp_path / "data")})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE[:-1], properties=with_minted_uuid(None)))
    # The table's row holds its uuid, as the create door leaves it: the event names the table by that uuid.
    registry = ControlRoot(control_root=str(tmp_path / "control"), storage_options={})
    created = create_table(
        namespace,
        StorageOptions(),
        TABLE,
        table=_table(1),
        root=str(tmp_path / "data"),
        mode="create",
        claims=judged(registry, catalog_pool),
        holder=TABLE_PATH,
    )
    # A second version, so main's current version is not the default 1.
    lance.write_dataset(pa.table({"id": pa.array([4, 5, 6], pa.int64())}), str(created.response.location), mode="append")
    return namespace


@pytest.fixture
def emitted() -> list[dict[str, Any]]:
    return []


@pytest.fixture
def app(ns, emitted: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:  # noqa: ANN001
    application = FastAPI(lifespan=catalog_database_lifespan)
    install_problem_handlers(application, logging.getLogger(__name__))
    application.include_router(branch_door.spec_router)

    settings = catalog_settings(control_root=str(tmp_path / "control"))
    application.dependency_overrides[SettingsDep.__metadata__[0].dependency] = lambda: settings
    application.dependency_overrides[NamespaceDep.__metadata__[0].dependency] = lambda: ns
    application.dependency_overrides[StorageOptionsDep.__metadata__[0].dependency] = lambda: StorageOptions()
    application.dependency_overrides[CurrentToken.__metadata__[0].dependency] = lambda: _CALLER
    control = _RecordingControl(emitted)
    application.dependency_overrides[ControlEmitterDep.__metadata__[0].dependency] = lambda: control
    application.state.lineage_emitter = LineageEmitterDouble()
    application.state.fga = None
    application.state.owed_publisher = None
    yield application


class _RecordingControl(ControlEmitterDouble):
    """The control lane, recording each event a door sends, as the event's fields."""

    def __init__(self, emitted: list[dict[str, Any]]) -> None:
        super().__init__()
        self._emitted = emitted

    async def send(self, *owed: OwedEvent | None) -> None:
        kept = len(self.events)
        await super().send(*owed)
        self._emitted.extend(event.model_dump() for event in self.events[kept:])


def _create(client: TestClient, name: str, **source: Any) -> Any:  # noqa: ANN401 — httpx.Response
    return client.post(f"/v1/table/{TABLE_PATH}/branches/create", json={"id": TABLE, "name": name, **source})


def test_a_branch_from_main_announces_the_version_it_actually_branched_from(app: FastAPI, emitted: list[dict[str, Any]]) -> None:
    """No `from_version` was sent, and the branch records main's current version."""
    with TestClient(app) as client:
        assert _create(client, "plain").status_code == 200

    extra = emitted[0]["extra"]
    assert extra.get("parent_version") == 2, f"the event does not name the version the branch was taken from: {extra}"
    assert extra.get("parent_branch") is None, f"a branch from main must not name a parent branch: {extra}"
    assert extra.get("branch") == "plain", f"the event does not name the branch it is about: {extra}"


def test_an_explicit_source_version_is_announced_as_the_parent(app: FastAPI, emitted: list[dict[str, Any]]) -> None:
    with TestClient(app) as client:
        assert _create(client, "older", from_version=1).status_code == 200

    assert emitted[0]["extra"].get("parent_version") == 1, f"an explicit source version was not announced: {emitted[0]['extra']}"


def test_a_branch_of_a_branch_names_that_branch_as_its_parent(app: FastAPI, emitted: list[dict[str, Any]]) -> None:
    with TestClient(app) as client:
        assert _create(client, "work").status_code == 200
        assert _create(client, "child", from_branch="work").status_code == 200

    extra = emitted[-1]["extra"]
    assert extra.get("parent_branch") == "work", f"a branch of a branch announces no parent branch: {extra}"


def test_the_request_is_not_used_as_a_fallback(app: FastAPI, emitted: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """A read-back that fails omits the fields. The request names a `from_version`, so a fallback to it would show as a number."""

    def _blind(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401 — a stand-in that only ever raises
        raise RuntimeError("the branch list is unreadable")

    monkeypatch.setattr(branch_door.refs, "list_branches", _blind)
    with TestClient(app) as client:
        assert _create(client, "unreadable", from_version=1).status_code == 200

    extra = emitted[0]["extra"]
    assert "parent_version" not in extra, f"the event fell back to the request, which is the value this replaces: {extra}"
    assert extra.get("branch") == "unreadable", "the announcement itself must survive an unreadable parent"
