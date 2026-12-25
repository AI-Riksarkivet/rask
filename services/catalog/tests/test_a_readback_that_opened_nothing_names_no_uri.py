"""Where the location holds no dataset, the read of a committed version answers the version alone and does not raise.

The commit stands, so its request must not fail. A reader of the event finds the table by the URI, so one nobody opened
could send it to the wrong object.
"""

from pathlib import Path

from catalog.services.tables.versions import CommitReadback, read_version_and_schema
from lakehouse.database import Database
from lakehouse.storage.options import StorageOptions
from tests.door_tables import record_judge


def test_a_readback_that_could_not_open_the_dataset_names_no_uri(tmp_path: Path, catalog_pool: Database) -> None:
    location = str(tmp_path / "abc12345_db$t")

    readback = read_version_and_schema(location, StorageOptions(), ["db", "t"], judge=record_judge(catalog_pool), pin_version=4, branch=None)

    assert readback == CommitReadback(version=4, schema_fields=[], uri=None)
