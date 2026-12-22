"""Releases what a registered clone holds when the clone ends, even if the request that ended it stopped halfway.

A clone holds a tag on each of its sources. The door that ends the clone files an ending that names them, in the
transaction that marks the clone's row. It then releases the tags and removes the ending last. A door whose native call
failed leaves its ending, because it cannot tell whether the clone's row went. `finish` completes or removes that ending
later, asked by maintenance every hour, and decides on its own reads.

Every function but `listing` blocks, so call it from a worker thread.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from functools import partial
from typing import Final

from lance_namespace import (
    ConcurrentModificationError,
    InternalError,
    InvalidTableStateError,
    ServiceUnavailableError,
    TableNotFoundError,
)
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.config import CatalogStore
from catalog.services import clone_ending_records, object_endings, request_lease
from catalog.services.clone_ending_records import CloneEnding, EndingIntent, FiledEnding
from lakehouse.database import Database
from lakehouse.problems.ns_errors import TransactionRolledBackError
from lakehouse.records import base_registry, clone_sources, table_rows
from lakehouse.storage import objectfs
from lakehouse.storage.options import StorageOptions
from lakehouse.table_paths import store_place


log = logging.getLogger(__name__)

#: The age at which an ending whose clone still exists is removed. Until then the door that filed it may be at work.
STANDING_BOUND: Final = timedelta(days=1)

_STILL_ENDING: Final = (
    "a clone's hold at this location is still being released: the end of the clone registered here before has not "
    "finished, and maintenance's hourly audit finishes it; register again once it has"
)

#: What the store raises when a tag or a dataset could not be read or written.
_UNREAD: Final = (OSError, ValueError)


class FinishOutcome(BaseModel):
    """What one finish did."""

    #: The clone's canonical id.
    table: str
    uuid: str | None = None
    #: The sources a tag was released on.
    released: list[str] = Field(default_factory=list)
    #: Whether the clone still exists and keeps its tags.
    kept: bool = False


class _Refused(Exception):
    """The ending must stay, for the reason given."""


def intent_for(database: Database, location: str, *, table: str, forget_record: bool, door: str) -> EndingIntent | None:
    """The ending to file before `table` is ended, or `None` where the table is not a clone.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer a read of the clone's base record or its row.
    """
    sources = base_registry.clone_source_locations(base_registry.read_base_record(database, location))
    if not sources:
        return None
    held = database.read_blocking(partial(table_rows.at_path, location=location))
    uuid = held.uuid if held is not None and held.name == table else None
    return EndingIntent(location=location, table=table, uuid=uuid, sources=sources, forget_record=forget_record, door=door)


def files(intent: EndingIntent) -> Callable[[AsyncSession, str], Awaitable[FiledEnding]]:
    """A function that files `intent` in the transaction marking the clone's row, given that session and a request's token."""

    async def filing(session: AsyncSession, by: str) -> FiledEnding:
        return await clone_ending_records.file(session, intent, filing=by)

    return filing


def clear_ending(database: Database, ending: FiledEnding) -> None:
    """Remove an ending whose tags its door has released. A failure is logged, and a later `finish` removes it."""
    try:
        database.write_blocking(partial(clone_ending_records.remove, ending=ending))
    except (ServiceUnavailableError, InternalError, TransactionRolledBackError) as exc:
        log.warning("clone_ending_left_standing", extra={"location": ending.location, "error": f"{type(exc).__name__}: {exc}"[:300]})


def refuse_registration_while_ending(database: Database, location: str) -> None:
    """Refuse to register a table where an earlier clone's ending is not finished.

    Tags are named after the clone's location, so finishing the old ending would release the tags of a new clone there.
    Call this once the registration has claimed the location. An ending filed later is then the new table's own.

    Raises:
        ConcurrentModificationError: There is an ending at the location (409, code 14).
        ServiceUnavailableError: The catalog's database did not answer.
    """
    if database.read_blocking(partial(clone_ending_records.stands_at, location=location)):
        log.warning("register_refused_clone_ending", extra={"location": location})
        raise ConcurrentModificationError(_STILL_ENDING)


async def listing(database: Database) -> list[CloneEnding]:
    """Every unfinished ending, oldest first.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    async with database.reading() as session:
        return await clone_ending_records.standing(session)


def finish(settings: CatalogStore, database: Database, *, digest: str, filing: str, token: str) -> FinishOutcome:
    """Release what the clone of an ending held, and remove the ending.

    One finish at a time holds an ending, for `request_lease.LEASE`. The ending stays on every error, and a later finish
    can take it over once that time has passed.

    Raises:
        TableNotFoundError: There is no such ending (404, code 4).
        InvalidTableStateError: The ending is younger than the lease, another finish holds it, another table holds the
            location, or the clone still exists (409, code 19).
        ConcurrentModificationError: Another finish took the ending over first (409, code 14).
        ServiceUnavailableError: The store or the database did not answer.
    """
    found = database.read_blocking(partial(clone_ending_records.read, digest=digest, filing=filing))
    if found is None:
        raise TableNotFoundError(f"no clone's ending stands under {digest}/{filing}")
    ending = found.ending
    if found.at - ending.filed_at < request_lease.LEASE:
        raise InvalidTableStateError(f"the ending was filed less than {request_lease.LEASE} ago, so the door that filed it may still be acting")
    if ending.finishing is not None and found.at - ending.finishing.at < request_lease.LEASE:
        raise InvalidTableStateError("another finish is acting on the ending")
    if not database.write_blocking(partial(clone_ending_records.take_over, read_as=found, token=token)):
        raise ConcurrentModificationError("another finish took the ending over first")
    try:
        outcome = _finished(settings, database, found=found, token=token)
    except _Refused as refused:
        raise InvalidTableStateError(str(refused)) from None
    except _UNREAD as exc:
        log.error("clone_ending_unfinished", extra={"location": ending.location, "error": f"{type(exc).__name__}: {exc}"[:300]})
        raise ServiceUnavailableError(f"the ending could not be finished, and stands for the next finish: {type(exc).__name__}") from exc
    log.info(
        "clone_ending_finished",
        extra={"location": ending.location, "table": ending.table, "door": ending.door, "released": outcome.released, "kept": outcome.kept},
    )
    return outcome


def _finished(settings: CatalogStore, database: Database, *, found: clone_ending_records.EndingRead, token: str) -> FinishOutcome:
    """Decide from the row that holds the location what to release, release it, and remove the ending last.

    Raises:
        _Refused: Another table holds the location, or the clone still exists and the ending is younger than
            `STANDING_BOUND`.
    """
    ending = found.ending
    destroyed = False
    held = database.read_blocking(partial(table_rows.at_path, location=ending.location))
    if held is not None:
        if not ending.names(held.uuid, held.name):
            raise _Refused("another table holds the clone's location now; its registration refuses itself while the ending stands")
        # A destroying drop marked the row, so nothing reads the clone again. Bytes that are still there wait for the
        # purge with their base record and row. If they are gone, the drop stopped after deleting them.
        if held.residue:
            if _bytes_stand(ending.location, settings.storage_options()):
                return release_the_tags(settings, database, ending, by=token)
            destroyed = True
        elif ending.door == clone_ending_records.REGISTRATION:
            return _settle_a_registration(settings, database, ending, token=token)
        elif found.at - ending.filed_at < STANDING_BOUND:
            raise _Refused("the clone still stands at its location: its door never removed it, or is still at work")
        else:
            # The door never removed the clone, whose own end will release its tags.
            _remove(database, ending, by=token)
            return FinishOutcome(table=ending.table, uuid=ending.uuid, kept=True)
    return FinishOutcome(table=ending.table, uuid=ending.uuid, released=_release_its_holds(settings, database, ending, destroyed=destroyed, token=token))


def _release_its_holds(settings: CatalogStore, database: Database, ending: CloneEnding, *, destroyed: bool, token: str) -> list[str]:
    """Release everything the clone held and return the sources a tag was released on.

    The ending goes last, so a failure before it leaves the rest to the next finish.
    """
    so = settings.storage_options()
    released = clone_sources.release_all(ending.sources, clone_location=ending.location, storage_options=so)
    if ending.forget_record and not _bytes_stand(ending.location, so):
        base_registry.forget_base_record(database, ending.location, uuid=ending.uuid, storage_options=so)
    if destroyed and ending.uuid is not None:
        object_endings.end_a_destroyed_table(database, uuid=ending.uuid)
    _remove(database, ending, by=token)
    return released


def release_the_tags(settings: CatalogStore, database: Database, ending: FiledEnding, *, by: str | None = None) -> FinishOutcome:
    """Release the clone's tags and remove the ending, but keep the clone's base record and row.

    Args:
        settings: Where the store's credentials come from.
        database: The catalog's database.
        ending: The ending whose tags are released.
        by: The token of the finish that holds the ending. The ending is then removed only while that finish holds it.

    Raises:
        OSError: A tag could not be released; the ending stays.
        ServiceUnavailableError: The catalog's database did not answer the removal; the ending stays.
    """
    released = clone_sources.release_all(ending.sources, clone_location=ending.location, storage_options=settings.storage_options())
    _remove(database, ending, by=by)
    return FinishOutcome(table=ending.table, uuid=ending.uuid, released=released)


def _settle_a_registration(settings: CatalogStore, database: Database, ending: CloneEnding, *, token: str) -> FinishOutcome:
    """Settle the ending a registration left, where the registered clone still exists.

    If the clone's base record names every source of the ending, the clone's own end will release those tags. If it names
    fewer, the registration stopped before it wrote the record, and nothing else would release them.
    """
    record = base_registry.read_base_record(database, ending.location)
    recorded = {clone_sources.location_digest(source) for source in base_registry.clone_source_locations(record)}
    if {clone_sources.location_digest(source) for source in ending.sources} <= recorded:
        _remove(database, ending, by=token)
        return FinishOutcome(table=ending.table, uuid=ending.uuid, kept=True)
    return release_the_tags(settings, database, ending, by=token)


def _remove(database: Database, ending: FiledEnding, *, by: str | None) -> None:
    """Remove the ending, or leave it where another finish has taken it over."""
    if not database.write_blocking(partial(clone_ending_records.remove, ending=ending, by=by)):
        log.info("clone_ending_taken_over", extra={"location": ending.location, "filing": ending.filing})


def _bytes_stand(location: str, so: StorageOptions) -> bool:
    """Whether there is still a dataset at the location.

    The base record must go exactly when the bytes are gone. A record left behind would allow its bases to the next table
    registered at the location. The filing door's intent does not settle it, since its drop may have failed.
    """
    return objectfs.is_lance_dataset_root(store_place(location), so)
