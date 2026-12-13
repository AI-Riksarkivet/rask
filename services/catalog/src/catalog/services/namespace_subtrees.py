"""A namespace's subtree, walked and removed: the listings a cascade and a filtered page drain to their end, the
recoverable cascade that detaches every table into the trash, and the destroying one that deletes bottom-up.

The door authorizes the caller, identifies what stands under the namespace, holds the subtree to its protection and
announces what goes; nothing here reads a request or a grant.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import suppress
from functools import partial

from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    DeregisterTableRequest,
    DescribeNamespaceRequest,
    DescribeTableRequest,
    DescribeTableResponse,
    DropNamespaceRequest,
    InternalError,
    InvalidTableStateError,
    LanceNamespace,
    LanceNamespaceError,
    ListNamespacesRequest,
    ListNamespacesResponse,
    ListTablesRequest,
    ListTablesResponse,
    NamespaceNotFoundError,
    ServiceUnavailableError,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import native
from catalog.core.config import CatalogStore
from catalog.core.identifiers import MAX_NAMESPACE_DEPTH
from catalog.services import object_uuids, protections, request_lease, table_claims, trashing
from catalog.services.governed_object import GovernedObject, UnidentifiedTable
from catalog.services.table_claims import ResolvedTable
from catalog.services.tables import destroy, retirement
from lakehouse.database import Database
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.naming import uuid_of
from lakehouse.records import base_registry, clone_sources


log = logging.getLogger(__name__)

# Safety ceiling on the pagination loops in collect_descendants — a runaway/looping backend token can't
# spin forever. Far above any real namespace fan-out.
_MAX_LIST_PAGES = 1000


def collect_descendants(ns: LanceNamespace, segments: list[str]) -> list[tuple[str, list[str]]]:
    """Every ``(resource, segments)`` under ``segments`` — child tables AND nested namespaces, recursively.

    Enumerated BEFORE a Cascade drop removes them (afterwards they can't be listed), so the caller can
    revoke their FGA tuples once the drop commits. ``include_declared`` catches declared-only tables (they
    hold an owner grant too). Blocking native list calls → the caller runs this in a threadpool.

    DEPTH-CAPPED at the same bound the listing walk uses (diff2 F10 item 10). This recursed without one
    while the table listing's walk capped at ``MAX_NAMESPACE_DEPTH``, so the identical pathological
    tree was a truncated listing in one walker and a Python stack overflow in the other — and this is the
    walker that runs on the DESTRUCTIVE path, where crashing mid-enumeration means the cascade proceeds
    against a partial descendant list. Hitting the cap is reported the same way page truncation already
    is, because it has the same consequence: an incomplete revoke leaves orphan grants.
    """
    if len(segments) >= MAX_NAMESPACE_DEPTH:
        log.warning("namespace_depth_capped", extra={"namespace": segments, "cap": MAX_NAMESPACE_DEPTH})
        return []
    found: list[tuple[str, list[str]]] = []
    token: str | None = None
    for _ in range(_MAX_LIST_PAGES):
        tables: ListTablesResponse = native.call(ns, "list_tables", ListTablesRequest(id=segments, include_declared=True, page_token=token))
        found.extend(("table", [*segments, name]) for name in tables.tables or [])
        token = tables.page_token or None
        if not token:
            break
    else:
        # Hit the ceiling with a token still outstanding → a PARTIAL enumeration. Surface it (a partial
        # descendant list makes the cascade revoke silently incomplete → orphan grants), mirroring
        # fga_reads.read_object_tuples' openfga_read_truncated warning. In practice unreachable at this ceiling.
        log.warning("namespace_list_truncated", extra={"namespace": segments, "kind": "tables"})
    token = None
    for _ in range(_MAX_LIST_PAGES):
        children: ListNamespacesResponse = native.call(ns, "list_namespaces", ListNamespacesRequest(id=segments, page_token=token))
        for name in children.namespaces or []:
            child = [*segments, name]
            found.append(("namespace", child))
            found.extend(collect_descendants(ns, child))  # recurse into the nested namespace
        token = children.page_token or None
        if not token:
            break
    else:
        log.warning("namespace_list_truncated", extra={"namespace": segments, "kind": "namespaces"})
    return found


async def drain_tables(ns: LanceNamespace, segments: list[str]) -> tuple[ListTablesResponse, list[str]]:
    """Every table under ``segments``, declared ones included, following the backend's cursor to exhaustion.

    The twin of `drain_namespaces` and for the identical reason: the listing door filters per item and then
    applies its own cursor, so reading the backend's first page alone answers a short list whose
    missing rows are indistinguishable from rows the caller may not read.
    """
    seen: list[str] = []
    token: str | None = None
    response = ListTablesResponse(tables=[])
    for _ in range(_MAX_LIST_PAGES):
        response = await run_in_threadpool(native.call, ns, "list_tables", ListTablesRequest(id=segments, include_declared=True, page_token=token))
        seen.extend(response.tables or [])
        token = response.page_token or None
        if not token:
            break
    else:
        log.warning("namespace_list_truncated", extra={"namespace": segments, "kind": "tables"})
    return response, sorted(set(seen))


async def drain_namespaces(ns: LanceNamespace, segments: list[str]) -> tuple[ListNamespacesResponse, list[str]]:
    """Every child namespace under ``segments``, following the backend's own cursor to exhaustion.

    THE BACKEND'S PAGINATION IS NOT THE CALLER'S. The listing door applies its own keyset cursor AFTER the
    authorization filter, because a backend `limit` truncates BEFORE the filter, so a page could answer short and
    hand out a cursor that skips everything the filter removed. Reading only the backend's first page has the same
    failure in another place: against a paginating backend the door answers a short list with a cursor that looks
    complete, and the dropped rows are indistinguishable from rows the caller may not read. So this drains, as
    `collect_descendants` does on the destructive path.
    """
    seen: list[str] = []
    token: str | None = None
    response = ListNamespacesResponse(namespaces=[])
    for _ in range(_MAX_LIST_PAGES):
        response = await run_in_threadpool(native.call, ns, "list_namespaces", ListNamespacesRequest(id=segments, page_token=token))
        seen.extend(response.namespaces or [])
        token = response.page_token or None
        if not token:
            break
    else:
        # A token still outstanding at the ceiling is a PARTIAL enumeration, and a partial listing that
        # answers 200 is exactly the silence this drain exists to remove. Logged like its sibling.
        log.warning("namespace_list_truncated", extra={"namespace": segments, "kind": "namespaces"})
    return response, sorted(set(seen))


class Cascade(BaseModel):
    """One cascade as its door asks for it: the namespace it drops, who drops it, and how."""

    model_config = ConfigDict(frozen=True)

    segments: list[str]
    root_uuid: str
    #: The uuid of the namespace the dropped one sits in; ``None`` at a root.
    parent_uuid: str | None
    #: The cascade's own id, which its rows and its announcements carry.
    drop: str
    dropped_by: str | None
    #: The days the subtree stays recoverable; 0 destroys it.
    grace_days: float
    #: Whether the caller overrides the protection of what the cascade removes.
    force: bool


async def trash_subtree[T](
    ns: LanceNamespace,
    settings: CatalogStore,
    database: Database,
    *,
    cascade: Cascade,
    descendants: list[GovernedObject],
    owe: Callable[[AsyncSession], Awaitable[T]],
    unidentified: Sequence[UnidentifiedTable],
) -> tuple[list[GovernedObject], list[UnidentifiedTable], T]:
    """Detach the subtree into the trash, the recoverable half of a cascade: the tables it detached, those of
    ``unidentified`` it detached, and what ``owe`` answered in the transaction that marked the subtree dropped.

    The backend's own cascade destroys its children inside one native call, and an undrop re-registers bytes that are
    still there, so a recoverable cascade never reaches that call. It does what the table door does, for the whole
    subtree at once:

    1. every listed table's name is resolved again ([[LH-586]]), and every namespace described while it stands, which is
       the only copy of the properties an undrop rebuilds it with;
    2. ONE TRANSACTION MARKS EVERY OBJECT DROPPED (ADR 0230 §1), each row naming its parent's uuid and the cascade's
       root, so the namespace undrop restores exactly this cascade ([[LH-525]]). The mark's condition is the drop's
       whole judgement, so a descendant protected, dropped or renamed since its resolution refuses the cascade with
       nothing changed, and ``owe`` marks the cascade's event owed in the same transaction;
    3. each table is deregistered (pointer detached, bytes untouched), then each of ``unidentified``
       (:func:`detach_unidentified_table`), and each namespace, deepest first, dropped empty;
    4. the detach is confirmed on every row.

    A cascade that stops after step 2 is completed by the catalog on its own (`catalog.api.owed_steps`), since every
    row is owed its detach, and a namespace's owed drop detaches the tables no uuid identifies in it first. A listed
    table that left before its turn is marked and detached by no one, and is not among the tables answered. Each of
    ``unidentified`` has no row to mark, so it is kept by no trash: the undrop does not bring it back, and its bytes stay
    where a ``register_table`` can attach them.

    Raises:
        ProtectedTableError: A table of the subtree is protected and the cascade does not override it; nothing changed.
        ProtectedContainerError: A namespace of it is; nothing changed.
        ConcurrentModificationError: Something of the subtree changed, or another request is acting on it; nothing changed.
        LeftToTheCatalogError: The subtree is marked and a step after the mark was refused (a table no uuid identifies
            replaced since the listing among them); the catalog completes the drop.
    """
    uuid_at = {tuple(item.segments): item.uuid for item in descendants} | {tuple(cascade.segments): cascade.root_uuid}

    def parent_of(child: list[str]) -> str | None:
        return uuid_at.get(tuple(child[:-1]), cascade.parent_uuid)

    # Deepest-first, so every namespace is empty by the time its own drop runs.
    child_namespaces = sorted((item.segments for item in descendants if item.kind == "namespace"), key=len, reverse=True)
    listed = await _resolve_listed_tables(ns, database, [item for item in descendants if item.kind == "table"])
    objects = [
        trashing.Dropped(
            kind="table",
            uuid=item.uuid,
            dropped_as=fga_ids.canonical_object_id(item.segments),
            location=str(resolved.location),
            dropped_by=cascade.dropped_by,
            namespace_uuid=parent_of(item.segments),
            cascade=cascade.root_uuid,
            revision=_revision(resolved),
        )
        for item, resolved in listed
    ]
    # A failure before the mark's transaction commits changed nothing; a failure of its commit may have marked the
    # cascade, which the catalog then completes.
    for child in [*child_namespaces, cascade.segments]:
        # Read before the drop removes the `__manifest` row that is their only copy.
        described = await run_in_threadpool(native.call, ns, "describe_namespace", DescribeNamespaceRequest(id=child))
        # The backend drops by name, so the namespace the walk listed is asked for in what it describes, the last
        # read before the mark: one created under the name since would be dropped, and kept under the listed uuid.
        object_uuids.require_standing_as_identified(child, identified=uuid_at[tuple(child)], standing=uuid_of(described.properties))
        objects.append(
            trashing.Dropped(
                kind="namespace",
                uuid=uuid_at[tuple(child)],
                dropped_as=fga_ids.canonical_object_id(child),
                dropped_by=cascade.dropped_by,
                namespace_uuid=parent_of(child),
                cascade=cascade.root_uuid,
                properties=described.properties,
            )
        )
    async with database.writing() as session:
        await _mark_the_subtree(session, objects, cascade)
        owed = await owe(session)
    # MARKED FIRST, DETACHED SECOND, as at the table door: a cascade that stops between the two leaves rows marked
    # dropped on objects still registered, which the catalog completes; the other order would leave bytes no row leads to.
    try:
        held = await _Held.read(database, cascade)
        await _detach(ns, held, tables=[item.segments for item, _ in listed], namespaces=[])
        detached = [table for table in unidentified if await _detach_unidentified_held(ns, settings, database, held=held, table=table)]
        await _detach(ns, held, tables=[], namespaces=[*child_namespaces, cascade.segments])
    except Exception as exc:
        await trashing.leave_to_the_catalog(database, [each.uuid for each in objects], by=cascade.drop)
        if isinstance(exc, LanceNamespaceError) and not isinstance(exc, ServiceUnavailableError | InternalError | request_lease.ChangeLanded):
            # The mark is the cascade, so a refusal past it reports a drop the catalog completes: answered as one that
            # changed nothing, it would withdraw the announcements of the tables the mark already dropped.
            name = fga_ids.canonical_object_id(cascade.segments)
            raise request_lease.LeftToTheCatalogError(f"the drop of namespace {name} is marked and the catalog completes it: {exc}") from exc
        raise
    async with database.writing() as session:
        await trashing.confirm_drops(session, [each.uuid for each in objects], drop=cascade.drop)
    # [[LH-204]] Each trashed table keeps its row, and so its location, until its undrop or the purge.
    return [item for item, _ in listed], detached, owed


async def _detach_unidentified_held(ns: LanceNamespace, settings: CatalogStore, database: Database, *, held: _Held, table: UnidentifiedTable) -> bool:
    """Detach ``table``, which no uuid identifies, while the cascade holds its steps; whether this cascade detached it."""
    held.require(table.segments)
    return await detach_unidentified_table(ns, settings, database, table=table, forget_base_record=False)


class _Held(BaseModel):
    """Until when a cascade holds the steps its mark owes: one transaction marked every object from one instant, so one
    reading of the root's step, on the database's clock, times them all, and each detach is judged against it without
    a round trip."""

    model_config = ConfigDict(frozen=True)

    until: float

    @classmethod
    async def read(cls, database: Database, cascade: Cascade) -> _Held:
        """Read how long the cascade still holds its steps for.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
        """
        left = await trashing.step_held_for(database, cascade.root_uuid, by=cascade.drop, within=retirement.STEP_HELD)
        return cls(until=time.monotonic() + (left.total_seconds() if left is not None else 0.0))

    def require(self, segments: list[str]) -> None:
        """Refuse to act on ``segments`` by name once the cascade no longer holds its steps: the catalog settles them
        from there, and the name may name another object by now.

        Raises:
            ConcurrentModificationError: The steps' lease has all but run; the catalog completes the drop.
        """
        if time.monotonic() >= self.until:
            raise retirement.past_its_lease(fga_ids.canonical_object_id(segments))


async def _detach(ns: LanceNamespace, held: _Held, *, tables: list[list[str]], namespaces: list[list[str]]) -> None:
    """Detach each of ``tables`` and drop each of ``namespaces``, in the order given, each only while the cascade holds
    its steps; one the catalog settled while the request was held up is gone already."""
    for table in tables:
        held.require(table)
        with suppress(TableNotFoundError):
            await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=table))
    for namespace in namespaces:
        held.require(namespace)
        with suppress(NamespaceNotFoundError):
            await run_in_threadpool(native.call, ns, "drop_namespace", DropNamespaceRequest(id=namespace))


async def _resolve_listed_tables(ns: LanceNamespace, database: Database, tables: list[GovernedObject]) -> list[tuple[GovernedObject, ResolvedTable]]:
    """Each of ``tables`` that still stands under the name a cascade listed it by, with its resolution now.

    Every name is resolved concurrently: independent reads whose results are only collected, so a subtree of N tables
    pays no N sequential round trips. Each table's mark then lands only on the row its resolution read
    (:attr:`trashing.Dropped.revision`), so a table that changed since answers the cascade 409.

    Raises:
        ConcurrentModificationError: Another table holds a listed name now.
    """
    resolved_all = await asyncio.gather(*(run_in_threadpool(table_claims.resolve, ns, database, item.segments) for item in tables))
    return [(item, resolved) for item, resolved in zip(tables, resolved_all, strict=True) if table_claims.still_listed(resolved, listed_uuid=item.uuid)]


def _revision(resolved: ResolvedTable) -> int | None:
    return resolved.claim.revision if resolved.claim is not None else None


async def _mark_the_subtree(session: AsyncSession, objects: list[trashing.Dropped], cascade: Cascade) -> None:
    """Mark every one of ``objects`` dropped by ``cascade`` in ``session``'s transaction, all or none.

    Raises:
        ProtectedTableError: A table among them is protected and the cascade does not override it.
        ProtectedContainerError: A namespace among them is.
        ConcurrentModificationError: One of them is in the trash already (another drop marked it first), or its row owes a
            step: the drift repair's judgement holds a namespace's for at most a request's lease, so a retry lands.
    """
    marked = await trashing.mark_dropped(session, objects, drop=cascade.drop, grace_days=cascade.grace_days, force=cascade.force)
    left = [each for each in objects if each.uuid not in marked]
    if not left:
        return
    protected, _ = await trashing.refused_as(session, [each.uuid for each in left])
    for each in left:
        protections.require_not_protected(each.uuid in protected, kind=each.kind, obj_id=each.dropped_as, force=False)
    raise ConcurrentModificationError(
        f"cannot drop namespace {fga_ids.canonical_object_id(cascade.segments)}: {left[0].kind} {left[0].dropped_as} was dropped, or is held by "
        "another request, while this request was being served; retry"
    )


async def destroy_subtree(
    ns: LanceNamespace,
    settings: CatalogStore,
    database: Database,
    *,
    cascade: Cascade,
    descendants: list[GovernedObject],
    unidentified: Sequence[UnidentifiedTable],
) -> AsyncIterator[list[str]]:
    """Destroy the subtree BOTTOM-UP, ourselves (#117), yielding each table as it goes.

    `drop_namespace(behavior=Cascade)` is not implemented by the `dir` backend the chart runs — it
    answers `NamespaceNotEmpty` for EVERY casing (probed directly against the library). Left to the backend, a
    non-empty namespace cannot be dropped at all, forced or not, and `purge=true`, the no-undrop opt-out, does
    nothing; so the destroying cascade is walked here.

    The walk is the same shape as `trash_subtree`'s, minus the trash records: tables first (each one's row is
    removed and its bytes left at the location it is described at for maintenance's task to delete,
    `tables.destroy.destroy_table`, [[LH-532]], [[LH-618]]), then namespaces
    deepest-first so each is empty when its own drop runs, then the cascaded root. Not atomic, and
    deliberately so: a mid-loop failure leaves a SMALLER subtree that the same call can finish on a
    retry, which is strictly better than the all-or-nothing native call it replaces (that one simply
    refused). An already-absent child is tolerated: drift, not an error.

    Each destroyed table's base record and its row stay until the purge has deleted its bytes and ends the row
    ([[LH-279]], [[LH-204]]): the record names the data directories the purge deletes, and the row keeps a register
    from adopting bytes on their way out. A table that held no dataset has both ended in the request.

    Each table is yielded once this cascade has removed it, so the caller announces it before the next one goes
    ([[LH-495]]): the retry lists only what still stands, so a table the first attempt destroyed is announced then or
    not at all. A listed table that left before its turn (:func:`_destroy_listed_table`) is yielded by no one: its own
    drop announced and ended it, or a rename carried it out alive, and the caller ends only what was yielded.

    A table's row is marked dropped as residue right before its ``__manifest`` row goes (`retirement.destroy_held`),
    naming its uuid and its parent namespace's: the root's or the descendant namespace's it sits in.

    Each of ``unidentified`` is detached after the tables and before the namespaces (:func:`detach_unidentified_table`)
    and yielded once detached, for the caller's ``table_deregistered``, which names it by name: no row names its bytes
    for the purge, so they stay, and it holds nothing under a uuid for an ending to end.
    """
    segments, root_uuid = cascade.segments, cascade.root_uuid
    storage_options = settings.storage_options()
    uuid_at = {tuple(item.segments): item.uuid for item in descendants} | {tuple(segments): root_uuid}
    tables = [item for item in descendants if item.kind == "table"]
    child_namespaces = sorted((item.segments for item in descendants if item.kind == "namespace"), key=len, reverse=True)
    # SEQUENTIAL, DELIBERATELY (catalog-api-11 asked about this loop and the answer is no). Every call
    # here removes a table for good, and the ordered partial progress is the property the docstring above trades
    # for: a mid-loop failure must leave a strictly SMALLER subtree that the same call finishes on a
    # retry, and the namespace drops must run deepest-first so each is empty when its own drop lands.
    # Concurrency buys latency on a path nobody is waiting on and costs both of those.
    #
    # [[LH-204]] BEFORE ANYTHING IS DESTROYED, every table's location is checked against the rows: a
    # location another table holds refuses the whole cascade, as a protected descendant does. So is every table a
    # registered clone outside the subtree reads (ADR 0198 §1), and the clones inside it go before their sources.
    located: dict[tuple[str, ...], str] = {}
    for item in tables:
        with suppress(TableNotFoundError):
            doomed: DescribeTableResponse = await run_in_threadpool(native.call, ns, "describe_table", DescribeTableRequest(id=item.segments))
            if doomed.location:
                await run_in_threadpool(
                    partial(
                        table_claims.require_no_other_holder, database, doomed.location, table=fga_ids.canonical_object_id(item.segments), table_uuid=item.uuid
                    )
                )
                located[tuple(item.segments)] = doomed.location
    carried = {
        key: await run_in_threadpool(partial(destroy.clone_readers, location, storage_options, table=fga_ids.canonical_object_id(list(key))))
        for key, location in located.items()
    }
    try:
        order = clone_sources.destroy_order({key: clone_sources.tag_of(location) for key, location in located.items()}, carried)
    except clone_sources.ReadFromOutsideError as exc:
        log.warning(
            "cascade_refused_clone_sources",
            extra={"namespace": segments, "read": {fga_ids.canonical_object_id(list(k)): sorted(v) for k, v in exc.read.items()}},
        )
        raise InvalidTableStateError(
            f"namespace {fga_ids.canonical_object_id(segments)} cannot be destroyed: {len(exc.read)} table(s) in it are read by registered clones outside "
            "it; drop or deregister those clones first, or drop the namespace recoverably"
        ) from exc
    tables = sorted(tables, key=lambda item: order.index(tuple(item.segments)) if tuple(item.segments) in located else len(order))
    for item in tables:
        if await _destroy_listed_table(ns, settings, database, item=item, cascade=cascade, namespace_uuid=uuid_at.get(tuple(item.segments[:-1]))):
            yield item.segments
    for table in unidentified:
        if await detach_unidentified_table(ns, settings, database, table=table, forget_base_record=False):
            yield table.segments
    for child in child_namespaces:
        with suppress(NamespaceNotFoundError):
            await run_in_threadpool(native.call, ns, "drop_namespace", DropNamespaceRequest(id=child))
    # The root by name, once the name is asked to hold it still: the walk took the time a drop and a create need. A root
    # already gone is the drift the drops above tolerate; one another namespace replaced is refused.
    standing = await run_in_threadpool(object_uuids.resolve_namespace_uuid, ns, segments)
    if standing is not None:
        object_uuids.require_standing_as_identified(segments, identified=root_uuid, standing=standing)
    with suppress(NamespaceNotFoundError):
        await run_in_threadpool(native.call, ns, "drop_namespace", DropNamespaceRequest(id=segments))


async def _destroy_listed_table(
    ns: LanceNamespace, settings: CatalogStore, database: Database, *, item: GovernedObject, cascade: Cascade, namespace_uuid: str | None
) -> bool:
    """Destroy one table a cascade listed, as the drop door destroys one; whether this cascade removed it.

    The table's name is resolved again as its turn comes ([[LH-586]]), and its row is marked at the revision that
    resolution read, so the bytes deleted are those of the row removed ([[LH-532]]) and a rename landing since answers
    409 rather than carrying it out of a cascade that then ends its grants. ``False`` for a table that left the namespace
    since the listing: it is neither destroyed, announced nor ended here. It is destroyed as the table door destroys one
    (`retirement.destroy_held`): marked dropped as residue in the statement that judges its protection, a clone's ending
    filed, its ``__manifest`` row removed, and its bytes and what it kept left to the purge.

    Raises:
        ConcurrentModificationError: The table changed, or another request is acting on it; nothing of it changed here.
        ProtectedTableError: It was protected since the door's check and the cascade does not override it.
        TableBytesLeftError: Its row is gone and a location holding no dataset could not be emptied, as at the drop door.
    """
    claims = table_claims.claims_of(settings, database)
    resolved = await run_in_threadpool(table_claims.resolve, ns, database, item.segments)
    if not table_claims.still_listed(resolved, listed_uuid=item.uuid):
        return False
    held = retirement.HeldDrop(
        ns=ns,
        settings=settings,
        database=database,
        table=resolved,
        claims=claims,
        canonical=fga_ids.canonical_object_id(item.segments),
        dropping=retirement.Dropping(
            segments=item.segments,
            table_uuid=item.uuid,
            known=DatasetUuids(table_uuid=item.uuid, namespace_uuid=namespace_uuid),
            dropped_by=cascade.dropped_by,
            drop=cascade.drop,
            grace=0,
            force=cascade.force,
            door="namespace_cascade",
        ),
    )
    try:
        await retirement.destroy_held(held, so=settings.storage_options(), owe=_owe_nothing)
    except TableNotFoundError:
        # The ``__manifest`` row went by another hand after the mark, so the table is not this cascade's to announce or end.
        return False
    return True


async def _owe_nothing(session: AsyncSession) -> None:
    del session


async def detach_unidentified_table(
    ns: LanceNamespace, settings: CatalogStore, database: Database, *, table: UnidentifiedTable, forget_base_record: bool
) -> bool:
    """Detach one table a cascade listed that no uuid identifies, as the estate admin's deregister detaches one
    (:func:`retirement.detach_unidentified`, [[LH-534]]); ``False`` for one gone since the listing. The namespace door's
    cascade and the warehouse's both end such a table here.

    A cascade ends it however it removes the rest: the table holds nothing the catalog could end or keep for an undrop, so
    once its name is gone from ``__manifest`` its bytes are where a ``register_table`` can attach them again, as a
    detached identified table's are. Refusing it instead would leave every namespace holding one undroppable by anyone
    but the estate admin. No request deletes its bytes, since no row names them for the purge; ``forget_base_record``
    forgets the base record kept at its location, for a cascade whose bytes go with the bucket.

    Raises:
        ConcurrentModificationError: The name leads to another location, or a row holds the location since the listing.
    """
    canonical = fga_ids.canonical_object_id(table.segments)
    resolved = await run_in_threadpool(table_claims.resolve, ns, database, table.segments)
    if resolved.location is None:
        return False
    if resolved.location != table.location or resolved.claim is not None:
        log.warning("cascade_refused_replaced_table", extra={"table": canonical, "listed": table.location, "found": resolved.location})
        raise ConcurrentModificationError(f"cannot remove {canonical}: another table took its name while this request was being served; retry")
    try:
        await retirement.detach_unidentified(ns, database, table=resolved, segments=table.segments)
    except TableNotFoundError:
        # The ``__manifest`` row went by another hand since the resolution; the detach put its hold back.
        return False
    if forget_base_record:
        await run_in_threadpool(partial(base_registry.forget_base_record, database, table.location, uuid=None, storage_options=settings.storage_options()))
    log.warning("cascade_detached_unidentified_table", extra={"table": canonical, "location": table.location})
    return True
