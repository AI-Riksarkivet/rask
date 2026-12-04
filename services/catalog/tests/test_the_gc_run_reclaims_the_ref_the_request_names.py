"""A GC run for a branch must reclaim the BRANCH's versions, and leave the parent's bytes alone.

[[LH-019]]. `maintenance/run` declared `branch` only to refuse it, and its reason was not about
branches at all: "this door's `sibling_base_refs` lists one parent directory and cannot see a referrer
under another root". Measured, that sentence is equally true of the MAIN request this door already
serves — a branch handle reports the DATASET ROOT as its `uri` (`ds.uri == branch.uri`, measured on
pylance 11.0.0), so the pre-pass lists the same directory and `is_protected` checks the same location
on both paths. A refusal that buys a guarantee the accepted path does not have buys nothing.

WHAT THE REFUSAL FEARED CANNOT HAPPEN, and this suite is where that is pinned rather than asserted.
Lance's cleanup is REF-SCOPED: measured on a branch that overwrote every parent fragment — the sharpest
case, where every one of the parent's files is garbage from the branch's point of view —
`cleanup_old_versions` removed one data file and it was the branch's own under `tree/<branch>/data`,
while the parent's `data/` stayed byte-identical and still time-travelled to v1. A branch keeps its own
`_versions/`/`_transactions/`/`data/` under `tree/{branch}/` (`lance_docs/lance/format/table/branch_tag.md:54-68`),
and that layout is what contains the reclaim.

THE ASSERTION IS ON WHAT WAS DESTROYED, not on the call, and the last leg is the one that matters: a
door that opened the branch and then reclaimed main would satisfy a spy on the open and still be
the irreversible defect. So the parent's data files are counted before and after.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import lance_namespace
import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest, LanceNamespace
from tables_by_name import open_by_name

from catalog.api.dependencies import get_namespace, get_storage_options, request_settings
from catalog.api.v1.endpoints import maintenance as door
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.problems.ns_errors import install_problem_handlers
from lakehouse.records import base_registry
from lakehouse.storage.options import StorageOptions
from tests.catalog_database_lifespan import catalog_database_lifespan
from tests.catalog_settings import catalog_settings
from tests.door_tables import judged_at


lance = pytest.importorskip("lance")

TABLE_ID = ["db", "rows"]
BRANCH = "work"


def _rows(n: int, start: int = 0) -> pa.Table:
    return pa.table({"id": pa.array(range(start, start + n), pa.int64())})


@pytest.fixture
def namespace(tmp_path: Path, catalog_pool: Database) -> LanceNamespace:
    """Main OVERWRITTEN before the branch is cut, so the parent's first data files are garbage ON MAIN.

    That detail is what makes the survival leg a gate rather than decoration. With an append-only main
    no parent data file is ever reclaimable, so a door that reclaimed MAIN would leave them all in
    place and the leg would pass while the defect it hunts was present. Measured on this shape: a
    branch-scoped reclaim removes 0 parent data files, a main-scoped one removes 2.
    """
    ns = lance_namespace.connect("dir", {"root": str(tmp_path / "data")})
    ns.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    registry = base_registry.BaseRegistry(control_root=str(tmp_path / "control"), storage_options={})
    create_table(
        ns,
        StorageOptions(),
        TABLE_ID,
        table=_rows(1),
        root=str(tmp_path / "data"),
        mode="create",
        registry=registry,
        claims=judged_at(registry, catalog_pool),
        holder="db$rows",
    )
    open_by_name(ns, StorageOptions(), TABLE_ID).insert(_rows(1, start=1))
    lance.write_dataset(_rows(1, start=2), str(open_by_name(ns, StorageOptions(), TABLE_ID).uri), mode="overwrite")
    open_by_name(ns, StorageOptions(), TABLE_ID).create_branch(BRANCH, None)
    branch = open_by_name(ns, StorageOptions(), TABLE_ID, branch=BRANCH)
    for i in range(3, 9):
        branch.insert(_rows(1, start=i))
    return ns


@pytest.fixture
def client(namespace: LanceNamespace, tmp_path: Path) -> Iterator[TestClient]:
    settings = catalog_settings(LANCE_CONTROL_ROOT=str(tmp_path / "control"))
    application = FastAPI(lifespan=catalog_database_lifespan)
    install_problem_handlers(application, logging.getLogger(__name__))
    application.include_router(door.table_router)
    application.include_router(door.due_router)
    application.dependency_overrides[request_settings] = lambda: settings
    application.dependency_overrides[get_namespace] = lambda: namespace
    application.dependency_overrides[get_storage_options] = lambda: StorageOptions()
    with TestClient(application) as test_client:
        yield test_client


def _run(client: TestClient, *, branch: str | None) -> dict[str, Any]:
    suffix = f"?branch={branch}" if branch else ""
    response = client.post(f"/management/v1/table/db$rows/maintenance/run{suffix}", json={"retain_versions": 1})
    assert response.status_code == 200, response.text
    return response.json()


def _parent_data_files(namespace: LanceNamespace) -> list[str]:
    root = Path(urlparse(open_by_name(namespace, StorageOptions(), TABLE_ID).uri).path) / "data"
    return sorted(entry.name for entry in root.iterdir())


def test_a_branch_reclaim_leaves_the_parents_data_files_alone(client: TestClient, namespace: LanceNamespace) -> None:
    """The irreversible half. A branch resolves its inherited fragments through the parent's `data/`."""
    before = _parent_data_files(namespace)

    _run(client, branch=BRANCH)

    assert _parent_data_files(namespace) == before, f"a branch reclaim deleted parent data files: {set(before) - set(_parent_data_files(namespace))}"
    assert open_by_name(namespace, StorageOptions(), TABLE_ID, version=1).count_rows() == 1, "main no longer time-travels to v1"
