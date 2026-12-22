"""A version whose operation pylance has no class for stays in the commit log, with its operation null.

pylance reads such an operation as its abstract `BaseOperation`, a name Lance never recorded.
"""

from pathlib import Path
from typing import Any, cast

import lance
import pyarrow as pa
import pytest

from catalog.services.table_claims import DoorTable, ResolvedTable
from catalog.services.tables import versions
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import judged, record_judge


@pytest.fixture
def compacted(tmp_path: Path, catalog_pool: Database) -> DoorTable:
    """A compacted table. Lance commits a compaction as two versions, the first an operation pylance has no class for."""
    uri = str(tmp_path / "t.lance")
    lance.write_dataset(pa.table({"id": [1]}), uri)
    for value in (2, 3, 4):
        lance.write_dataset(pa.table({"id": [value]}), uri, mode="append")
    lance.dataset(uri).optimize.compact_files()
    store = ControlRoot(control_root=str(tmp_path / "control"))
    return DoorTable(
        cast(Any, None),
        judged(store, catalog_pool),
        ResolvedTable(segments=["db", "t"], location=uri),
        judge=record_judge(catalog_pool),
        file_commit=None,
        database=catalog_pool,
        originator=None,
    )


def _history(table: DoorTable) -> dict[int, Any]:
    rows = versions.table_history(table, StorageOptions()).rows
    return {int(row["version"]): row["operation"] for row in rows}


def test_an_operation_the_binding_cannot_name_is_reported_null(compacted: DoorTable) -> None:
    operations = _history(compacted)

    assert operations[5] is None, (
        "the version a compaction commits before its Rewrite has no operation this binding can name, so "
        "the log must leave the field null — the same answer it already gives for a transaction it cannot "
        "read — rather than reporting the name of the abstract base class"
    )
