"""A clone's ending, filed by the door that ends it and finished on the catalog's own reads (ADR 0198 §1).

Every door that ends a registered clone (deregister, a destructive drop, a namespace's destroying cascade and a warehouse
cascade) files the clone's ending in the transaction that marks the clone's row (:func:`intent_for`, :func:`files`),
naming what the clone holds: its tag on each source its base record names, and its location's claim, so a mark refused
files nothing and a mark landed cannot stand without it. A destructive drop and a destroying cascade mark it through
``tables.destroy.destroy_table``'s ``before_removal``, once every judgement of the drop has passed; a deregister and a
warehouse cascade before their first ``__manifest`` call. The door releases the holds as before and removes the ending
last (:func:`clear_ending`). A door whose native call failed leaves the ending, whatever the failure: a describe cannot
tell the clone's row from one the same name registered at the location since, so no door judges whether its row went,
and :func:`finish` completes or removes it. Maintenance asks for the finish from its hourly audit, holding no write on a
source's ``_refs/tags`` and gaining none; the catalog alone deletes a tag. The one ending a door removes after a failure
is the warehouse cascade's, when the data-directory delete that precedes its native call fails: that request never
touched the ``__manifest`` row.

THE FINISH JUDGES ON ITS OWN READS, never the caller's word, on the database's clock. Nothing happens until a request's
lease has passed since the door filed the ending, the time a door is given to finish its own steps, and none while
another finish has held it for less than that. Then it takes the ending over in one conditional write, so of two finishes
one acts, and reads the row holding the location (:mod:`lakehouse.records.table_rows`):

- another table's: another table's location now (a registration between its claim and its refusal,
  :func:`refuse_registration_while_ending`), so nothing is released and the ending stays (409);
- the clone's, which a destroying drop marked as residue: that mark was the drop's commit, so nothing reads the clone
  again. While a dataset stands at the location the tags are released and the ending removed, the bytes, their base
  record and the row staying for the purge; once none stands, the drop deleted the bytes and stopped before it ended
  what the clone held, and the finish ends it as below, the table's row included
  (:func:`catalog.services.object_endings.end_a_destroyed_table`);
- the clone's, and filed by a registration (:data:`catalog.services.clone_ending_records.REGISTRATION`): removed with
  nothing released where the clone's base record names every source the ending does (it was admitted, and its own end
  owns its tags), and its tags released where it names fewer (its registration ended between a tag and the record, and no
  end of the clone would release them);
- the clone's otherwise: the clone stands, live or in the trash, and the door either never removed it or is still at
  work, so nothing is released and the ending stays (409); once :data:`STANDING_BOUND` has passed since the filing the
  clone is taken to stand for good, its own end owning its holds, and the ending is removed with nothing released, so a
  door that crashed before its native call is not asked about hourly for ever;
- none: the clone ended. A registration taking the location meanwhile refuses itself while the ending stands.

Then each source's tag is released through Lance's own tag API (a source whose dataset is gone holds none), the base
record is forgotten where the door meant to destroy the bytes and no dataset stands at the location any more (a drop that
failed with the bytes in place, or a deregister that ended the clone since, leaves the record with the bytes; a read the
store refuses fails the finish closed), and the ending removed last, while this finish still holds it: a finish failing
part-way leaves it, taken over by the next once its lease has passed.

Nothing here commits a table version or announces anything: the door's own tag release announced nothing either.

Every function but :func:`listing` is BLOCKING IO; callers threadpool it.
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
from lakehouse.lancekit.base_refs import decoded_path, key_uri, store_of
from lakehouse.records import base_registry, clone_sources, table_rows
from lakehouse.storage import objectfs
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

#: How long after its filing an ending whose clone still stands is taken to be one its door left without removing the
#: clone: no door acts on one table for a day. Until then the finish leaves it, since the door may still be at work.
STANDING_BOUND: Final = timedelta(days=1)

#: The answer a registration gets while a clone's ending stands at its location.
_STILL_ENDING: Final = (
    "a clone's hold at this location is still being released: the end of the clone registered here before has not "
    "finished, and maintenance's hourly audit finishes it; register again once it has"
)

#: What the store raises when a tag or a dataset could not be read or written.
_UNREAD: Final = (OSError, ValueError)


class FinishOutcome(BaseModel):
    """What one finish did: the sources a tag was released on, or that the clone stands for good and keeps them."""

    #: The clone the ending ended, by its canonical id and its uuid (``None`` for a table no uuid identifies).
    table: str
    uuid: str | None = None
    released: list[str] = Field(default_factory=list)
    kept: bool = False


class _Refused(Exception):
    """The finish leaves the ending, for the reason given."""


def intent_for(database: Database, location: str, *, table: str, forget_record: bool, door: str) -> EndingIntent | None:
    """What a door about to end ``table``, a clone at ``location``, files before it changes anything; ``None`` for a
    table that is no clone, which holds no tag and needs no ending. Blocking.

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
    """What files ``intent`` under a request's token in the transaction that marks the clone's row."""

    async def filing(session: AsyncSession, by: str) -> FiledEnding:
        return await clone_ending_records.file(session, intent, filing=by)

    return filing


def clear_ending(database: Database, ending: FiledEnding) -> None:
    """Remove ``ending``, its holds released by its door. Blocking. Logged, never raised: an ending left standing is
    finished by maintenance's audit, which finds the holds released already."""
    try:
        database.write_blocking(partial(clone_ending_records.remove, ending=ending))
    except (ServiceUnavailableError, InternalError) as exc:
        log.warning("clone_ending_left_standing", extra={"location": ending.location, "error": f"{type(exc).__name__}: {exc}"[:300]})


def refuse_registration_while_ending(database: Database, location: str) -> None:
    """Refuse a registration at ``location`` while a clone's ending stands there. Blocking.

    Asked once the registration holds the location's claim, so an ending filed after this read is filed by a door ending
    THIS table, and one removed before it was released in full: of a finish and a registration, the one that comes
    second sees the other. Adopting the ending instead would let its finish release the tags the new clone takes, which
    are named for the same location.

    Raises:
        ConcurrentModificationError: An ending stands at the location (409, code 14).
        ServiceUnavailableError: The catalog's database did not answer.
    """
    if database.read_blocking(partial(clone_ending_records.stands_at, location=location)):
        log.warning("register_refused_clone_ending", extra={"location": location})
        raise ConcurrentModificationError(_STILL_ENDING)


async def listing(database: Database) -> list[CloneEnding]:
    """Every ending standing, oldest first, in one read.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    async with database.reading() as session:
        return await clone_ending_records.standing(session)


def finish(settings: CatalogStore, database: Database, *, digest: str, filing: str, token: str) -> FinishOutcome:
    """Finish the ending ``filing`` filed under ``digest``: take it over, release what its door named and remove it, on
    the row this finish read (the module's docstring has each case). Blocking.

    Raises:
        TableNotFoundError: No such ending stands (404, code 4).
        InvalidTableStateError: The ending is too young, another finish acts on it, or the location stands as another
            table's or as the clone's (409, code 19); the ending stays.
        ConcurrentModificationError: Another finish took the ending over first (409, code 14); the ending stays.
        ServiceUnavailableError: A read or a release could not be made; the ending stays for the next finish.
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
    """Release what the ending ``found`` names, judged on the row read here, and remove it last while ``token`` holds it.

    Raises:
        _Refused: The location stands as another table's, or as the clone's within :data:`STANDING_BOUND`.
    """
    ending = found.ending
    destroyed = False
    held = database.read_blocking(partial(table_rows.at_path, location=ending.location))
    if held is not None:
        if not ending.names(held.uuid, held.name):
            raise _Refused("another table holds the clone's location now; its registration refuses itself while the ending stands")
        # A destroying drop's mark is that drop's commit: nothing reads the clone again, whatever the drop went on to do.
        # With a dataset still at the location the bytes, their record and the row stay for the purge, and only the tags
        # go; with none, the drop deleted the bytes and stopped before it ended what the clone held, which this finish ends.
        if held.residue:
            if _bytes_stand(ending.location, settings.storage_options()):
                return release_the_tags(settings, database, ending, by=token)
            destroyed = True
        elif ending.door == clone_ending_records.REGISTRATION:
            return _settle_a_registration(settings, database, ending, token=token)
        elif found.at - ending.filed_at < STANDING_BOUND:
            raise _Refused("the clone still stands at its location: its door never removed it, or is still at work")
        else:
            _remove(database, ending, by=token)
            return FinishOutcome(table=ending.table, uuid=ending.uuid, kept=True)
    return FinishOutcome(table=ending.table, uuid=ending.uuid, released=_release_its_holds(settings, database, ending, destroyed=destroyed, token=token))


def _release_its_holds(settings: CatalogStore, database: Database, ending: CloneEnding, *, destroyed: bool, token: str) -> list[str]:
    """Release what ``ending``'s clone held, the ending last: its tags, its base record where its bytes went, and the
    table's own row where a destroying drop left it ``destroyed``. The sources a tag was released on."""
    so = settings.storage_options()
    released = clone_sources.release_all(ending.sources, clone_location=ending.location, storage_options=so)
    if ending.forget_record and not _bytes_stand(ending.location, so):
        base_registry.forget_base_record(database, ending.location, uuid=ending.uuid, storage_options=so)
    if destroyed and ending.uuid is not None:
        object_endings.end_a_destroyed_table(settings, database, uuid=ending.uuid)
    _remove(database, ending, by=token)
    return released


def release_the_tags(settings: CatalogStore, database: Database, ending: FiledEnding, *, by: str | None = None) -> FinishOutcome:
    """Release the tag ``ending``'s clone holds on each source and remove the ending (only while the finish ``by`` holds
    it, where one is named), leaving the clone's location, base record and row as they are. Blocking.

    Raises:
        OSError: A tag could not be released; the ending stays.
        ServiceUnavailableError: The catalog's database did not answer the removal; the ending stays.
    """
    released = clone_sources.release_all(ending.sources, clone_location=ending.location, storage_options=settings.storage_options())
    _remove(database, ending, by=by)
    return FinishOutcome(table=ending.table, uuid=ending.uuid, released=released)


def _settle_a_registration(settings: CatalogStore, database: Database, ending: CloneEnding, *, token: str) -> FinishOutcome:
    """Settle the ending a registration left while the clone it registered stands at its location.

    A clone whose base record names every source the ending does was admitted, and its own end files an ending from
    that record, so the ending is removed with nothing released. One whose record names fewer was never admitted: its
    registration ended between a tag and the record, so no end of it would release those tags, and they are released
    here. The location's claim stays with the row that stands, which only its own end releases; it is not fenced, since
    a registration at a held location is refused anyway.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer a read of the clone's base record; the ending
            stays.
        OSError: A tag could not be released; the ending stays.
    """
    record = base_registry.read_base_record(database, ending.location)
    recorded = {clone_sources.location_digest(source) for source in base_registry.clone_source_locations(record)}
    if {clone_sources.location_digest(source) for source in ending.sources} <= recorded:
        _remove(database, ending, by=token)
        return FinishOutcome(table=ending.table, uuid=ending.uuid, kept=True)
    return release_the_tags(settings, database, ending, by=token)


def _remove(database: Database, ending: FiledEnding, *, by: str | None) -> None:
    """Remove ``ending``; a finish that no longer holds it (another took it over once its lease passed) leaves it."""
    if not database.write_blocking(partial(clone_ending_records.remove, ending=ending, by=by)):
        log.info("clone_ending_taken_over", extra={"location": ending.location, "filing": ending.filing})


def _bytes_stand(location: str, so: StorageOptions) -> bool:
    """Whether a Lance dataset still stands at the clone's location, at the key it decodes to.

    ``forget_record`` is the filing door's intent to destroy the clone's bytes, and the base record goes with the bytes
    ([[LH-279]]: left behind, it would sanction its bases for the next table registered there) and stays with bytes that
    stand: a drop whose native call failed left them in place, and a deregister may have ended the clone since, keeping
    the record and its data directories' claims for them. So the record is forgotten on the evidence of the store, never
    on which door ran last.

    Raises:
        OSError: The store could not be read; the finish fails closed and the ending stays.
    """
    return objectfs.is_lance_dataset_root(key_uri(store_of(location), decoded_path(location)), so)
