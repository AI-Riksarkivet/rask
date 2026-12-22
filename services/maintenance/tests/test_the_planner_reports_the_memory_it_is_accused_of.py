"""A table pass logs the readings that tell memory held by Python from memory held by native code.

If the process grows while `python_blocks` stays flat, native code holds the memory.
"""

import gc
import logging
from pathlib import Path
from uuid import uuid4

import lance
import pyarrow as pa
import pytest
from tests.postgres_server import PostgresDatabase

from lakehouse.database import Database
from lakehouse.lancekit.base_refs import normalise
from maintenance.core.config import MaintenanceSettings
from maintenance.services import table_pass
from maintenance.services.naming import TableIds
from maintenance.services.table_pass import TableTask, memory_readings, run_table_pass
from tests import seeding


#: These are compared with each other, so they must be read at the same moment and stand on one line.
_MEMORY_KEYS = frozenset({"lance_session_bytes", "lance_session_cap_bytes", "python_blocks", "rss_bytes"})


def test_the_pass_line_reports_every_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, maintenance_database: Database, catalog_database: PostgresDatabase
) -> None:
    control = tmp_path / "control"
    control.mkdir()
    settings = MaintenanceSettings(MAINTENANCE_CONTROL_ROOT=str(control))
    uri = str(tmp_path / "t.lance")
    lance.write_dataset(pa.table({"n": pa.array([1, 2], pa.int64())}), uri)
    uuid = str(uuid4())
    seeding.put_table(catalog_database.url, uuid, name="db$t", location=normalise(uri))
    named = TableIds(by_location={normalise(uri): "db$t"}, namespace_uuids={"db": str(uuid4())})
    monkeypatch.setattr(table_pass, "table_ids_of", lambda *_a, **_k: named)

    with caplog.at_level(logging.INFO, logger=table_pass.__name__):
        run_table_pass(TableTask(uuid=uuid, location=uri), settings, database=maintenance_database)

    (line,) = [record for record in caplog.records if record.getMessage() == "maintenance_table_pass"]
    missing = sorted(key for key in _MEMORY_KEYS if not isinstance(getattr(line, key, None), int))
    assert missing == [], f"the pass's line lost a reading: {missing}"


def test_two_readings_move_with_the_heap() -> None:
    """Python holds more at the second reading. If `python_blocks` stayed flat, the growth would be blamed on native code.

    The test holds floats, which the garbage collector does not track, so a count of tracked objects would miss them.
    """
    # A collection between the two readings would free what earlier tests left and could hide the growth.
    gc.collect()
    gc.disable()
    try:
        before = memory_readings()["python_blocks"]
        retained = [float(i) for i in range(50_000)]
        after = memory_readings()["python_blocks"]
    finally:
        gc.enable()

    assert after - before >= 50_000, f"the reading did not move ({before} -> {after}) while 50,000 floats were held"
    assert len(retained) == 50_000, "keep the reference alive until after the second reading"
