"""The cleanup preview names exactly the versions the cleanup then deletes, on every ref. The deletion cannot be undone.

Lance keeps a version for two reasons. A tag keeps the version of its own branch only, although `tags.list()` answers
every branch's tags from any handle. A branch keeps the version of its parent that it was forked from.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import lance
import lance_namespace
import pyarrow as pa
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest, LanceNamespace
from tables_by_name import open_by_name

from catalog.api.dependencies import get_namespace, get_storage_options, request_settings
from catalog.api.v1.endpoints import maintenance as door
from catalog.core import version_retention
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.problems.ns_errors import install_problem_handlers
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.catalog_database_lifespan import catalog_database_lifespan
from tests.catalog_settings import catalog_settings
from tests.door_tables import judged


TABLE_ID = ["db", "rows"]
BRANCH = "work"
NESTED = "deeper"


def _rows(start: int) -> pa.Table:
    return pa.table({"id": pa.array([start], pa.int64())})


def _registry(tmp_path: Path) -> ControlRoot:
    """The control root the doors read."""
    return ControlRoot(control_root=str(tmp_path / "control"), storage_options={})


@pytest.fixture
def namespace(tmp_path: Path, catalog_pool: Database) -> LanceNamespace:
    """Main at v1 to v6 and `work` at v2 to v6. One tag and one child branch keep a version of each.

    `release` tags main v4 and `pinned` tags `work` v3. `work` forks from main v2 and `deeper` from `work` v5.
    """
    ns = lance_namespace.connect("dir", {"root": str(tmp_path / "data")})
    ns.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    create_table(
        ns,
        StorageOptions(),
        TABLE_ID,
        table=_rows(0),
        root=str(tmp_path / "data"),
        mode="create",
        claims=judged(_registry(tmp_path), catalog_pool),
        holder="db$rows",
    )
    open_by_name(ns, StorageOptions(), TABLE_ID).insert(_rows(1))
    open_by_name(ns, StorageOptions(), TABLE_ID).create_branch(BRANCH, 2)
    for i in range(2, 6):
        open_by_name(ns, StorageOptions(), TABLE_ID).insert(_rows(i))
    for i in range(10, 14):
        open_by_name(ns, StorageOptions(), TABLE_ID, branch=BRANCH).insert(_rows(i))
    root = open_by_name(ns, StorageOptions(), TABLE_ID)
    root.tags.create("pinned", (BRANCH, 3))
    root.tags.create("release", (None, 4))
    root.create_branch(NESTED, (BRANCH, 5))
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


def _call(client: TestClient, verb: str, *, branch: str | None, retention_days: int | None = None) -> dict[str, Any]:
    suffix = f"?branch={branch}" if branch else ""
    bounds = {"retain_versions": 1, "retention_days": retention_days}
    response = client.post(f"/management/v1/table/db$rows/maintenance/{verb}{suffix}", json=bounds)
    assert response.status_code == 200, response.text
    return response.json()


def _versions(namespace: LanceNamespace, *, branch: str | None) -> set[int]:
    return {int(v["version"]) for v in open_by_name(namespace, StorageOptions(), TABLE_ID, branch=branch).versions()}


def _history(namespace: LanceNamespace, *, branch: str | None) -> dict[int, list[int]]:
    """The rows each version of the ref still reads.

    On a session of its own, since one that read a version before still answers it after its data file is gone.
    """
    dataset = lance.dataset(str(open_by_name(namespace, StorageOptions(), TABLE_ID).uri), session=lance.Session())
    versions = sorted(_versions(namespace, branch=branch))
    return {version: dataset.checkout_version((branch, version)).to_table()["id"].to_pylist() for version in versions}


@pytest.mark.parametrize(
    ("branch", "file_limit"),
    [
        pytest.param(None, version_retention.EXPLAIN_FILE_LIMIT, id="main"),
        pytest.param("main", version_retention.EXPLAIN_FILE_LIMIT, id="main-by-name"),
        pytest.param(BRANCH, version_retention.EXPLAIN_FILE_LIMIT, id="branch"),
        pytest.param(None, 1, id="main-when-lance-truncates-the-files-it-lists"),
    ],
)
def test_the_preview_offers_exactly_the_versions_the_run_deletes(
    client: TestClient, namespace: LanceNamespace, branch: str | None, file_limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run deletes nothing of the ref it was not asked about.

    Lance records main as null, so a request that names `main` has a case of its own. Lance shortens a long list of
    manifests in its explanation, and the preview then asks about each version alone.
    """
    monkeypatch.setattr(version_retention, "EXPLAIN_FILE_LIMIT", file_limit)
    other = None if branch == BRANCH else BRANCH
    before, elsewhere = _versions(namespace, branch=branch), _history(namespace, branch=other)

    preview = _call(client, "preview", branch=branch)
    run = _call(client, "run", branch=branch)

    deleted = before - _versions(namespace, branch=branch)
    assert _history(namespace, branch=other) == elsewhere, "the run reclaimed a ref it was not asked about"
    assert deleted, "the run reclaimed nothing, so agreeing with it proves nothing"
    assert sorted(preview["eligible_versions"]) == sorted(deleted), f"preview offered {sorted(preview['eligible_versions'])}, the run deleted {sorted(deleted)}"
    assert run["old_versions_removed"] == len(deleted)


def test_a_version_a_vended_credential_may_still_read_is_neither_offered_nor_deleted(client: TestClient, namespace: LanceNamespace) -> None:
    """Every version here was current a moment ago, and a vended credential lives longer than that."""
    vending = catalog_settings().model_copy(update={"vending_mode": "web_identity", "vending_ttl_seconds": 900})
    cast("FastAPI", client.app).dependency_overrides[request_settings] = lambda: vending
    before = _versions(namespace, branch=None)

    preview = _call(client, "preview", branch=None)
    run = _call(client, "run", branch=None)

    assert (preview["eligible_versions"], run["old_versions_removed"], _versions(namespace, branch=None)) == ([], 0, before)


def test_a_version_younger_than_the_retention_is_neither_offered_nor_deleted(client: TestClient, namespace: LanceNamespace) -> None:
    before = _versions(namespace, branch=None)

    preview = _call(client, "preview", branch=None, retention_days=1)
    run = _call(client, "run", branch=None, retention_days=1)

    assert (preview["eligible_versions"], run["old_versions_removed"], _versions(namespace, branch=None)) == ([], 0, before)


@pytest.mark.parametrize(("branch", "expected"), [(None, {"release": 4}), (BRANCH, {"pinned": 3})], ids=["main", "branch"])
def test_the_preview_names_only_the_tags_that_pin_this_ref(client: TestClient, branch: str | None, expected: dict[str, int]) -> None:
    """A tag on another ref keeps no version of this one."""
    preview = _call(client, "preview", branch=branch)

    assert preview["protected_tags"] == expected
