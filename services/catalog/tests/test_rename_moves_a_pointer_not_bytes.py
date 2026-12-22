"""A rename moves a table's row in `__manifest` and leaves its files where they are.

The directory keeps the old name in its path, which nothing resolves by. Copying the dataset would take as long as the
table is large, inside one request.
"""

from pathlib import Path

import lance
import pyarrow as pa
import pytest
from lance_namespace import (
    CreateNamespaceRequest,
    DeclareTableRequest,
    DescribeTableRequest,
    InvalidInputError,
    connect,
)

from catalog.services.tables import rename
from lakehouse.database import Database
from lakehouse.storage.options import StorageOptions
from tests.door_tables import held_and_resolved
from tests.postgres_server import PostgresDatabase


def _namespace(tmp_path: Path):  # noqa: ANN202 - LanceNamespace, no exported protocol
    ns = connect("dir", {"root": str(tmp_path)})
    ns.create_namespace(CreateNamespaceRequest(id=["ns1"]))
    return ns


def _written(ns, segments: list[str], *, appends: int = 2) -> str:  # noqa: ANN001
    """Write a table of several versions, and answer its location."""
    location = ns.declare_table(DeclareTableRequest(id=segments)).location
    lance.write_dataset(pa.table({"id": pa.array([1, 2, 3], pa.int64())}), location)
    for i in range(appends):
        lance.write_dataset(pa.table({"id": pa.array([10 + i], pa.int64())}), location, mode="append")
    return location


def test_renaming_across_namespaces_still_moves_no_bytes(tmp_path: Path, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    """A table's directory is named after its namespace too, and still stays where it is."""
    ns = _namespace(tmp_path)
    ns.create_namespace(CreateNamespaceRequest(id=["ns2"]))
    source = _written(ns, ["ns1", "old"])

    new_segments, location = rename.rename_table(
        ns,
        held_and_resolved(ns, catalog_pool, postgres_database.url, ["ns1", "old"]),
        "moved",
        new_namespace_id=["ns2"],
        so=StorageOptions(),
        database=catalog_pool,
        root=str(tmp_path),
    )

    assert new_segments == ["ns2", "moved"]
    assert location == source


def test_a_v1_root_table_is_refused_rather_than_copied(tmp_path: Path, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    """A root table is found by its directory, `<name>.lance`, so renaming one means moving its files."""
    ns = connect("dir", {"root": str(tmp_path)})
    _written(ns, ["roottable"])

    with pytest.raises(InvalidInputError, match="(?i)root"):
        rename.rename_table(
            ns,
            held_and_resolved(ns, catalog_pool, postgres_database.url, ["roottable"]),
            "renamed",
            new_namespace_id=None,
            so=StorageOptions(),
            database=catalog_pool,
            root=str(tmp_path),
        )


def test_a_failed_registration_puts_the_source_back(tmp_path: Path, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    """The source's name goes first, so without this a failed rename would leave the table reachable by no name."""
    ns = _namespace(tmp_path)
    source = _written(ns, ["ns1", "keepme"])

    original = ns.register_table

    def _explode_on_the_destination(request: object) -> object:
        # Only the destination fails, as when a racing rename takes the name: putting the source back registers a table too.
        if list(getattr(request, "id", [])) == ["ns1", "newname"]:
            raise RuntimeError("register refused")
        return original(request)

    ns.register_table = _explode_on_the_destination
    try:
        with pytest.raises(RuntimeError, match="register refused"):
            rename.rename_table(
                ns,
                held_and_resolved(ns, catalog_pool, postgres_database.url, ["ns1", "keepme"]),
                "newname",
                new_namespace_id=None,
                so=StorageOptions(),
                database=catalog_pool,
                root=str(tmp_path),
            )
    finally:
        ns.register_table = original

    assert ns.describe_table(DescribeTableRequest(id=["ns1", "keepme"])).location == source, "a failed rename left the table reachable by no id at all"


def test_a_branched_table_renames_because_nothing_moves(tmp_path: Path, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    """A branch names its source's root by absolute path, so moving the files would break every branch."""
    ns = _namespace(tmp_path)
    source = _written(ns, ["ns1", "branched"])
    lance.dataset(source).create_branch("b1")
    before = lance.dataset(source).branches.list()

    new_segments, location = rename.rename_table(
        ns,
        held_and_resolved(ns, catalog_pool, postgres_database.url, ["ns1", "branched"]),
        "renamed",
        new_namespace_id=None,
        so=StorageOptions(),
        database=catalog_pool,
        root=str(tmp_path),
    )

    assert new_segments == ["ns1", "renamed"]
    assert location == source, "the rename relocated a branched dataset"
    assert lance.dataset(location).branches.list() == before, "the branch listing changed under a pointer move"
    assert ns.describe_table(DescribeTableRequest(id=new_segments)).location == source
