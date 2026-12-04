"""A namespace's subtree, walked and removed: the listings a cascade and a filtered page drain to their end, the
recoverable cascade that detaches every table into the trash, and the destroying one that deletes bottom-up.

The door authorizes the caller, identifies what stands under the namespace, holds the subtree to its protection and
announces what goes; nothing here reads a request or a grant.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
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
    InvalidTableStateError,
    LanceNamespace,
    ListNamespacesRequest,
    ListNamespacesResponse,
    ListTablesRequest,
    ListTablesResponse,
    NamespaceNotFoundError,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import native
from catalog.core.config import CatalogStore
from catalog.core.identifiers import MAX_NAMESPACE_DEPTH
from catalog.services import object_uuids, protections, table_claims, trashing
from catalog.services.governed_object import GovernedObject
from catalog.services.tables import destroy, retirement
from lakehouse.database import CommitOutcomeUnknownError, Database
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.naming import uuid_of
from lakehouse.records import clone_sources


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
    #: The cascade's own id, which its fences, its rows and its announcements carry.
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
) -> tuple[list[GovernedObject], T]:
    """Detach the subtree into the trash, the recoverable half of a cascade: the tables it detached, and what ``owe``
    answered in the transaction that marked the subtree dropped.

    The backend's own cascade destroys its children inside one native call, and an undrop re-registers bytes that are
    still there, so a recoverable cascade never reaches that call. It does what the table door does, for the whole
    subtree at once:

    1. every listed table's name is resolved again and its claim fenced under the cascade's id
       (:func:`table_claims.fence_listed`, [[LH-586]]), and every namespace described while it stands, which is the only
       copy of the properties an undrop rebuilds it with;
    2. ONE TRANSACTION MARKS EVERY OBJECT DROPPED (ADR 0230 §1), each row naming its parent's uuid and the cascade's
       root, so the namespace undrop restores exactly this cascade ([[LH-525]]). The mark's condition is the drop's
       whole judgement, so a descendant protected or dropped since the door's check refuses the cascade with nothing
       changed, and ``owe`` marks the cascade's event owed in the same transaction;
    3. each table is deregistered (pointer detached, bytes untouched) and each namespace, deepest first, dropped empty;
    4. the detach is confirmed on every row and the fences lifted.

    A cascade that stops after step 2 is completed by the catalog on its own (`catalog.api.owed_steps`), since every
    row is owed its detach. A listed table that left before its turn is marked and detached by no one, and is not among
    the tables answered.

    Raises:
        ProtectedTableError: A table of the subtree is protected and the cascade does not override it; nothing changed.
        ProtectedContainerError: A namespace of it is; nothing changed.
        ConcurrentModificationError: Something of the subtree changed, or another request is acting on it.
    """
    uuid_at = {tuple(item.segments): item.uuid for item in descendants} | {tuple(cascade.segments): cascade.root_uuid}

    def parent_of(child: list[str]) -> str | None:
        return uuid_at.get(tuple(child[:-1]), cascade.parent_uuid)

    claims = table_claims.judged_claims(settings, database)
    # Deepest-first, so every namespace is empty by the time its own drop runs.
    child_namespaces = sorted((item.segments for item in descendants if item.kind == "namespace"), key=len, reverse=True)
    fenced = await _fence_listed_tables(ns, claims, [item for item in descendants if item.kind == "table"], token=cascade.drop)
    lift = partial(_lift_fences, claims, [fence for _, fence in fenced])
    try:
        objects = [
            trashing.Dropped(
                kind="table",
                uuid=item.uuid,
                dropped_as=fga_ids.canonical_object_id(item.segments),
                location=fence.location,
                dropped_by=cascade.dropped_by,
                namespace_uuid=parent_of(item.segments),
                cascade=cascade.root_uuid,
            )
            for item, fence in fenced
        ]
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
    except CommitOutcomeUnknownError:
        # The mark may have applied: the fences stay, and the catalog settles the cascade where it did.
        raise
    except Exception:
        await lift()
        raise
    # MARKED FIRST, DETACHED SECOND, as at the table door: a cascade that stops between the two leaves rows marked
    # dropped on objects still registered, which the catalog completes; the other order would leave bytes no row leads to.
    try:
        held = await _Held.read(database, cascade)
        await _detach(ns, held, tables=[item.segments for item, _ in fenced], namespaces=[*child_namespaces, cascade.segments])
    except Exception:
        await trashing.leave_to_the_catalog(database, [each.uuid for each in objects], by=cascade.drop)
        raise
    async with database.writing() as session:
        await trashing.confirm_drops(session, [each.uuid for each in objects], drop=cascade.drop)
    # [[LH-204]] Each trashed table keeps its location's claim until its undrop or the purge; only the fence goes.
    await lift()
    return [item for item, _ in fenced], owed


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


async def _fence_listed_tables(
    ns: LanceNamespace, claims: table_claims.TableClaims, tables: list[GovernedObject], *, token: str
) -> list[tuple[GovernedObject, table_claims.DoorFence]]:
    """Each of ``tables`` that still stands under the name a cascade listed it by, with the fence now holding its claim.

    Every name is resolved first, concurrently: independent reads whose results are only collected, so a subtree of N
    tables pays no N sequential round trips before its first fence. Each claim is then fenced in turn under the reading
    its resolution made, so a table that changed since answers 409 at its fence.

    Raises:
        ConcurrentModificationError: A table changed, or another request is acting on it; no fence of this call stands.
    """
    resolved_all = await asyncio.gather(*(run_in_threadpool(table_claims.resolve, ns, claims, item.segments) for item in tables))
    fenced: list[tuple[GovernedObject, table_claims.DoorFence]] = []
    try:
        for item, resolved in zip(tables, resolved_all, strict=True):
            fence = await run_in_threadpool(partial(table_claims.fence_listed, ns, claims, resolved, listed_uuid=item.uuid, verb="drop", token=token))
            if fence is not None:
                fenced.append((item, fence))
    except Exception:
        await _lift_fences(claims, [fence for _, fence in fenced])
        raise
    return fenced


async def _lift_fences(claims: table_claims.TableClaims, fences: list[table_claims.DoorFence]) -> None:
    for fence in fences:
        await run_in_threadpool(table_claims.lift_fence, claims, fence)


async def _mark_the_subtree(session: AsyncSession, objects: list[trashing.Dropped], cascade: Cascade) -> None:
    """Mark every one of ``objects`` dropped by ``cascade`` in ``session``'s transaction, all or none.

    Raises:
        ProtectedTableError: A table among them is protected and the cascade does not override it.
        ProtectedContainerError: A namespace among them is.
        ConcurrentModificationError: One of them is in the trash already: another drop marked it first.
    """
    marked = await trashing.mark_dropped(session, objects, drop=cascade.drop, grace_days=cascade.grace_days, force=cascade.force)
    left = [each for each in objects if each.uuid not in marked]
    if not left:
        return
    protected, _ = await trashing.refused_as(session, [each.uuid for each in left])
    for each in left:
        protections.require_not_protected(each.uuid in protected, kind=each.kind, obj_id=each.dropped_as, force=False)
    raise ConcurrentModificationError(
        f"cannot drop namespace {fga_ids.canonical_object_id(cascade.segments)}: {left[0].kind} {left[0].dropped_as} was dropped while this request "
        "was being served; list the namespace and retry"
    )


async def destroy_subtree(
    ns: LanceNamespace, settings: CatalogStore, database: Database, *, cascade: Cascade, descendants: list[GovernedObject]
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

    Each destroyed table's base record and location claim stay until the purge has deleted its bytes and ends its row
    ([[LH-279]], [[LH-204]]): the record names the data directories the purge deletes, and the claim keeps a register
    from adopting bytes on their way out. A table that held no dataset has both ended in the request.

    Each table is yielded once this cascade has removed it, so the caller announces it before the next one goes
    ([[LH-495]]): the retry lists only what still stands, so a table the first attempt destroyed is announced then or
    not at all. A listed table that left before its turn (:func:`_destroy_listed_table`) is yielded by no one: its own
    drop announced and ended it, or a rename carried it out alive, and the caller ends only what was yielded.

    A table's row is marked dropped as residue right before its ``__manifest`` row goes (`retirement.destroy_fenced`),
    naming its uuid and its parent namespace's: the root's or the descendant namespace's it sits in.
    """
    segments, root_uuid = cascade.segments, cascade.root_uuid
    claims = table_claims.judged_claims(settings, database)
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
    # [[LH-204]] BEFORE ANYTHING IS DESTROYED, every table's location is checked against its claim: a
    # location another live table holds refuses the whole cascade, as a protected descendant does. So is every table a
    # registered clone outside the subtree reads (ADR 0198 §1), and the clones inside it go before their sources.
    located: dict[tuple[str, ...], str] = {}
    for item in tables:
        with suppress(TableNotFoundError):
            doomed: DescribeTableResponse = await run_in_threadpool(native.call, ns, "describe_table", DescribeTableRequest(id=item.segments))
            if doomed.location:
                await run_in_threadpool(table_claims.require_no_other_holder, ns, claims, doomed.location, table=fga_ids.canonical_object_id(item.segments))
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
    """Destroy one table a cascade listed, under the fence the drop door holds its table by; whether this cascade removed it.

    The table's name is resolved again as its turn comes and its claim fenced (:func:`table_claims.fence_listed`,
    [[LH-586]]), so the bytes deleted are those of the row removed ([[LH-532]]) and a rename landing while the table
    goes answers 409 rather than carrying it out of a cascade that then ends its grants. ``False`` for a table that
    left the namespace since the listing: it is neither destroyed, announced nor ended here. From the fence on it is
    destroyed as the table door destroys one (`retirement.destroy_fenced`): marked dropped as residue in the statement
    that judges its protection, a clone's ending filed, its row removed, and its bytes and what it kept left to the purge.

    Raises:
        ConcurrentModificationError: The table changed, or another request is acting on it; nothing of it changed here.
        ProtectedTableError: It was protected since the door's check and the cascade does not override it.
        TableBytesLeftError: Its row is gone and a location holding no dataset could not be emptied, as at the drop door.
    """
    claims = table_claims.judged_claims(settings, database)
    resolved = await run_in_threadpool(table_claims.resolve, ns, claims, item.segments)
    fenced = await run_in_threadpool(partial(table_claims.fence_listed, ns, claims, resolved, listed_uuid=item.uuid, verb="drop", token=cascade.drop))
    if fenced is None:
        return False
    held = retirement.FencedDrop(
        ns=ns,
        settings=settings,
        database=database,
        table=resolved,
        fenced=fenced,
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
        await retirement.destroy_fenced(held, so=settings.storage_options(), owe=_owe_nothing)
    except TableNotFoundError:
        # The row went by a hand the fence does not bind, so the table is not this cascade's to announce or end.
        return False
    return True


async def _owe_nothing(session: AsyncSession) -> None:
    del session
