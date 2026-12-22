"""What a warehouse's delete does to the store and the catalog's records.

Nothing here checks a permission or ends a grant: the door that calls it does.
"""

import logging
from contextlib import suppress
from functools import partial
from typing import cast
from uuid import uuid4

from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    DeregisterTableRequest,
    DescribeTableRequest,
    DescribeTableResponse,
    InvalidInputError,
    InvalidTableStateError,
    LanceNamespace,
    LanceNamespaceError,
    NamespaceNotFoundError,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict

from catalog.core import native
from catalog.core.config import CatalogStore, Settings
from catalog.services import clone_endings, namespace_subtrees, object_endings, protections, request_lease, table_claims, table_rows
from catalog.services.clone_ending_records import FiledEnding
from catalog.services.governed_object import GovernedObject, UnidentifiedTable
from catalog.services.tables import destroy
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.lancekit.base_refs import key_uri
from lakehouse.records import base_registry, clone_sources, data_directories
from lakehouse.records.table_rows import TableRow
from lakehouse.records.trash import TrashRecord
from lakehouse.records.warehouse_records import WarehouseRecord


log = logging.getLogger(__name__)


async def namespaces_in(ns: LanceNamespace, warehouse_id: str) -> list[str]:
    """The ids of the namespaces directly in the warehouse, sorted.

    There are none when the warehouse's own namespace is gone, which an earlier unfinished delete dropped last.
    """
    try:
        _response, names = await namespace_subtrees.drain_namespaces(ns, [warehouse_id])
    except NamespaceNotFoundError:
        return []
    return [fga_ids.canonical_object_id([warehouse_id, name]) for name in sorted(names)]


class NamespaceSubtree(BaseModel):
    """A namespace directly in the warehouse and everything beneath it, listed before the delete changes anything."""

    model_config = ConfigDict(frozen=True)

    segments: list[str]
    #: `None` when the backend no longer has the namespace.
    uuid: str | None
    descendants: list[GovernedObject]
    #: The tables beneath it that have no uuid.
    unidentified: list[UnidentifiedTable]

    @property
    def tables(self) -> list[list[str]]:
        """Every table beneath it, with or without a uuid."""
        return [*(item.segments for item in self.descendants if item.kind == "table"), *(item.segments for item in self.unidentified)]

    @property
    def namespaces(self) -> list[list[str]]:
        """Every namespace in the subtree, deepest first, so each is empty when it is dropped."""
        nested = sorted((item.segments for item in self.descendants if item.kind == "namespace"), key=len, reverse=True)
        return [*nested, self.segments]

    @property
    def guarded(self) -> list[GovernedObject]:
        """Every object whose deletion protection can stop the delete: the descendants and the namespace itself."""
        own = [GovernedObject(kind="namespace", segments=self.segments, uuid=self.uuid)] if self.uuid is not None else []
        return [*self.descendants, *own]


async def detach_table(
    ns: LanceNamespace, settings: CatalogStore, database: Database, *, segments: list[str], purge: bool, force: bool, table_uuid: str
) -> bool:
    """Take one table out of the catalog and leave its bytes, so that it can be registered again.

    `purge` is for a delete that also empties the bucket. It deletes the table's data directories, which may be outside the
    bucket, and its base record, which would otherwise allow those bases to the next table registered at the location. The
    directories go before the deregister, because a repeated delete no longer sees a deregistered table.

    A detach that fails while the table is still registered can be repeated.

    Args:
        ns: The warehouse's namespace.
        settings: The catalog's store settings.
        database: The catalog's database.
        segments: The table's name.
        purge: Whether the bucket is emptied too.
        force: Whether the caller overrides the table's protection.
        table_uuid: The uuid the table was listed under.

    Returns:
        `False` when the table had left the name, or left it during the call.

    Raises:
        ProtectedTableError: The table is protected and `force` is not set. Nothing was changed.
        ConcurrentModificationError: Another table took the name, the table changed, or another request is acting on it.
            Nothing was changed.
        LeftToTheCatalogError: The table is detached, but a later write that ends it was refused. The catalog ends it.
    """
    canonical = fga_ids.canonical_object_id(segments)
    resolved = await run_in_threadpool(table_claims.resolve, ns, database, segments)
    if not table_claims.still_listed(resolved, listed_uuid=table_uuid):
        return False
    location = str(resolved.location)
    # A clone's ending is filed in the mark's transaction, so the catalog can finish a tag release that fails below. A
    # repeated delete would no longer list the clone.
    intent = await run_in_threadpool(partial(clone_endings.intent_for, database, location, table=canonical, forget_record=purge, door="warehouse_cascade"))
    marked = await run_in_threadpool(
        partial(
            table_claims.mark,
            database,
            resolved,
            step="deregister",
            verb="deregister",
            force=force,
            then=None if intent is None else clone_endings.files(intent),
        )
    )
    ending = None if intent is None else FiledEnding(**intent.model_dump(), filing=marked.by)
    try:
        if purge:
            await _delete_table_directories(database, location, table_uuid=table_uuid, ending=ending, settings=settings)
        await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=segments))
    except TableNotFoundError:
        # Another request removed the name. The catalog settles the step this one owes, and finishing the clone's ending
        # releases the clone's tags.
        await run_in_threadpool(table_claims.leave_to_the_catalog, database, marked)
        return False
    except Exception:
        # The mark is undone so that the delete can be repeated. The clone's ending stays: the call may have landed, and
        # the catalog judges that once the request's lease has passed.
        await run_in_threadpool(table_claims.put_back, ns, database, marked)
        raise
    # The clone's tags go before its row. If one cannot be deleted, the row keeps the location taken, and no later clone
    # there can end up owning that tag.
    so = settings.storage_options()
    release = base_registry.forget_base_record if purge else base_registry.release_clone_sources
    try:
        await run_in_threadpool(partial(release, database, location, uuid=table_uuid, storage_options=so))
        await run_in_threadpool(table_claims.end, database, marked)
    except LanceNamespaceError as exc:
        await run_in_threadpool(table_claims.leave_to_the_catalog, database, marked)
        request_lease.raise_as_landed(f"the deregister of {canonical}", exc)
        raise
    if ending is not None:
        await run_in_threadpool(clone_endings.clear_ending, database, ending)
    return True


async def _delete_table_directories(
    database: Database,
    location: str,
    *,
    table_uuid: str,
    ending: FiledEnding | None,
    settings: CatalogStore,
) -> None:
    """Delete the data directories of the table at `location`."""
    try:
        await run_in_threadpool(
            partial(data_directories.delete_table_directories, database, location, uuid=table_uuid, storage_options=settings.storage_options())
        )
    except Exception:
        # The table is still registered, so a clone keeps its tags and its ending is withdrawn.
        if ending is not None:
            await run_in_threadpool(clone_endings.clear_ending, database, ending)
        raise


async def require_no_outside_clones(
    ns: LanceNamespace | None, settings: CatalogStore, *, subtrees: list[NamespaceSubtree], lost: list[TableRow], trashed: list[TrashRecord]
) -> None:
    """Refuse a purge that would destroy a table read by a registered clone outside the warehouse.

    The purge empties the bucket, and a clone's tag on its source does not stop that. A lost table counts while its tags
    are in the bucket, since its files may be there too.

    Raises:
        InvalidTableStateError: A table in the warehouse, live, lost or trashed, is read by a clone outside it.
        ServiceUnavailableError: A table's tags could not be listed.
    """
    so = settings.storage_options()
    # A lost or trashed table goes under its uuid too, since a table made after it can have its name.
    located = await _live_table_locations(ns, subtrees) | {f"{table.name}@{table.uuid}": location_of(table) for table in lost}
    for entry in trashed:
        if location := entry.location:
            located[f"{entry.id}@{entry.uuid}"] = location
    carried = {name: await run_in_threadpool(partial(destroy.clone_readers, location, so, table=name)) for name, location in located.items()}
    try:
        clone_sources.destroy_order({name: clone_sources.tag_of(location) for name, location in located.items()}, carried)
    except clone_sources.ReadFromOutsideError as exc:
        log.warning("warehouse_purge_refused_clone_sources", extra={"read": {name: sorted(tags) for name, tags in exc.read.items()}})
        raise InvalidTableStateError(
            f"the purge would destroy {len(exc.read)} table(s) read by registered clones outside this warehouse; drop or deregister those "
            "clones first, or delete the warehouse without ?purge_bucket=true"
        ) from exc


async def _live_table_locations(ns: LanceNamespace | None, subtrees: list[NamespaceSubtree]) -> dict[str, str]:
    """The location of each table in `subtrees`, by its canonical id. A table gone since it was listed is left out."""
    located: dict[str, str] = {}
    if ns is None:  # the warehouse's store was not opened
        return located
    for table in [table for subtree in subtrees for table in subtree.tables]:
        with suppress(TableNotFoundError):
            answered = await run_in_threadpool(native.call, ns, "describe_table", DescribeTableRequest(id=table))
            described = cast("DescribeTableResponse", answered)  # typed by the method's name
            if described.location:
                located[fga_ids.canonical_object_id(table)] = described.location
    return located


def location_of(table: TableRow) -> str:
    """Where the table of a warehouse lies, from its row alone."""
    return key_uri("s3", table.path)


async def lost_tables(ns: LanceNamespace | None, database: Database, warehouse_id: str, *, subtrees: list[NamespaceSubtree]) -> list[TableRow]:
    """The tables of the warehouse that the catalog has a row for and the warehouse's index no longer names, by name.

    `ns` is `None` for a bucket that does not exist, whose index names nothing. A table that owes a step is left out: its
    name may be missing only for the moment, and the catalog's timer ends it once its warehouse is deleted.
    """
    # Read after the subtrees were listed, so a table that left in between is not taken for a lost one.
    async with database.reading() as session:
        standing = await table_rows.standing_beneath(session, warehouse_id)
    if ns is None:
        return standing
    listed = {item.uuid for subtree in subtrees for item in subtree.descendants}
    lost: list[TableRow] = []
    for table in standing:
        if table.uuid in listed:
            continue
        # A table created since, or one whose namespace is gone, is in no subtree and still has its name.
        named = await run_in_threadpool(table_claims.resolve, ns, database, table.segments)
        if named.uuid != table.uuid:
            lost.append(table)
    return lost


async def end_lost_table(settings: CatalogStore, database: Database, table: TableRow, *, purge: bool, forget: bool, force: bool) -> None:
    """End the row of a table that its warehouse's index no longer names, without asking the bucket for the table.

    A delete that fails here clears its mark, so the same delete sent again finds the table lost as before.

    Args:
        settings: The catalog's store settings.
        database: The catalog's database.
        table: The table's row, as the delete was planned on it.
        purge: Whether to delete the table's data directories, which may be in another bucket.
        forget: Whether the table's bytes are gone, or go with this delete, so that its base record goes too.
        force: Whether the caller overrides the table's protection.

    Raises:
        ProtectedTableError: The table is protected and `force` is not set.
        ConcurrentModificationError: The table changed, or another request is acting on it.
        OSError: The store refused, or did not answer, a delete in another bucket.
    """
    by = uuid4().hex
    async with database.writing() as session:
        if await table_rows.mark(session, table, step="deregister", by=by, force=force) is None:
            protections.require_not_protected(protected=await table_rows.only_protected(session, table), kind="table", obj_id=table.name, force=force)
            raise ConcurrentModificationError(f"cannot deregister {table.name}: another request is changing it; retry")
    location, so = location_of(table), settings.storage_options()
    release = base_registry.forget_base_record if forget else base_registry.release_clone_sources
    try:
        if purge:
            await run_in_threadpool(partial(data_directories.delete_table_directories, database, location, uuid=table.uuid, storage_options=so))
        # The tags a clone holds on its sources go before its row, as in `detach_table`.
        await run_in_threadpool(partial(release, database, location, uuid=table.uuid, storage_options=so))
        async with database.writing() as session:
            await table_rows.end(session, table_uuid=table.uuid, step="deregister", by=by)
    except Exception:
        with suppress(LanceNamespaceError):
            async with database.writing() as session:
                await table_rows.settle(session, table_uuid=table.uuid, step="deregister", by=by)
        raise


async def forget_trashed(settings: CatalogStore, database: Database, entry: TrashRecord, *, purge: bool, bucket_missing: bool = False) -> None:
    """End what a trashed object kept for an undrop, except its grants.

    With `purge` a table's data directories are deleted first. They may be outside the bucket, and nothing names them once
    the records are gone. Without it the bytes stay, and the table can be registered again. With `bucket_missing` the
    directories of a table whose drop was final go too, since no purge of it follows.
    """
    uuid = entry.uuid
    if (location := entry.location) and (purge or (bucket_missing and entry.is_residue)):
        delete = partial(data_directories.delete_table_directories, database, location, uuid=uuid, storage_options=settings.storage_options())
        await run_in_threadpool(delete)
    await object_endings.end_trashed(settings, database, entry, kind=entry.kind, uuid=uuid)


def require_bucket_purgeable(settings: Settings, record: WarehouseRecord) -> None:
    """Refuse to purge a reserved platform bucket.

    A warehouse's create refuses these buckets too. The purge checks again because emptying one would destroy the catalog's
    own data.

    Raises:
        InvalidInputError: The bucket is reserved.
    """
    bucket = record.bucket
    if bucket in settings.reserved_bucket_set:
        raise InvalidInputError(
            f"bucket {bucket!r} is reserved platform storage (the catalog root or registry, or a platform bucket) "
            f"and must not be purged — delete the warehouse without ?purge_bucket=true"
        )
