"""A write's event stamps the physical Lance URI its read-back opened, and only one it opened.

`emit_measured_write`, the trailer every catalog write door goes through, reads the committed version and schema back in
one open, and the location is an attribute of that same handle, so the `dataSource` facet cannot disagree with the
version stamped beside it. A reader of the event (reconcile, maintenance's event lane) resolves the table by that URI.
What the insert door stamps is pinned end to end by
`tests/integration/test_a_write_event_names_the_table_its_request_proved.py`; this module holds the trailer's other branch.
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
    """`UuidReader`'s whole signature: a table resolves to the uuid a door passes in, else none."""

    async def table(self, segments: list[str], *, location: str | None = None, uuid: str | None = None) -> DatasetUuids:
        return DatasetUuids(table_uuid=uuid)

    async def branch_identifier(self, segments: list[str], branch: str) -> str | None:
        return None


def test_a_readback_that_could_not_open_the_dataset_stamps_no_uri(tmp_path: Path, catalog_pool: Database) -> None:
    """The write is already committed when the trailer runs, so a failed read-back weakens the event rather than failing
    the request, and a `dataSource` facet naming a path nobody opened would send a reader to the wrong object. The
    location holds no dataset, so the real read-back's open fails."""

    from catalog.api import lineage_deps

    segments = ["db", "t"]
    table = DoorTable(
        create_autospec(LanceNamespace, instance=True),
        TableClaims(control_root=str(tmp_path), database=catalog_pool),
        ResolvedTable(segments=segments, location=str(tmp_path / "abc12345_db$t")),
        judge=record_judge(catalog_pool),
        file_commit=None,
        database=catalog_pool,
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

    assert [write["source_uri"] for write in recorder.writes] == [None]
