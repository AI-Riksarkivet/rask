"""The directories a table keeps data in outside its own location, and which of them go when the table is deleted.

The order of a deletion is the directories, then the table's base record, then its row. The record names the directories,
so bytes left there after it is gone are never found again.

A directory is deleted only where its row in `rask.data_directories` holds the table's uuid. A name would not do, since a
later table may have the name of a dropped one.
"""

import logging
from functools import partial

from pydantic import BaseModel, ConfigDict

from lakehouse.database import Database
from lakehouse.lancekit.base_refs import key_uri
from lakehouse.records import table_rows
from lakehouse.records.base_registry import BaseRecord, BaseRole, RecordedBase, read_base_record
from lakehouse.storage.errors import BucketNotFoundError
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.stored_objects import delete_objects, list_under
from lakehouse.table_paths import store_place


__all__ = [
    "Deleted",
    "claimed_by",
    "delete_directories",
    "delete_table_directories",
    "directories_to_end",
    "directory_uri",
    "recorded_directories",
]


log = logging.getLogger(__name__)


class Deleted(BaseModel):
    """How much was deleted."""

    model_config = ConfigDict(frozen=True)

    files: int = 0
    bytes: int = 0


def recorded_directories(record: BaseRecord | None) -> list[RecordedBase]:
    """The data directories a base record names, whether the table holds them or not."""
    if record is None:
        return []
    return [entry for entry in record.entries if entry.role is BaseRole.DATA and not entry.is_dataset_root]


def directory_uri(directory: RecordedBase) -> str:
    """The directory's place, for the functions of `lakehouse.storage`."""
    return store_place(key_uri(directory.store, directory.path))


def claimed_by(database: Database, directory: RecordedBase, uuid: str) -> bool:
    """Whether the table holds the directory, so that files in it may be deleted for the table. Blocks.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.read_blocking(partial(table_rows.directory_holder, directory=directory.path)) == uuid


def directories_to_end(database: Database, location: str, *, uuid: str) -> list[RecordedBase]:
    """The data directories to delete with the table. Those its record names but it does not hold are logged and left.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    directories = recorded_directories(read_base_record(database, location))
    owned = [directory for directory in directories if claimed_by(database, directory, uuid)]
    if left := [directory.path for directory in directories if directory not in owned]:
        log.warning("data_directory_left_to_its_holder", extra={"location": location, "uuid": uuid, "directories": left})
    return owned


def delete_directories(directories: list[RecordedBase], storage_options: StorageOptions) -> Deleted:
    """Delete every object in the directories. One whose bucket the store says does not exist holds none.

    Raises:
        OSError: The store refused a delete; what was deleted before it stays deleted.
    """
    files = size = 0
    for directory in directories:
        uri = directory_uri(directory)
        try:
            held = list_under(uri, storage_options)
        except BucketNotFoundError:
            continue
        delete_objects(uri, storage_options, [obj.path for obj in held])
        files += len(held)
        size += sum(obj.size for obj in held)
    return Deleted(files=files, bytes=size)


def delete_table_directories(database: Database, location: str, *, uuid: str, storage_options: StorageOptions) -> Deleted:
    """Delete the data directories the table holds, and keep the record that names them, so that a failure can be retried.

    Raises:
        OSError: The store refused a delete.
        StorageError: The store refused a listing, or did not answer it.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return delete_directories(directories_to_end(database, location, uuid=uuid), storage_options)
