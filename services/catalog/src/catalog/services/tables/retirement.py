"""How a table leaves the catalog: dropped into the trash, destroyed, or deregistered with its bytes kept.

Each acts on the table its name resolved to. The first write lands only if the table's row is at the revision that
resolution read, so a rename, drop or deregister landed since is answered 409.
"""

import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import timedelta
from functools import partial
from typing import Final, cast

from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    DeregisterTableRequest,
    DeregisterTableResponse,
    DropTableResponse,
    LanceNamespace,
    LanceNamespaceError,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import native
from catalog.core.config import CatalogStore
from catalog.services import clone_ending_records, clone_endings, namespace_fences, object_endings, protections, request_lease, table_claims, trashing
from catalog.services.clone_ending_records import FiledEnding
from catalog.services.table_claims import ResolvedTable
from catalog.services.tables import destroy
from lakehouse.database import CommitOutcomeUnknownError, Database
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.problems.ns_errors import PartiallyAppliedError
from lakehouse.records import base_registry, trash
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


#: How much of its lease a drop must have left to start the detach, which has to finish inside it.
STEP_MARGIN: Final = timedelta(minutes=1)
#: How long after its mark a drop may still start the detach.
STEP_HELD: Final = request_lease.LEASE - STEP_MARGIN


def past_its_lease(name: str) -> request_lease.LeftToTheCatalogError:
    """The error of a drop that marked `name` and ran out of its lease. The catalog completes the drop."""
    return request_lease.LeftToTheCatalogError(
        f"the drop of {name} is marked and this request ran past its lease before detaching it; the catalog completes the drop"
    )


def _lost_turn(holder: str) -> ConcurrentModificationError:
    """The error of a drop whose table another request changed since its name was resolved."""
    return ConcurrentModificationError(f"cannot drop {holder}: it changed while this request was being served; describe it and retry")


async def drop_resolved[T](
    ns: LanceNamespace,
    settings: CatalogStore,
    table: ResolvedTable,
    *,
    dropping: Dropping,
    owe: Callable[[AsyncSession], Awaitable[T]],
    so: StorageOptions,
    database: Database,
) -> tuple[DropTableResponse, T]:
    """Drop `table` into the trash when `dropping.grace` is above 0, else destroy it.

    Marking the table's row dropped is the drop (ADR 0230 §1). A failure before the mark commits changed nothing. After
    it the drop will finish, by this request or by the catalog's timer, even where this request answers an error.

    `owe` runs in the transaction of the mark, and its result is returned beside the response.

    The detach goes by name and cannot check the row. A `deregister_table` call that outlasts `STEP_MARGIN` could therefore
    land after the catalog completed the drop, on a table created under the same name since.

    Raises:
        TableNotFoundError: The table has no location.
        ProtectedTableError: The table is protected and `dropping.force` is false. Nothing changed.
        ConcurrentModificationError: The table changed since its name was resolved, or a namespace above it is being
            dropped and this drop is recoverable. Nothing changed.
        LeftToTheCatalogError: The drop is marked and the catalog completes it.
    """
    canonical = fga_ids.canonical_object_id(dropping.segments)
    if table.location is None:
        raise TableNotFoundError(f"table not found: {canonical}")
    table.require_uuid()
    claims = table_claims.claims_of(settings, database)
    held = HeldDrop(ns=ns, settings=settings, database=database, table=table, claims=claims, canonical=canonical, dropping=dropping)
    if dropping.grace > 0:
        return await _drop_into_the_trash(held, owe=owe)
    return await destroy_held(held, so=so, owe=owe)


class Dropping(BaseModel):
    """One drop: the table, who drops it, and how."""

    model_config = ConfigDict(frozen=True)

    segments: list[str]
    table_uuid: str
    known: DatasetUuids
    dropped_by: str | None
    #: The drop's own id, carried by its row and its events.
    drop: str
    #: Days the drop stays recoverable. 0 destroys the bytes.
    grace: float
    #: The uuids of every namespace above the table, for a recoverable drop. Empty for one that destroys.
    above: list[str]
    #: Whether to override the table's protection.
    force: bool
    #: The operation that drops it, kept in the record of a clone's end.
    door: str = "drop"


class HeldDrop(BaseModel):
    """A drop and the table its name resolved to."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    ns: SkipValidation[LanceNamespace]
    settings: SkipValidation[CatalogStore]
    database: SkipValidation[Database]
    table: ResolvedTable
    claims: table_claims.TableClaims
    canonical: str
    dropping: Dropping

    @property
    def location(self) -> str:
        """The location the drop's name resolved to."""
        return str(self.table.location)

    def dropped(self, *, residue: bool) -> trashing.Dropped:
        """What the table's row keeps of the drop. `residue` means its bytes can only be deleted, never restored."""
        read = self.table.claim
        return trashing.Dropped(
            kind="table",
            uuid=self.dropping.table_uuid,
            dropped_as=self.canonical,
            location=self.location,
            dropped_by=self.dropping.dropped_by,
            namespace_uuid=self.dropping.known.namespace_uuid,
            residue=residue,
            revision=read.revision if read is not None else None,
        )

    async def mark[T](self, session: AsyncSession, *, residue: bool, owe: Callable[[AsyncSession], Awaitable[T]]) -> T:
        """Mark the table dropped and run `owe`, both in `session`'s transaction.

        Raises:
            ProtectedTableError: The table is protected and the drop does not override it. Nothing changed.
            ConcurrentModificationError: The row changed since it was read, another drop marked it first, or a change of
                its name is under way. Nothing changed.
        """
        dropping = self.dropping
        grace = 0 if residue else dropping.grace
        if not await trashing.mark_dropped(session, [self.dropped(residue=residue)], drop=dropping.drop, grace_days=grace, force=dropping.force):
            protected, _ = await trashing.refused_as(session, [dropping.table_uuid])
            protections.require_not_protected(protected=bool(protected), kind="table", obj_id=self.canonical, force=False)
            raise _lost_turn(self.canonical)
        return await owe(session)

    async def confirm(self) -> None:
        """Record on the table's row that it is detached.

        Raises:
            LeftToTheCatalogError: The database refused. The table is detached and the catalog records it later.
        """
        try:
            async with self.database.writing() as session:
                await trashing.confirm_drops(session, [self.dropping.table_uuid], drop=self.dropping.drop)
        except Exception as exc:
            await self.leave_past_its_detach(exc)
            raise

    async def leave_past_its_detach(self, exc: Exception) -> None:
        """Hand a drop that `exc` stopped after its detach to the catalog.

        Raises:
            LeftToTheCatalogError: `exc` would tell the caller that the drop was refused.
        """
        await trashing.leave_to_the_catalog(self.database, [self.dropping.table_uuid], by=self.dropping.drop)
        request_lease.raise_as_landed(f"the drop of {self.canonical}", exc)


async def _drop_into_the_trash[T](held: HeldDrop, *, owe: Callable[[AsyncSession], Awaitable[T]]) -> tuple[DropTableResponse, T]:
    """Mark the table dropped, remove its name from `__manifest`, and record that on the row.

    Its grants, maintenance policy and protection stay for an undrop, and its row keeps the location, so no other table is
    registered over bytes that can still be restored.
    """
    async with held.database.writing() as session:
        # Before the mark locks a row, or it could deadlock with a drop raising its fence.
        await namespace_fences.keep_out_drops(session, held.dropping.above, resource="table", segments=held.dropping.segments)
        owed = await held.mark(session, residue=False, owe=owe)
    # Marked before detached: a drop that stops in between is completed by the catalog. In the other order it would leave
    # bytes that no row and no name leads to.
    try:
        left = await trashing.step_held_for(held.database, held.dropping.table_uuid, by=held.dropping.drop, within=STEP_HELD)
        if left is None or left <= timedelta(0):
            raise past_its_lease(held.canonical)
        with suppress(TableNotFoundError):  # the catalog completed this drop meanwhile
            await run_in_threadpool(native.call, held.ns, "deregister_table", DeregisterTableRequest(id=held.dropping.segments))
    except Exception:
        await trashing.leave_to_the_catalog(held.database, [held.dropping.table_uuid], by=held.dropping.drop)
        raise
    await held.confirm()
    # The bytes are deleted later, so the answer carries the id DescribeTransaction reports the deletion under.
    return DropTableResponse(transaction_id=fga_ids.canonical_object_id([*held.dropping.segments, held.dropping.table_uuid])), owed


class _BeforeRemoval[T]:
    """Marks a table that is being destroyed as dropped, right before its name leaves `__manifest`.

    `marked` is empty until the mark committed, then holds what `owe` returned.
    """

    def __init__(self, held: HeldDrop, owe: Callable[[AsyncSession], Awaitable[T]]) -> None:
        self._held = held
        self._owe = owe
        self.marked: list[T] = []
        self.holds_data = True
        self.ending: FiledEnding | None = None

    def __call__(self, holds_data: bool) -> None:  # noqa: FBT001 — called through a `Callable[[bool], None]`
        # A clone's ending is filed in the mark's transaction (ADR 0198 §1), so a refused drop files none, and maintenance
        # releases the clone's tags if this request fails to.
        held = self._held
        intent = clone_endings.intent_for(held.database, held.location, table=held.canonical, forget_record=True, door=held.dropping.door)

        async def marking(session: AsyncSession) -> T:
            owed = await held.mark(session, residue=True, owe=self._owe)
            if intent is not None:
                await clone_ending_records.file(session, intent, filing=held.dropping.drop)
            return owed

        self.marked.append(held.database.write_blocking(marking))
        self.holds_data = holds_data
        self.ending = None if intent is None else FiledEnding(**intent.model_dump(), filing=held.dropping.drop)


async def destroy_held[T](held: HeldDrop, *, so: StorageOptions, owe: Callable[[AsyncSession], Awaitable[T]]) -> tuple[DropTableResponse, T]:
    """Remove the table's name and leave its bytes for the purge to delete.

    The marked row keeps the location and the table's records until the purge ends them. A location holding no data is
    emptied here and the records end with it. `owe` runs in the transaction of the mark, and its result is returned
    beside the response.

    Raises:
        ProtectedTableError: The table is protected and the drop does not override it. Nothing changed.
        TableNotFoundError: The name was removed by another request after the mark. The catalog completes the drop.
        TableBytesLeftError: The name is gone, and either a location holding no data could not be emptied or the name led
            to another location.
    """
    dropping = held.dropping
    before = _BeforeRemoval(held, owe)
    destroying = partial(
        destroy.destroy_table,
        held.ns,
        so,
        dropping.segments,
        location=held.location,
        laid_out=held.table.require_row().catalog_laid_out,
        estate_roots=(held.settings.registry_root, held.settings.root),
        table_uuid=dropping.table_uuid,
        claims=held.claims,
        before_removal=before,
    )
    try:
        response = await run_in_threadpool(destroying)
    except destroy.TableBytesLeftError:
        # The purge deletes a table's data. Where there is none, the catalog's timer empties the location and ends the table.
        if before.holds_data:
            await held.confirm()
        else:
            await trashing.leave_to_the_catalog(held.database, [dropping.table_uuid], by=dropping.drop)
        raise
    except CommitOutcomeUnknownError:
        # The mark may have committed. The catalog completes the drop if it did.
        raise
    except Exception:
        if before.marked:
            await trashing.leave_to_the_catalog(held.database, [dropping.table_uuid], by=dropping.drop)
        raise
    if before.holds_data:
        return await _leave_for_the_purge(held, before.ending, response), before.marked[0]
    try:
        await end_destroyed(held.settings, held.database, location=held.location, table_uuid=dropping.table_uuid)
    except Exception as exc:
        await held.leave_past_its_detach(exc)
        raise
    if before.ending is not None:
        await run_in_threadpool(clone_endings.clear_ending, held.database, before.ending)
    return response, before.marked[0]


async def _leave_for_the_purge(held: HeldDrop, ending: FiledEnding | None, response: DropTableResponse) -> DropTableResponse:
    """Leave the table's bytes to the purge, and add to `response` the id DescribeTransaction reports the deletion under.

    A clone's tags on its sources are released now, because a source cannot be destroyed while one exists. If that fails,
    maintenance finishes it from `ending`.
    """
    await held.confirm()
    if ending is not None:
        await run_in_threadpool(clone_endings.release_the_tags, held.settings, held.database, ending)
    tracked = fga_ids.canonical_object_id([*held.dropping.segments, held.dropping.table_uuid])
    return response.model_copy(update={"transaction_id": tracked})


async def end_destroyed(settings: CatalogStore, database: Database, *, location: str, table_uuid: str) -> None:
    """Delete the records of a destroyed table whose location is empty. Its row, which holds the location, goes last."""
    # Left behind, the base record would allow its bases to the next table registered at this location.
    so = settings.storage_options()
    await run_in_threadpool(partial(base_registry.forget_base_record, database, location, uuid=table_uuid, storage_options=so))
    await object_endings.end_what_it_keeps(database, "table", uuid=table_uuid)


async def settle_a_restored_table(ns: LanceNamespace, database: Database, *, table: ResolvedTable, canonical: str) -> ResolvedTable:
    """Finish an undrop of `table` that stopped before its row said so, and return the table resolved again.

    Without this a deregister would leave a row marked dropped, and the purge would delete the bytes the deregister keeps.
    `table` is returned unchanged when its row is not marked dropped.

    Raises:
        ConcurrentModificationError: A drop or an undrop of the table is unfinished, or its name leads to another table.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    table_uuid = table.require_uuid()
    async with database.writing() as session:
        kept = await trash.get(session, table_uuid, kind="table")
        if kept is None:
            return table
        if kept.owed_step != "undrop" or not await trashing.settle(session, kept, restored=True):
            raise ConcurrentModificationError(f"cannot deregister {canonical}: a drop or an undrop of it is still settling; retry shortly")
    again = await run_in_threadpool(table_claims.resolve, ns, database, table.segments)
    if again.uuid != table_uuid:
        raise ConcurrentModificationError(f"cannot deregister {canonical}: it changed while this request was being served; describe it and retry")
    return again


async def _deregister(ns: LanceNamespace, segments: list[str]) -> DeregisterTableResponse:
    answered = await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=segments))
    return cast("DeregisterTableResponse", answered)  # typed by the method's name


async def detach_unidentified(ns: LanceNamespace, database: Database, *, table: ResolvedTable, segments: list[str]) -> DeregisterTableResponse:
    """Deregister a table the catalog has no row for. Its bytes stay.

    A row is made to hold the location for the duration, and the name is resolved again under it, so that no other request
    changes the name meanwhile.

    Raises:
        ConcurrentModificationError: A row already holds the location, or the name now leads elsewhere.
        LeftToTheCatalogError: The table is deregistered but the temporary row could not be removed. The catalog does it.
    """
    canonical = fga_ids.canonical_object_id(segments)
    held = await run_in_threadpool(table_claims.hold_unidentified, database, table)
    again = await run_in_threadpool(table_claims.resolve, ns, database, segments)
    if again.uuid != held.row.uuid:
        await run_in_threadpool(table_claims.end, database, held)
        raise ConcurrentModificationError(f"cannot deregister {canonical}: it changed while this request was being served; describe it and retry")
    try:
        response = await _deregister(ns, segments)
    except Exception:
        await run_in_threadpool(partial(table_claims.put_back, ns, database, held, undo=table_claims.end))
        raise
    try:
        await run_in_threadpool(table_claims.end, database, held)
    except Exception as exc:
        await run_in_threadpool(table_claims.leave_to_the_catalog, database, held)
        request_lease.raise_as_landed(f"the deregister of {canonical}", exc)
        raise
    return response


async def detach(
    ns: LanceNamespace, settings: CatalogStore, database: Database, *, table: ResolvedTable, segments: list[str], force: bool
) -> DeregisterTableResponse:
    """Deregister `table`: remove its name and its row, which frees the location. Its bytes stay.

    Raises:
        ProtectedTableError: The table is protected and `force` is not set. Nothing changed.
        ConcurrentModificationError: The table changed since its name was resolved. Nothing changed.
        PartiallyAppliedError: The name is gone, and the tag a clone holds on its source could not be deleted. The location
            stays held until maintenance deletes the tag.
        LeftToTheCatalogError: The name is gone and the catalog finishes the rest.
    """
    canonical = fga_ids.canonical_object_id(segments)
    location = str(table.location)
    # Filed in the mark's transaction, so maintenance finishes a tag release that fails below. It stays after a failed
    # `deregister_table` too, whose outcome is then unknown.
    intent = await run_in_threadpool(partial(clone_endings.intent_for, database, location, table=canonical, forget_record=False, door="deregister"))
    marked = await run_in_threadpool(
        partial(
            table_claims.mark,
            database,
            table,
            step="deregister",
            verb="deregister",
            force=force,
            then=None if intent is None else clone_endings.files(intent),
        )
    )
    ending = None if intent is None else FiledEnding(**intent.model_dump(), filing=marked.by)
    try:
        response = await _deregister(ns, segments)
    except Exception:
        # Undone if it never landed. If that cannot be told, the catalog settles it from `__manifest`.
        await run_in_threadpool(table_claims.put_back, ns, database, marked)
        raise
    # The clone's tags on its sources go while the row still holds the location: a clone registered there meanwhile would
    # hold a tag of the same name. The base record stays with the bytes it describes.
    try:
        so = settings.storage_options()
        await run_in_threadpool(partial(base_registry.release_clone_sources, database, location, uuid=table.uuid, storage_options=so))
        await run_in_threadpool(table_claims.end, database, marked)
    except (OSError, ValueError) as exc:
        log.error("deregister_clone_tags_kept", extra={"table": canonical, "location": location, "error": f"{type(exc).__name__}: {exc}"[:300]})
        await run_in_threadpool(table_claims.leave_to_the_catalog, database, marked)
        raise PartiallyAppliedError(
            f"table {canonical} was detached, and its tag on a table it clones could not be deleted: its location stays held, and "
            "maintenance's hourly audit releases the tag and the location from the record of the clone's end this door filed",
            extensions={"table": canonical, "detached": True},
        ) from exc
    except LanceNamespaceError as exc:
        await run_in_threadpool(table_claims.leave_to_the_catalog, database, marked)
        request_lease.raise_as_landed(f"the deregister of {canonical}", exc)
        raise
    if ending is not None:
        await run_in_threadpool(clone_endings.clear_ending, database, ending)
    return response
