"""How a table leaves the catalog at its own door: a drop into the trash, a drop that destroys its bytes, and a detach
that keeps them.

Each acts on the table the door's name resolved to (ADR 0173 §7): its first write lands only on the table's row as that
resolution read it, at its revision, so a rename, drop or deregister landed since refuses it, and it settles what it
filed where it fails. The door authorizes the caller, files what it announces and ends the
table's grants; nothing here reads a request or a grant.
"""

import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import timedelta
from functools import partial
from typing import Final

from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    DeregisterTableRequest,
    DeregisterTableResponse,
    DropTableResponse,
    LanceNamespace,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import native
from catalog.core.config import CatalogStore
from catalog.services import clone_endings, object_endings, protections, request_lease, table_claims, trashing
from catalog.services.clone_ending_records import CloneEnding
from catalog.services.table_claims import ResolvedTable
from catalog.services.tables import destroy
from lakehouse.database import CommitOutcomeUnknownError, Database
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.problems.ns_errors import PartiallyAppliedError
from lakehouse.records import base_registry, trash
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


#: How much of its step's lease a drop must still have to detach by name: the call must fit inside what is left.
STEP_MARGIN: Final = timedelta(minutes=1)
#: How long a drop holds the step its mark owes before it stops acting on it.
STEP_HELD: Final = request_lease.LEASE - STEP_MARGIN


def past_its_lease(name: str) -> ConcurrentModificationError:
    """What a drop answers once it has run its step's lease out before its detach: the mark stands, so the drop
    happened, and the catalog detaches the object."""
    return ConcurrentModificationError(f"the drop of {name} is marked and this request ran past its lease before detaching it; the catalog completes the drop")


def _lost_turn(holder: str) -> ConcurrentModificationError:
    """What a drop answers once its mark found the row changed: another request acted on the table since its resolution."""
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
    """Drop the table ``table`` resolved to, as ``dropping`` says: into the trash under a grace period, else its bytes.
    What the drop answers, and what ``owe`` answered in the transaction that marked the table dropped.

    THE MARK IS THE DROP (ADR 0230 §1). One statement marks the table's row dropped where it is as the door's resolution
    read it (its revision, owed nothing), not dropped already, and no protection guards it (`trashing.mark_dropped`), in
    the transaction ``owe`` marks the drop's event owed in, and owes the detach on the row. A rename landing since moved
    the revision, so it answers this drop 409, and one landing after the mark finds the row owed and answers 409 itself,
    rather than the drop reaching whatever table holds the name by then. Before it commits nothing has changed and every failure answers as one that changed
    nothing; once it has, the drop is completed, by this request or, where it stops, by the catalog on its own
    (`catalog.api.owed_steps`), so a failure after it answers an error for a drop that will finish.

    WHAT CANNOT BE CLOSED: the detach is a Lance manifest write by name, which cannot check the row's owed step. The
    request asks that it still holds the step right before the call (`trashing.step_held_for`), :data:`STEP_MARGIN` short
    of the lease past which the catalog settles the drop, so only a ``deregister_table`` call that itself outlasts the
    margin can land after the catalog's, on a table created under the name since. Accepted by the owner, 2026-11-20.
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
    """What a door asks of one drop: the table as it read it, who drops it, and how."""

    model_config = ConfigDict(frozen=True)

    segments: list[str]
    table_uuid: str
    known: DatasetUuids
    dropped_by: str | None
    #: The drop's own id, which its row and its announcements carry.
    drop: str
    #: The days the drop stays recoverable; 0 destroys the bytes.
    grace: float
    #: Whether the caller overrides the table's protection.
    force: bool
    #: The door dropping it, as the record of a clone's end names it.
    door: str = "drop"


class HeldDrop(BaseModel):
    """What both paths of one drop share: the table its name resolved to, and who drops it."""

    # `arbitrary_types_allowed` for `ns` and `database`: neither a LanceNamespace nor a pool is a pydantic type.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    # A namespace connection is opaque: what the door was handed is what it uses, a stand-in in a test included.
    ns: SkipValidation[LanceNamespace]
    # The store settings are read for a few attributes, and a door test stands in a plain namespace object for them
    # (`test_an_undrop_announces_the_table_exists_again.py`), so they are taken as given.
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
        """What the drop keeps of the table on its row, landing only on the row its resolution read."""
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
        """Mark the table dropped in ``session``'s transaction and owe what the drop announces in it.

        Raises:
            ProtectedTableError: A protection guards the table and the drop does not override it; nothing changed.
            ConcurrentModificationError: The row changed since the resolution read it, another drop marked the table
                first, or a change of its name is under way; nothing changed.
        """
        dropping = self.dropping
        grace = 0 if residue else dropping.grace
        if not await trashing.mark_dropped(session, [self.dropped(residue=residue)], drop=dropping.drop, grace_days=grace, force=dropping.force):
            protected, _ = await trashing.refused_as(session, [dropping.table_uuid])
            protections.require_not_protected(bool(protected), kind="table", obj_id=self.canonical, force=False)
            raise _lost_turn(self.canonical)
        return await owe(session)

    async def confirm(self) -> None:
        """Confirm the detach on the table's row. A failure leaves it for the catalog to settle."""
        async with self.database.writing() as session:
            await trashing.confirm_drops(session, [self.dropping.table_uuid], drop=self.dropping.drop)


async def _drop_into_the_trash[T](held: HeldDrop, *, owe: Callable[[AsyncSession], Awaitable[T]]) -> tuple[DropTableResponse, T]:
    """Mark the table ``held`` names dropped, detach its ``__manifest`` row, and confirm the detach on the mark."""
    # A failure of the mark's transaction changed nothing, or may have marked the drop, which the catalog then completes.
    async with held.database.writing() as session:
        owed = await held.mark(session, residue=False, owe=owe)
    # MARKED FIRST, DETACHED SECOND. A drop that stops between the two leaves a row marked dropped on a table still
    # registered, which the catalog completes by detaching it; the other order would leave bytes no row and no name
    # leads to, which nothing could find. The trashed table keeps its grants and its maintenance policy for the undrop,
    # and the mark ended its protection, the drop it guarded having happened.
    try:
        left = await trashing.step_held_for(held.database, held.dropping.table_uuid, by=held.dropping.drop, within=STEP_HELD)
        if left is None or left <= timedelta(0):
            raise past_its_lease(held.canonical)
        with suppress(TableNotFoundError):  # the catalog settled this drop while the request was held up
            await run_in_threadpool(native.call, held.ns, "deregister_table", DeregisterTableRequest(id=held.dropping.segments))
    except Exception:
        await trashing.leave_to_the_catalog(held.database, [held.dropping.table_uuid], by=held.dropping.drop)
        raise
    # [[LH-204]] The trashed table keeps its row, and with it its location, until undrop or purge, so no other id
    # registers over bytes someone can still restore.
    await held.confirm()
    # The bytes are deleted later, by the purge, so the spec's answer is a transaction id to track the deletion by
    # (`spec.yaml` DropTableRequest): `<table id>$<its uuid>`, which DescribeTransaction answers from the row.
    return DropTableResponse(transaction_id=fga_ids.canonical_object_id([*held.dropping.segments, held.dropping.table_uuid])), owed


class _BeforeRemoval[T]:
    """What a destroying drop does once its table's bytes are judged, right before the row goes, and what it then knows:
    what the mark's transaction owed, whether the location holds a dataset, and the clone's ending it filed."""

    def __init__(self, held: HeldDrop, registry: base_registry.BaseRegistry, owe: Callable[[AsyncSession], Awaitable[T]]) -> None:
        self._held = held
        self._registry = registry
        self._owe = owe
        self.marked: list[T] = []
        self.holds_a_dataset = True
        self.ending: CloneEnding | None = None

    def __call__(self, holds_a_dataset: bool) -> None:
        # [[LH-532]] MARKED BEFORE THE ROW GOES: the table's row is marked dropped as residue, bytes to delete and never
        # to restore, in the statement that judges its protection, so the bytes keep their row until
        # the purge reclaims them. A clone's ending is filed first, once every judgement has passed (ADR 0198 §1), and
        # cleared where the mark refuses, so a refusal leaves none: its tags are released after the row is gone, by this
        # door or, when that fails, by maintenance's audit.
        held = self._held
        found = clone_endings.file_ending(
            self._registry, held.claims, held.location, table=held.canonical, forget_record=True, door=held.dropping.door, filing=held.dropping.drop
        )
        try:
            self.marked.append(held.database.write_blocking(partial(held.mark, residue=True, owe=self._owe)))
        except CommitOutcomeUnknownError:
            raise
        except Exception:
            if found is not None:
                clone_endings.clear_ending(held.claims, found)
            raise
        self.holds_a_dataset = holds_a_dataset
        self.ending = found


async def destroy_held[T](held: HeldDrop, *, so: StorageOptions, owe: Callable[[AsyncSession], Awaitable[T]]) -> tuple[DropTableResponse, T]:
    """Destroy the table ``held`` names: its ``__manifest`` row goes, and its bytes are maintenance's to delete under the
    table's own row the drop marked, which keeps the location, the base record and the table's records until the purge
    ends them. A
    location holding no dataset has nothing the purge takes, so what the table kept ends here. What the drop answers,
    and what ``owe`` answered in the transaction that marked the table dropped.

    Raises:
        ProtectedTableError: A protection guards the table and the drop does not override it; nothing changed.
        TableNotFoundError: The ``__manifest`` row went by another hand after the mark: the catalog settles the mark,
            and the purge reclaims the bytes.
        TableBytesLeftError: The row is gone and a location holding no dataset could not be emptied, or the row removed
            named another location.
    """
    dropping = held.dropping
    registry = base_registry.BaseRegistry(control_root=held.settings.registry_root, storage_options=held.settings.storage_options())
    before = _BeforeRemoval(held, registry, owe)
    destroying = partial(
        destroy.destroy_table,
        held.ns,
        so,
        dropping.segments,
        location=held.location,
        estate_roots=(held.settings.registry_root, held.settings.root),
        table_uuid=dropping.table_uuid,
        claims=held.claims,
        before_removal=before,
    )
    try:
        response = await run_in_threadpool(destroying)
    except destroy.TableBytesLeftError:
        # The ``__manifest`` row is gone and bytes remain: the table's own row keeps the location, and the grants stay. The trash purge reclaims the objects; the drop's announcements are owed with the mark. A location
        # that held only the reservation marker has nothing the purge takes, so its row ends here.
        if before.holds_a_dataset:
            await held.confirm()
        else:
            await object_endings.end_what_it_keeps(held.settings, held.database, "table", uuid=dropping.table_uuid)
        raise
    except CommitOutcomeUnknownError:
        # The mark may have applied, and the catalog settles the drop where it did.
        raise
    except Exception:
        # Unmarked, nothing changed. Marked, the drop is the catalog's to complete: the owed detach stays, and so does an
        # ending filed, which the finish judges on its own reads once the lease passes.
        if before.marked:
            await trashing.leave_to_the_catalog(held.database, [dropping.table_uuid], by=dropping.drop)
        raise
    if before.holds_a_dataset:
        return await _leave_for_the_purge(held, before.ending, response), before.marked[0]
    await _end_destroyed(held, registry, before.ending)
    return response, before.marked[0]


async def _leave_for_the_purge(held: HeldDrop, ending: CloneEnding | None, response: DropTableResponse) -> DropTableResponse:
    """Leave the destroyed table ``held`` names to the purge, and answer ``response`` with the id its deletion is tracked by.

    The bytes wait under the marked row: it keeps the location, the base record that names the data directories stays, and the
    task the drop's announcement queues releases and reclaims them. A clone's tags on its sources go here, since nothing
    reads the clone again and a source is not destroyed while one stands; a release that fails leaves ``ending`` for
    maintenance's finish. The data is not deleted yet, so the answer carries a transaction id
    (``lance_docs/ns_catalog/spec.yaml``, DropTableRequest), which DescribeTransaction answers from the row until the
    purge ends it.
    """
    await held.confirm()
    if ending is not None:
        await run_in_threadpool(clone_endings.release_the_tags, held.settings, held.claims, ending)
    tracked = fga_ids.canonical_object_id([*held.dropping.segments, held.dropping.table_uuid])
    return response.model_copy(update={"transaction_id": tracked})


async def _end_destroyed(held: HeldDrop, registry: base_registry.BaseRegistry, ending: CloneEnding | None) -> None:
    """End what a destroyed table leaves: its base record, a clone's ending, and what the catalog keeps under its uuid,
    its row, and so its location, last."""
    location, table_uuid = held.location, held.dropping.table_uuid
    # [[LH-279]] The base record goes with the bytes: left behind, it would sanction its bases for the next
    # table registered at this location.
    await run_in_threadpool(partial(base_registry.forget_base_record, registry, held.database, location, uuid=table_uuid))
    if ending is not None:
        await run_in_threadpool(clone_endings.clear_ending, held.claims, ending)
    # What was kept for the table under its uuid ends with it ([[LH-523]]), its own row included; a table created later
    # at this name holds another uuid, so nothing left here could govern it.
    await object_endings.end_what_it_keeps(held.settings, held.database, "table", uuid=table_uuid)


async def settle_a_restored_table(ns: LanceNamespace, database: Database, *, table: ResolvedTable, canonical: str) -> ResolvedTable:
    """Return the row an unfinished undrop left on the table a deregister resolved to a live table's, before its detach;
    the table as the deregister then acts on it.

    The name resolved to the table, so an undrop whose row still says dropped registered it and stopped: its row is
    settled first, since one left on a detached table reads as a table still in the trash, whose bytes the purge deletes at its
    deadline though the deregister keeps them. Settling moves the row's revision, so the name is resolved again for the
    deregister's mark to land on the row as it stands now; ``table`` is returned as it was where nothing was settled.

    Raises:
        ConcurrentModificationError: A drop of the table is marked and still owes its detach, or the name holds another
            table once the row is settled.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    table_uuid = table.require_uuid()
    async with database.writing() as session:
        kept = await trash.get(session, table_uuid, kind="table")
        if kept is None:
            return table
        if kept.owed_step != "undrop":
            raise ConcurrentModificationError(f"cannot deregister {canonical}: a drop of it is still settling; retry shortly")
        await trashing.settle(session, kept, restored=True)
    again = await run_in_threadpool(table_claims.resolve, ns, database, table.segments)
    if again.uuid != table_uuid:
        raise ConcurrentModificationError(f"cannot deregister {canonical}: it changed while this request was being served; describe it and retry")
    return again


async def detach_unidentified(ns: LanceNamespace, database: Database, *, table: ResolvedTable, segments: list[str]) -> DeregisterTableResponse:
    """Remove from ``__manifest`` the name of ``table``, which no row identifies, under a row made to hold its location
    for the step ([[LH-534]]); the bytes stay, and nothing kept under a uuid is touched, since none names the table.

    The name is resolved again once the row holds the location, so a deregister acts only where the name still leads
    there: any other change of the name owes its step on a row of its own, which this one's excludes at that location.

    Raises:
        ConcurrentModificationError: A row holds the location, or the name leads elsewhere now.
    """
    canonical = fga_ids.canonical_object_id(segments)
    held = await run_in_threadpool(table_claims.hold_unidentified, database, table)
    again = await run_in_threadpool(table_claims.resolve, ns, database, segments)
    if again.uuid != held.row.uuid:
        await run_in_threadpool(table_claims.end, database, held)
        raise ConcurrentModificationError(f"cannot deregister {canonical}: it changed while this request was being served; describe it and retry")
    try:
        response: DeregisterTableResponse = await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=segments))
    except Exception:
        await run_in_threadpool(partial(table_claims.put_back, ns, database, held, undo=table_claims.end))
        raise
    await run_in_threadpool(table_claims.end, database, held)
    return response


async def detach(ns: LanceNamespace, settings: CatalogStore, database: Database, *, table: ResolvedTable, segments: list[str]) -> DeregisterTableResponse:
    """Remove ``table``'s row from ``__manifest`` and end its own row, so its location is free; the bytes stay.

    The door acts on the table its name resolved to (ADR 0173 §7, [[LH-521]]): it owes the deregister on the table's row
    as its resolution read it before its ``__manifest`` call, so a rename landing since answers this deregister 409, as
    one landing after the mark answers itself.
    """
    canonical = fga_ids.canonical_object_id(segments)
    claims = table_claims.claims_of(settings, database)
    marked = await run_in_threadpool(partial(table_claims.mark, database, table, step="deregister", verb="deregister"))
    # The location the name resolved to, which the mark holds: the finish of a clone's ending reads the bytes there.
    location = str(table.location)
    registry = base_registry.BaseRegistry(control_root=settings.registry_root, storage_options=settings.storage_options())
    try:
        # A clone's ending is filed before its row goes (ADR 0198 §1), so a tag release that fails below is finished by
        # maintenance's audit rather than left for good: the row it would be re-issued against is gone by then. One filed
        # before a failed native call stays too: a describe cannot tell whether the row the failure followed is still the
        # clone's, and the finish judges it on its own reads once a request's lease has passed.
        ending = await run_in_threadpool(
            partial(clone_endings.file_ending, registry, claims, location, table=canonical, forget_record=False, door="deregister", filing=marked.by)
        )
        response: DeregisterTableResponse = await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=segments))
    except Exception:
        # A deregister that never landed is put back; one that may have landed before its answer was lost is the
        # catalog's to settle on what ``__manifest`` shows.
        await run_in_threadpool(table_claims.put_back, ns, database, marked)
        raise
    # The detached bytes are nobody's now, so the version a clone among them was promised on its sources goes (ADR 0198
    # §1), and then the table's row ([[LH-204]]): the base record stays, for the bytes it describes. The tags go first,
    # while the row still holds the location, so no clone registered there meanwhile can hold a tag of the same name,
    # and a tag that cannot be deleted leaves the location held rather than free with the tag standing.
    try:
        await run_in_threadpool(partial(base_registry.release_clone_sources, registry, database, location, uuid=table.uuid))
    except (OSError, ValueError, base_registry.UnreadableBaseRecordError) as exc:
        log.error("deregister_clone_tags_kept", extra={"table": canonical, "location": location, "error": f"{type(exc).__name__}: {exc}"[:300]})
        await run_in_threadpool(table_claims.leave_to_the_catalog, database, marked)
        raise PartiallyAppliedError(
            f"table {canonical} was detached, and its tag on a table it clones could not be deleted: its location stays held, and "
            "maintenance's hourly audit releases the tag and the location from the record of the clone's end this door filed",
            extensions={"table": canonical, "detached": True},
        ) from exc
    await run_in_threadpool(table_claims.end, database, marked)
    if ending is not None:
        await run_in_threadpool(clone_endings.clear_ending, claims, ending)
    return response
