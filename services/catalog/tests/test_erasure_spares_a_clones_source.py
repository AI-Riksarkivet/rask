"""An erasure never drops a registered clone's tag on its source, and stays open while the tag holds the subject.

A shallow clone reads its source's data files where they are (``lance_docs/lance/format/table/layout.md`` "Shallow
Clone"), and the catalog keeps the version a registered clone reads by a tag it takes on the source (ADR 0198 §1,
:mod:`lakehouse.records.clone_sources`). Dropping that tag would let a cleanup take files the clone has no other copy of, so the
verification keeps it, names it ``held``, and the obligation stays open until the clone ends: the clone holds the
subject too, which is its own surface ([[LH-263]]). The job here rewrites the source (the conftest's ``ErasureJob``); the
tag keeps the version the clone reads while the source's own history is reclaimed.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import lance
import lance_namespace
import pytest
from erasure_rig import PREDICATE, SUBJECT, erasure_doors, rows
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest, LanceNamespace
from tables_by_name import open_by_name

from catalog.core.identifiers import with_minted_uuid
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.records import clone_sources
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.catalog_settings import catalog_settings
from tests.door_tables import judged


@pytest.fixture
def namespace(tmp_path: Path, catalog_pool: Database) -> LanceNamespace:
    """A table and, beside it, a shallow clone that resolves its files through the table's."""
    ns = lance_namespace.connect("dir", {"root": str(tmp_path / "data")})
    ns.create_namespace(CreateNamespaceRequest(id=["db"], properties=with_minted_uuid(None)))
    create_table(
        ns,
        StorageOptions(),
        ["db", "subjects"],
        table=rows(SUBJECT, "bob"),
        root=str(tmp_path / "data"),
        mode="create",
        control=ControlRoot(control_root=str(tmp_path / "control")),
        claims=judged(ControlRoot(control_root=str(tmp_path / "control")), catalog_pool),
        holder="db$subjects",
    )
    open_by_name(ns, StorageOptions(), ["db", "subjects"]).insert(rows("carol"))
    source = open_by_name(ns, StorageOptions(), ["db", "subjects"])
    clone = str(tmp_path / "data" / "clone.lance")
    source.shallow_clone(clone, (None, None))
    # The tag the register door takes on the source for the clone, at the version the clone reads.
    source.tags.create(clone_sources.tag_of(clone), source.version)
    return ns


@pytest.fixture
def client(namespace: LanceNamespace, tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(erasure_doors(namespace, catalog_settings(LANCE_CONTROL_ROOT=str(tmp_path / "control")))) as test_client:
        yield test_client


def test_the_door_leaves_a_clones_source_readable_through_the_clone(client: TestClient, namespace: LanceNamespace, tmp_path: Path, erasure_job: Any) -> None:  # noqa: ANN401 — conftest.ErasureJob
    recorded = client.post("/management/v1/table/db$subjects/erasure", json={"predicate": PREDICATE})
    assert recorded.status_code == 202, recorded.text
    erasure_job(open_by_name(namespace, StorageOptions(), ["db", "subjects"]).uri, PREDICATE).run()

    response = client.post(f"/management/v1/table/db$subjects/erasure/{recorded.json()['obligation_id']}/verify", json={"predicate": PREDICATE})

    assert response.status_code == 200, response.text
    verification = response.json()
    clone = str(tmp_path / "data" / "clone.lance")
    outcomes = {s["surface"]: s["outcome"] for s in verification["report"]["surfaces"]}
    assert outcomes[f"tag:{clone_sources.tag_of(clone)}"] == "held"
    assert (outcomes["compact:main"], outcomes["history:main"]) == ("clean", "reclaimed")
    assert sorted(lance.dataset(clone).to_table().column("pii").to_pylist()) == ["alice", "bob", "carol"]
    assert verification["obligation"]["state"] == "open"
