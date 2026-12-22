"""The storage walk lists each table's directory and nothing inside it."""

from pathlib import Path

import lance
import pyarrow as pa
import pyarrow.fs as pafs

from maintenance.services.discovery import discover_datasets


def test_the_walk_lists_a_tables_root_and_none_of_its_branches(tmp_path: Path) -> None:
    """A branch is a dataset of its own on disk. Listed by itself, it would be reported as a table the catalog does not know."""
    location = tmp_path / "bkt" / "t.lance"
    lance.write_dataset(pa.table({"id": [1, 2]}), str(location))
    for name in ("a", "a/b"):
        lance.dataset(str(location)).create_branch(name)
    fs = pafs.SubTreeFileSystem(str(tmp_path), pafs.LocalFileSystem())

    discovered = discover_datasets(fs, "bkt").uris

    assert discovered == ["s3://bkt/t.lance"]
