"""A write's event names the physical Lance URI only when the read-back after the commit opened it.

A reader of the event finds the table by that URI, so one nobody opened could send it to the wrong object.
"""

import asyncio
from pathlib import Path
from typing import Any, cast
from unittest.mock import create_autospec

from lance_namespace import LanceNamespace

from catalog.services.table_claims import DoorTable, ResolvedTable, TableClaims
from lakehouse.database import Database
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.storage.options import StorageOptions
from tests.door_tables import record_judge
from tests.lineage_emitter_double import LineageEmitterDouble


class _NoUuids:
    """A `UuidReader` that knows no table's uuid but the one a door passes in."""

    async def table(self, segments: list[str], *, location: str | None = None, uuid: str | None = None) -> DatasetUuids:
        return DatasetUuids(table_uuid=uuid)

    async def branch_identifier(self, segments: list[str], branch: str) -> str | None:
        return None


def test_a_readback_that_could_not_open_the_dataset_stamps_no_uri(tmp_path: Path, catalog_pool: Database) -> None:
    """The write is already committed, so a failed read-back must not fail the request.

    The location holds no dataset, so the read-back's open fails.
    """

    from catalog.api import lineage_deps

    segments = ["db", "t"]
    table = DoorTable(
        create_autospec(LanceNamespace, instance=True),
        TableClaims(control_root=str(tmp_path), database=catalog_pool),
        ResolvedTable(segments=segments, location=str(tmp_path / "abc12345_db$t")),
        judge=record_judge(catalog_pool),
        file_commit=None,
        database=catalog_pool,
        originator=None,
    )
    recorder = LineageEmitterDouble()
    asyncio.run(
        lineage_deps.emit_measured_write(
            cast(Any, recorder),
            segments,
            table=table,
            so=StorageOptions(),
            token=None,
            operation="insert",
            pin_version=4,
            branch=None,
            uuids=_NoUuids(),
        )
    )

    assert [(write["version"], write["source_uri"]) for write in recorder.writes] == [(4, None)]
