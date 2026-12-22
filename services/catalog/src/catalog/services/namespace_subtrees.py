"""Lists everything beneath a namespace, and drops it all: into the trash, or for good.

Nothing here checks what the caller may do. Authorize the caller and check the subtree's protection before a drop.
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
from catalog.core.config import CatalogStore, shared_lance_session
from catalog.core.identifiers import MAX_NAMESPACE_DEPTH
from catalog.services import namespace_fences, object_uuids, protections, request_lease, table_claims, trashing
from catalog.services.governed_object import GovernedObject, UnidentifiedTable
from catalog.services.table_claims import ResolvedTable
from catalog.services.tables import destroy, retirement
from lakehouse.database import Database
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.naming import uuid_of
from lakehouse.problems.outage import store_refusal
from lakehouse.records import base_registry, clone_sources, namespace_index
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

#: The most pages one listing reads, so that a backend whose page tokens never end cannot keep it going forever.
_MAX_LIST_PAGES = 1000


def collect_descendants(ns: LanceNamespace, segments: list[str]) -> list[tuple[str, list[str]]]:
    """Every table and namespace beneath a namespace, at any depth, as `("table" | "namespace", segments)`. Blocks.

    Call it before a drop, because the grants of what is dropped must be revoked and nothing can be listed afterwards.
    Tables that are only declared are included, since they have grants too.

    A tree deeper than `MAX_NAMESPACE_DEPTH`, or a listing longer than `_MAX_LIST_PAGES`, is cut short with a warning in
    the log. The grants of what was left out are then not revoked.
    """
    if len(segments) >= MAX_NAMESPACE_DEPTH:
        log.warning("namespace_depth_capped", extra={"namespace": segments, "cap": MAX_NAMESPACE_DEPTH})
        return []
    found: list[tuple[str, list[str]]] = []
    token: str | None = None
    for _ in range(_MAX_LIST_PAGES):
        tables = ListTablesResponse.model_validate(native.call(ns, "list_tables", ListTablesRequest(id=segments, include_declared=True, page_token=token)))
        found.extend(("table", [*segments, name]) for name in tables.tables or [])
        token = tables.page_token or None
        if not token:
            break
    else:
        log.warning("namespace_list_truncated", extra={"namespace": segments, "kind": "tables"})
    token = None
    for _ in range(_MAX_LIST_PAGES):
        children = ListNamespacesResponse.model_validate(native.call(ns, "list_namespaces", ListNamespacesRequest(id=segments, page_token=token)))
        for name in children.namespaces or []:
            child = [*segments, name]
            found.append(("namespace", child))
            found.extend(collect_descendants(ns, child))
        token = children.page_token or None
        if not token:
            break
    else:
        log.warning("namespace_list_truncated", extra={"namespace": segments, "kind": "namespaces"})
    return found


async def drain_tables(ns: LanceNamespace, segments: list[str]) -> tuple[ListTablesResponse, list[str]]:
    """Every table directly in a namespace, declared ones included, read as `drain_namespaces` reads namespaces.

    Returns:
        The backend's last response, and the names of all pages, sorted.
    """
    seen: list[str] = []
    token: str | None = None
    response = ListTablesResponse(tables=[])
    for _ in range(_MAX_LIST_PAGES):
        answer = await run_in_threadpool(native.call, ns, "list_tables", ListTablesRequest(id=segments, include_declared=True, page_token=token))
        response = ListTablesResponse.model_validate(answer)
        seen.extend(response.tables or [])
        token = response.page_token or None
        if not token:
            break
    else:
        log.warning("namespace_list_truncated", extra={"namespace": segments, "kind": "tables"})
    return response, sorted(set(seen))


async def drain_namespaces(ns: LanceNamespace, segments: list[str]) -> tuple[ListNamespacesResponse, list[str]]:
    """Every namespace directly in a namespace, from all of the backend's pages.

    Filter the names by what the caller may see, and only then cut them into the caller's pages. A backend page that is
    filtered afterwards comes out short, and the caller cannot tell a missing name from one it may not see.

    A listing longer than `_MAX_LIST_PAGES` is cut short with a warning in the log.

    Returns:
        The backend's last response, and the names of all pages, sorted.
    """
    seen: list[str] = []
    token: str | None = None
    response = ListNamespacesResponse(namespaces=[])
    for _ in range(_MAX_LIST_PAGES):
        answer = await run_in_threadpool(native.call, ns, "list_namespaces", ListNamespacesRequest(id=segments, page_token=token))
        response = ListNamespacesResponse.model_validate(answer)
        seen.extend(response.namespaces or [])
        token = response.page_token or None
        if not token:
            break
    else:
        log.warning("namespace_list_truncated", extra={"namespace": segments, "kind": "namespaces"})
    return response, sorted(set(seen))


def recorded_uuids(root: str, storage_options: StorageOptions) -> dict[str, str]:
    """The uuid of every namespace the index at `root` records, by full name, without those that carry none. Blocks.

    Raises:
        ServiceUnavailableError: The store did not answer.
        LanceNamespaceError: The store refused the read, or Lance could not make it.
    """
    try:
        recorded = namespace_index.recorded_namespaces([root], storage_options, session=shared_lance_session())
    except (OSError, ValueError, RuntimeError) as exc:
        raise store_refusal(exc, reading=f"the namespaces under {root}", so="nothing is listed") from exc
    return {name: uuid for uuid, name in recorded.by_uuid.items()}


class Cascade(BaseModel):
    """A request to drop a namespace with everything beneath it."""

    model_config = ConfigDict(frozen=True)

    #: The name of the namespace to drop.
    segments: list[str]
    root_uuid: str
    #: The uuid of the namespace that contains it. `None` at the top level.
    parent_uuid: str | None
    #: The uuids of every namespace above it, for a drop that can be undone. Empty for one that destroys.
    above: list[str]
    #: The id of the fence the request raised on it.
    fence: str
    #: An id for this drop, written on every row it marks.
    drop: str
    dropped_by: str | None
    #: How many days the subtree can be restored. 0 destroys it.
    grace_days: float
    #: Whether to drop protected tables and namespaces too.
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
    """Move a namespace and everything beneath it to the trash. The tables' files stay where they are.

    One transaction first marks every row as dropped, or none. Then each table and namespace is taken out of the backend's
    index. If that stops half-way the drop still counts, and the catalog's timer completes it.

    Args:
        ns: The backend.
        settings: The catalog's store settings.
        database: The catalog's database.
        cascade: The request.
        descendants: Everything beneath the namespace that has a uuid.
        owe: Runs in the transaction that marks the rows, to record the events to send.
        unidentified: The tables beneath it that have no uuid. They have no row, so restoring the namespace does not bring
            them back. Their files stay and can be registered again.

    Returns:
        The tables dropped, without those that had left the namespace since they were listed; the tables of `unidentified`
        dropped; and the result of `owe`.

    Raises:
        ProtectedTableError: A table is protected. Nothing changed.
        ProtectedContainerError: A namespace is protected. Nothing changed.
        ConcurrentModificationError: Something in the subtree changed, or another request holds it or is dropping a
            namespace above it. Nothing changed.
        LeftToTheCatalogError: The rows are marked and a later step was refused. The catalog completes the drop.
    """
    uuid_at = {tuple(item.segments): item.uuid for item in descendants} | {tuple(cascade.segments): cascade.root_uuid}

    def parent_of(child: list[str]) -> str | None:
        return uuid_at.get(tuple(child[:-1]), cascade.parent_uuid)

    # Deepest first, because the backend only drops an empty namespace.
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
    for child in [*child_namespaces, cascade.segments]:
        # The drop removes the only copy of a namespace's properties, which restoring it needs.
        described = await run_in_threadpool(native.call, ns, "describe_namespace", DescribeNamespaceRequest(id=child))
        # The backend drops by name, so a namespace created under this name since the listing would be dropped instead.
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
        # Before the marks lock a row, or it could deadlock with a drop raising its fence.
        await namespace_fences.keep_out_drops(session, cascade.above, resource="namespace", segments=cascade.segments)
        await _mark_the_subtree(session, objects, cascade)
        owed = await owe(session)
    # The rows are marked before anything leaves the index. In the other order, a stop in between would leave files that
    # nothing points to.
    try:
        held = await _Held.read(database, cascade)
        await _detach(ns, held, tables=[item.segments for item, _ in listed], namespaces=[])
        detached = [table for table in unidentified if await _detach_unidentified_held(ns, settings, database, held=held, table=table)]
        await _detach(ns, held, tables=[], namespaces=[*child_namespaces, cascade.segments])
        async with database.writing() as session:
            await trashing.confirm_drops(session, [each.uuid for each in objects], drop=cascade.drop)
    except Exception as exc:
        await trashing.leave_to_the_catalog(database, [each.uuid for each in objects], by=cascade.drop)
        # The drop has happened once the rows are marked. An ordinary refusal would say that nothing changed, and the events
        # of the dropped tables would be withdrawn.
        request_lease.raise_as_landed(f"the drop of namespace {fga_ids.canonical_object_id(cascade.segments)}", exc)
        raise
    return [item for item, _ in listed], detached, owed


async def _detach_unidentified_held(ns: LanceNamespace, settings: CatalogStore, database: Database, *, held: _Held, table: UnidentifiedTable) -> bool:
    """Run `detach_unidentified_table` if the cascade still holds its rows."""
    held.require(table.segments)
    return await detach_unidentified_table(ns, settings, database, table=table, forget_base_record=False)


class _Held(BaseModel):
    """How long a cascade may still act on the rows it marked. After that the catalog's timer may complete the drop.

    All rows were marked in one transaction, so the time left on the namespace's own row holds for every one of them.
    """

    model_config = ConfigDict(frozen=True)

    #: The end, on the clock of `time.monotonic`.
    until: float

    @classmethod
    async def read(cls, database: Database, cascade: Cascade) -> _Held:
        """Read the time left from the database; raises `ServiceUnavailableError` when it does not answer."""
        left = await trashing.step_held_for(database, cascade.root_uuid, by=cascade.drop, within=retirement.STEP_HELD)
        return cls(until=time.monotonic() + (left.total_seconds() if left is not None else 0.0))

    def require(self, segments: list[str]) -> None:
        """Refuse to act on a name once the time is up, because it may belong to another object by then.

        Raises:
            ConcurrentModificationError: The time is up. The catalog completes the drop.
        """
        if time.monotonic() >= self.until:
            raise retirement.past_its_lease(fga_ids.canonical_object_id(segments))


async def _detach(ns: LanceNamespace, held: _Held, *, tables: list[list[str]], namespaces: list[list[str]]) -> None:
    """Take the tables, then the namespaces, out of the backend's index in the order given. One already gone is skipped."""
    for table in tables:
        held.require(table)
        with suppress(TableNotFoundError):
            await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=table))
    for namespace in namespaces:
        held.require(namespace)
        with suppress(NamespaceNotFoundError):
            await run_in_threadpool(native.call, ns, "drop_namespace", DropNamespaceRequest(id=namespace))


async def _resolve_listed_tables(ns: LanceNamespace, database: Database, tables: list[GovernedObject]) -> list[tuple[GovernedObject, ResolvedTable]]:
    """Resolve the listed tables again, and leave out those that are gone from their names.

    Raises:
        ConcurrentModificationError: Another table has one of the names now.
    """
    resolved_all = await asyncio.gather(*(run_in_threadpool(table_claims.resolve, ns, database, item.segments) for item in tables))
    return [(item, resolved) for item, resolved in zip(tables, resolved_all, strict=True) if table_claims.still_listed(resolved, listed_uuid=item.uuid)]


def _revision(resolved: ResolvedTable) -> int | None:
    return resolved.claim.revision if resolved.claim is not None else None


async def _mark_the_subtree(session: AsyncSession, objects: list[trashing.Dropped], cascade: Cascade) -> None:
    """Mark every object as dropped. When this raises, the transaction must not commit, or only some would be marked.

    Raises:
        ProtectedTableError: A table is protected, and the cascade does not force the drop.
        ProtectedContainerError: The same for a namespace.
        ConcurrentModificationError: An object changed, is in the trash already, or is held by another request.
    """
    marked = await trashing.mark_dropped(session, objects, drop=cascade.drop, grace_days=cascade.grace_days, force=cascade.force, fence=cascade.fence)
    left = [each for each in objects if each.uuid not in marked]
    if not left:
        return
    protected, _ = await trashing.refused_as(session, [each.uuid for each in left])
    for each in left:
        protections.require_not_protected(protected=each.uuid in protected, kind=each.kind, obj_id=each.dropped_as, force=False)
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
    """Destroy a namespace and everything beneath it: the tables, then the namespaces from the deepest up.

    The walk is here because the `dir` backend refuses to drop a namespace that is not empty, whatever `behavior` says.

    This is not atomic. When it fails half-way, what is destroyed stays destroyed, and the same call can finish the rest.
    It answers each table as soon as that one is gone: announce it before asking for the next, because a second call no
    longer lists it.

    A table's files are deleted later, by the purge. Until then its row and base record stay, since the purge reads them and
    the row keeps anybody from registering the files as a new table. A table that held no data is ended at once.

    Args:
        ns: The backend.
        settings: The catalog's store settings.
        database: The catalog's database.
        cascade: The request.
        descendants: Everything beneath the namespace that has a uuid.
        unidentified: The tables beneath it that have no uuid. They are only detached: no row leads the purge to their
            files, which stay.

    Yields:
        The name of each table this call removed. One that had left the namespace since it was listed is not included.

    Raises:
        InvalidTableStateError: Another table is at the location of one of these, or a registered clone outside the
            namespace reads one. Nothing was destroyed.
        ConcurrentModificationError: A table or the namespace itself changed.
        ProtectedTableError: A table is protected, and the cascade does not force the drop.
    """
    segments, root_uuid = cascade.segments, cascade.root_uuid
    storage_options = settings.storage_options()
    uuid_at = {tuple(item.segments): item.uuid for item in descendants} | {tuple(segments): root_uuid}
    tables = [item for item in descendants if item.kind == "table"]
    child_namespaces = sorted((item.segments for item in descendants if item.kind == "namespace"), key=len, reverse=True)
    # Every table is checked before the first one is destroyed: no other table may be at its location, and no registered
    # clone outside the subtree may read it (ADR 0198). Clones inside the subtree are destroyed before their sources.
    located: dict[tuple[str, ...], str] = {}
    for item in tables:
        with suppress(TableNotFoundError):
            doomed = DescribeTableResponse.model_validate(await run_in_threadpool(native.call, ns, "describe_table", DescribeTableRequest(id=item.segments)))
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
    # The walk takes long enough for the namespace to be dropped and another created under its name, which must stay.
    standing = await run_in_threadpool(object_uuids.resolve_namespace_uuid, ns, segments)
    if standing is not None:
        object_uuids.require_standing_as_identified(segments, identified=root_uuid, standing=standing)
    with suppress(NamespaceNotFoundError):
        await run_in_threadpool(native.call, ns, "drop_namespace", DropNamespaceRequest(id=segments))


async def _destroy_listed_table(
    ns: LanceNamespace, settings: CatalogStore, database: Database, *, item: GovernedObject, cascade: Cascade, namespace_uuid: str | None
) -> bool:
    """Destroy one listed table, and answer whether this call removed it.

    `False` means that the table had left the namespace. It may live on under another name, so end none of its grants.

    Raises:
        ConcurrentModificationError: The table changed, or another request holds it. Nothing of it changed.
        ProtectedTableError: The table is protected, and the cascade does not force the drop.
        TableBytesLeftError: The table is gone, but its location, which held no data, could not be emptied.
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
            above=[],
            force=cascade.force,
            door="namespace_cascade",
        ),
    )
    try:
        await retirement.destroy_held(held, so=settings.storage_options(), owe=_owe_nothing)
    except TableNotFoundError:
        # Another request removed the table after this one marked it.
        return False
    return True


async def _owe_nothing(session: AsyncSession) -> None:
    del session


async def detach_unidentified_table(
    ns: LanceNamespace, settings: CatalogStore, database: Database, *, table: UnidentifiedTable, forget_base_record: bool
) -> bool:
    """Take a table without a uuid out of the backend's index, and answer whether this call did it.

    Its files stay, and can be registered again as a table.

    Args:
        ns: The backend.
        settings: The catalog's store settings.
        database: The catalog's database.
        table: The table as it was listed.
        forget_base_record: Whether to delete the record of the table's bases as well. Only right when its files are going
            to be deleted too.

    Raises:
        ConcurrentModificationError: Another table has the name, or the table has got a row since it was listed.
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
        # Another request removed the table since it was resolved.
        return False
    if forget_base_record:
        await run_in_threadpool(partial(base_registry.forget_base_record, database, table.location, uuid=None, storage_options=settings.storage_options()))
    log.warning("cascade_detached_unidentified_table", extra={"table": canonical, "location": table.location})
    return True
