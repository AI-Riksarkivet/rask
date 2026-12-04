"""A table's own directories on its data bases, and the one rule for which of them ending the table deletes ([[LH-286]]).

A table spreading its fragments over approved data bases keeps them in a directory of its own beneath each base
([[LH-252]]). Its base record names the directory and a row of ``rask.data_directories`` holds it for the table, so no
other table writes or reads there (:mod:`lakehouse.records.table_rows`). Those bytes are the table's storage as much as
its root is, and once the record is forgotten no maintenance pass and no purge finds them again: both read a table's
directories off its record. So every path that ends a table with its bytes, the catalog's destructive drops and purging
cascades and maintenance's purge, deletes the table's directories before the record goes, and the table's row last
(:func:`delete_table_directories`, then :func:`lakehouse.records.base_registry.forget_base_record`).

ONLY A DIRECTORY THE TABLE HOLDS IS DELETED: a ``data`` entry on a plain base whose row names the table's uuid
(:func:`claimed_by`). A directory no row holds, or another table's, as an approved base itself is where a record was
written before [[LH-252]], is left to whoever's bytes it holds, and the table still ends. By uuid, never by name
([[LH-575]]): a table registered under a dropped table's name shares the name and none of its bytes. The directory rows
end with the table's row, so a retry of an ending that stopped before it still finds them.
"""

import logging
from functools import partial

from pydantic import BaseModel, ConfigDict

from lakehouse.database import Database
from lakehouse.lancekit.base_refs import key_uri
from lakehouse.records import table_rows
from lakehouse.records.base_registry import BaseRecord, BaseRegistry, BaseRole, RecordedBase, read_base_record
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.stored_objects import delete_objects, list_under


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
    """What one delete of a table's data directories took."""

    model_config = ConfigDict(frozen=True)

    files: int = 0
    bytes: int = 0


def recorded_directories(record: BaseRecord | None) -> list[RecordedBase]:
    """The table's own data directories, as its base record names them: ``data`` entries on a plain base."""
    if record is None:
        return []
    return [entry for entry in record.entries if entry.role is BaseRole.DATA and not entry.is_dataset_root]


def directory_uri(directory: RecordedBase) -> str:
    """Where ``directory`` is listed: its path in the store the record names."""
    return key_uri(directory.store, directory.path)


def claimed_by(database: Database, directory: RecordedBase, uuid: str) -> bool:
    """Whether the table ``uuid`` holds ``directory`` now: what maintenance may reclaim in, and what ending the table
    deletes. Blocking: asked from a thread, as a pass and an ending run.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.read_blocking(partial(table_rows.directory_holder, directory=directory.path)) == uuid


def directories_to_end(registry: BaseRegistry, database: Database, location: str, *, uuid: str) -> list[RecordedBase]:
    """The data directories ending the table ``uuid`` at ``location`` deletes; the record's others are left, logged.

    Raises:
        UnreadableBaseRecordError: The record exists and cannot be read.
        StorageError: The store refused a read, or did not answer it.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    directories = recorded_directories(read_base_record(registry, location))
    owned = [directory for directory in directories if claimed_by(database, directory, uuid)]
    if left := [directory.path for directory in directories if directory not in owned]:
        log.warning("data_directory_left_to_its_holder", extra={"location": location, "uuid": uuid, "directories": left})
    return owned


def delete_directories(directories: list[RecordedBase], storage_options: StorageOptions) -> Deleted:
    """Delete every object in ``directories`` by key, which writes no directory marker ([[LH-535]]).

    Raises:
        OSError: The store refused a delete; what was deleted before it stays deleted.
    """
    files = size = 0
    for directory in directories:
        uri = directory_uri(directory)
        held = list_under(uri, storage_options)
        delete_objects(uri, storage_options, [obj.path for obj in held])
        files += len(held)
        size += sum(obj.size for obj in held)
    return Deleted(files=files, bytes=size)


def delete_table_directories(registry: BaseRegistry, database: Database, location: str, *, uuid: str, storage_options: StorageOptions) -> Deleted:
    """Delete the data directories the table ``uuid`` at ``location`` holds, leaving the record that names them.

    For a path whose commit point comes after the delete, so a failure leaves the table, and its record, to the retry.

    Raises:
        UnreadableBaseRecordError: The record exists and cannot be read.
        OSError: The store refused a delete.
        StorageError: The store refused a read, or did not answer it.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return delete_directories(directories_to_end(registry, database, location, uuid=uuid), storage_options)
