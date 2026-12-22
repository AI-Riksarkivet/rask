"""Decides whether a dropped object may be released, purged and ended after its deadline.

The three steps come in this order, each asked for by maintenance and checked here:

1. Release: the object's grants are revoked and the people who held them are told. An undrop is refused from then on.
2. Purge: a table's bytes are deleted, with a credential vended for that table alone (`scope_of`).
3. End: the object's records are deleted, once its bytes are gone.

A purge before the release would take people's access away without telling them. The checks read only the catalog's own
database and the store, never anything the caller sends, and refuse a record whose location another table holds.

A function that takes `settings` or `database` blocks, so call it from a worker thread.
"""

from typing import Final

from lance_namespace import NamespaceNotFoundError, TableNotFoundError
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.config import CatalogStore
from catalog.core.vending import ReclaimScope
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import decoded_segments, key_uri, store_of
from lakehouse.records import clone_sources, table_rows, trash
from lakehouse.records.control_prefixes import CONTROL_PREFIXES
from lakehouse.records.data_directories import directories_to_end, directory_uri
from lakehouse.records.table_rows import TableRow
from lakehouse.records.trash import TrashKind, TrashRecord
from lakehouse.storage.stored_objects import list_under
from lakehouse.table_paths import objects_at


_UNRELEASED: Final = "the record is not released yet: its grants go, told to each person who held one, at the release"


async def read_record(session: AsyncSession, kind: TrashKind, uuid: str) -> TrashRecord:
    """The trash record of an object.

    Raises:
        TableNotFoundError: No trashed table holds that uuid.
        NamespaceNotFoundError: No trashed namespace holds that uuid.
    """
    record = await trash.get(session, uuid, kind=kind)
    if record is not None:
        return record
    if kind == "namespace":
        raise NamespaceNotFoundError(f"no trashed namespace holds the uuid {uuid}")
    raise TableNotFoundError(f"no trashed table holds the uuid {uuid}")


def _settling(record: TrashRecord) -> str | None:
    """Why the record must wait for a drop or undrop that is still under way, or `None`."""
    if record.owed_step is None:
        return None
    return f"a {record.owed_step} of the object is still settling; the catalog completes or withdraws it within its lease"


async def place_holder(session: AsyncSession, record: TrashRecord) -> TableRow | None:
    """The table that holds the record's location now, or `None` where no table does or the record has no location."""
    if not record.location:
        return None
    return await table_rows.at_path(session, record.location)


def vend_refusal(record: TrashRecord, holder: TableRow | None, *, kind: TrashKind, uuid: str) -> str | None:
    """Why no credential to delete the record's bytes may be vended, or `None` where it may."""
    location = record.location
    if kind != "table" or not location:
        return "the record names no bytes, so no session deletes anything of it; end it once it is released"
    if (settling := _settling(record)) is not None:
        return settling
    if (misplaced := _place_refusal(location, holder, uuid=uuid)) is not None:
        return misplaced
    if not record.past_deadline():
        return "the record is short of its deadline, so its bytes are still an undrop's to restore"
    if not record.is_released:
        return _UNRELEASED
    return None


def clone_refusal(settings: CatalogStore, record: TrashRecord) -> str | None:
    """Why a released table's bytes must stay, or `None`. A registered clone that reads its files keeps them.

    Raises:
        OSError: The store refused, or could not be reached for, the listing of the table's tags.
    """
    if readers := clone_sources.clones_reading(record.location, settings.storage_options()):
        return f"{len(readers)} registered clone(s) read the table's files; its bytes go once those clones are dropped or deregistered"
    return None


def end_refusal(settings: CatalogStore, database: Database, record: TrashRecord, *, holder: TableRow | None, kind: TrashKind, uuid: str) -> str | None:
    """Why the object's records may not be deleted yet, or `None` where they may.

    Raises:
        OSError: The store refused, or could not be reached for, a listing.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    location = record.location
    if location and kind == "namespace":
        return f"a namespace's record names no bytes, and this one names the location {location!r}"
    if (settling := _settling(record)) is not None:
        return settling
    if not record.past_deadline():
        return "the record is short of its deadline, so it is still an undrop's"
    if not record.is_released:
        return _UNRELEASED
    if not location:
        return None
    if (misplaced := _place_refusal(location, holder, uuid=uuid)) is not None:
        return misplaced
    if held := _objects_held(settings, database, record, uuid=uuid):
        return f"its place still holds {held} object(s); the purge deletes them first"
    return None


def release_refusal(record: TrashRecord) -> str | None:
    """Why the object's grants may not be revoked yet, or `None` where they may."""
    if (settling := _settling(record)) is not None:
        return settling
    if record.past_deadline():
        return None
    return f"the record is short of its deadline {record.expires_at}, so it is still an undrop's"


def scope_of(database: Database, record: TrashRecord, *, uuid: str) -> ReclaimScope:
    """What the purge of a table may delete: its location, and the data directories its row names.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    location = record.location
    directories = directories_to_end(database, location, uuid=uuid)
    return ReclaimScope(location=location, data_directories=tuple(key_uri(directory.store, directory.path) for directory in directories))


def _place_refusal(location: str, holder: TableRow | None, *, uuid: str) -> str | None:
    """Why `location` may not be deleted as the trashed table's own, or `None`.

    It must lie below the root of a bucket, outside the catalog's control prefixes, and belong to the table's row.
    """
    segments = decoded_segments(location)
    if segments is None or (store_of(location) != "file" and len(segments) < 2):
        return f"the record's location {location!r} names no single place below a store root"
    if crossed := sorted(CONTROL_PREFIXES.intersection(segments)):
        return f"the record's location {location!r} crosses the control prefix(es) {crossed}"
    if holder is None:
        return f"no table's row holds {location!r}, so nothing shows the place is the trashed table's own"
    if holder.uuid != uuid:
        return f"another table's row holds {location!r}, so the place is not this record's"
    return None


def _objects_held(settings: CatalogStore, database: Database, record: TrashRecord, *, uuid: str) -> int:
    """The number of objects left at the record's location and in its data directories."""
    so = settings.storage_options()
    location = record.location
    directories = directories_to_end(database, location, uuid=uuid)
    return len(objects_at(location, so)) + sum(len(list_under(directory_uri(directory), so)) for directory in directories)
