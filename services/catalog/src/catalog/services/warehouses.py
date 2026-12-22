"""The warehouse registry, as rows of `rask.warehouses`, and the warehouses' buckets.

A warehouse is one bucket owned by one project, and its id is the first segment of every name beneath it (ADR 0206). A
delete that keeps the bytes keeps the row, marked `deleted_at`, so that no other project can register a bucket that still
holds this project's data. Only a create of the same id, project and bucket, or a delete with purge, may act on such a row.

A create first holds a row with `file_claim`, and only the create that holds it touches the store. Making a bucket and
marking it are two calls, and another create reading the bucket between them would take it for a stranger's. While a create
holds the row, other creates of the warehouse and its delete must retry, until it finishes or its lease ends.
"""

import logging
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from datetime import datetime
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from lance_namespace import (
    ConcurrentModificationError,
    CreateNamespaceRequest,
    DescribeNamespaceRequest,
    InternalError,
    LanceNamespace,
    LanceNamespaceError,
    NamespaceAlreadyExistsError,
    NamespaceNotFoundError,
)
from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, and_, or_
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, delete, func, select, tuple_, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import native
from catalog.core.identifiers import with_minted_uuid
from catalog.services import delete_runs, request_lease
from catalog.services.registries import GIT, Claim, ListingKey, ProtectionChange, judge_claim, protection_values
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.problems.outage import store_refusal
from lakehouse.records import trash
from lakehouse.records.trash import TrashRecord
from lakehouse.records.warehouse_records import DeleteMode, WarehouseRecord, WarehouseRow, WarehouseStatus, get_warehouse, warehouse_record
from lakehouse.storage import stored_objects
from lakehouse.storage.client import DEFAULT_REGION, S3Client
from lakehouse.storage.errors import BucketExistsError, BucketNotFoundError, ObjectNotFoundError, StorageError, store_call
from lakehouse.storage.options import StorageOptions, object_client, on_s3
from lakehouse.storage.uri import split_s3_uri


log = logging.getLogger(__name__)

_COLUMNS: Final = (
    col(WarehouseRow.id),
    col(WarehouseRow.project),
    col(WarehouseRow.bucket),
    col(WarehouseRow.endpoint),
    col(WarehouseRow.delete_mode),
    col(WarehouseRow.trash_grace_days),
    col(WarehouseRow.status),
    col(WarehouseRow.protected),
    col(WarehouseRow.protected_by),
    col(WarehouseRow.managed_by),
    col(WarehouseRow.created_at),
    col(WarehouseRow.deleted_at),
    col(WarehouseRow.deleting_by),
    col(WarehouseRow.claim_attempt),
    col(WarehouseRow.held_by),
)


def _written(row: Mapping[str, Any] | None) -> WarehouseRecord | None:
    return None if row is None else warehouse_record(WarehouseRow.model_validate(dict(row)))


class WantedWarehouse(BaseModel):
    """What a create asks of a warehouse. A field left `None` keeps what the warehouse has.

    Attributes:
        id: The warehouse's id.
        project: The project that owns it.
        bucket: Its bucket.
        endpoint: The store the bucket is in. The empty string means the estate's own store.
        delete_mode: How drops beneath it behave. `DeleteMode.ESTATE` returns it to the estate's grace period.
        trash_grace_days: The days a drop stays recoverable, read only with `DeleteMode.SOFT`.
        protection: Sets or clears its deletion protection.
        claim: Given when git declares the warehouse.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    project: str
    bucket: str
    endpoint: str | None = None
    delete_mode: DeleteMode | None = None
    trash_grace_days: float | None = None
    protection: ProtectionChange | None = None
    claim: Claim | None = None


def grace_days(record: WarehouseRecord | None, *, estate: float) -> float:
    """The days a drop in the warehouse stays recoverable, 0 when a drop destroys.

    `estate` is the answer for a warehouse that sets nothing itself, and for the estate's own, which has no record.
    """
    return estate if record is None else record.grace_days(estate=estate)


async def grace_days_under(session: AsyncSession, segments: list[str], *, estate: float) -> float:
    """`grace_days` of the warehouse the name `segments` begins with, read now."""
    if not segments:
        return estate
    return grace_days(await get_warehouse(session, segments[0]), estate=estate)


async def warehouse_row(session: AsyncSession, warehouse_id: str) -> WarehouseRecord | None:
    """The row with this id, or `None`. It may be a deleted warehouse whose bytes were kept, or a create's claim."""
    row = (await session.exec(select(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id))).first()
    return None if row is None else warehouse_record(row)


async def bucket_holder(session: AsyncSession, bucket: str) -> WarehouseRecord | None:
    """The row with this bucket, or `None`. It may be a deleted warehouse whose bytes were kept, or a create's claim."""
    row = (await session.exec(select(WarehouseRow).where(col(WarehouseRow.bucket) == bucket))).first()
    return None if row is None else warehouse_record(row)


async def project_of(session: AsyncSession, warehouse_id: str) -> str | None:
    """The project that owns the warehouse, or `None` for the estate's own warehouse and for an unknown id."""
    record = await get_warehouse(session, warehouse_id)
    return record.project if record is not None else None


async def served_ids_after(session: AsyncSession, *, estate: str, after: str | None, limit: int, among: Collection[str] | None = None) -> list[str]:
    """Up to `limit` ids after `after`, sorted, of the warehouses not deleted and `estate`, the estate's own.

    Only those in `among` where it is given.
    """
    statement = select(WarehouseRow.id).where(col(WarehouseRow.deleted_at).is_(None))
    if after is not None:
        statement = statement.where(col(WarehouseRow.id) > after)
    if among is not None:
        statement = statement.where(col(WarehouseRow.id).in_(list(among)))
    ids = list(await session.exec(statement.order_by(col(WarehouseRow.id)).limit(limit)))
    if (after is None or estate > after) and (among is None or estate in among):
        ids.append(estate)
    return sorted(set(ids))[:limit]


async def warehouse_page(session: AsyncSession, *, after: ListingKey | None, limit: int, among: Collection[str] | None = None) -> list[WarehouseRecord]:
    """Up to `limit` warehouses after `after`, by creation time and then id, only those in `among` where it is given.

    Deleted ones are left out.
    """
    statement = select(WarehouseRow).where(col(WarehouseRow.deleted_at).is_(None))
    if among is not None:
        statement = statement.where(col(WarehouseRow.id).in_(list(among)))
    if after is not None:
        statement = statement.where(tuple_(col(WarehouseRow.created_at), col(WarehouseRow.id)) > tuple_(after.created_at, after.id))
    rows = await session.exec(statement.order_by(col(WarehouseRow.created_at), col(WarehouseRow.id)).limit(limit))
    return [warehouse_record(row) for row in rows]


async def warehouses_of(session: AsyncSession, projects: list[str]) -> dict[str, list[WarehouseRecord]]:
    """The warehouses of each of `projects`, by id, without deleted ones. A project that has none is left out."""
    rows = await session.exec(
        select(WarehouseRow).where(col(WarehouseRow.project).in_(projects), col(WarehouseRow.deleted_at).is_(None)).order_by(col(WarehouseRow.id))
    )
    held: dict[str, list[WarehouseRecord]] = {}
    for row in rows:
        held.setdefault(row.project, []).append(warehouse_record(row))
    return held


async def named_by(session: AsyncSession, project: str) -> list[WarehouseRecord]:
    """Every row of `project`, by id, with deleted warehouses whose bytes were kept and the claims of creates."""
    rows = await session.exec(select(WarehouseRow).where(col(WarehouseRow.project) == project).order_by(col(WarehouseRow.id)))
    return [warehouse_record(row) for row in rows]


def _profile_values(wanted: WantedWarehouse) -> dict[str, Any]:
    """The columns `wanted` writes for how drops behave, none where it names no mode."""
    if wanted.delete_mode is None:
        return {}
    if wanted.delete_mode is DeleteMode.ESTATE:
        return {"delete_mode": None, "trash_grace_days": None}
    return {"delete_mode": wanted.delete_mode.value, "trash_grace_days": wanted.trash_grace_days if wanted.delete_mode is DeleteMode.SOFT else None}


async def add(session: AsyncSession, wanted: WantedWarehouse) -> WarehouseRecord | None:
    """Insert the warehouse. `None` when another row has its id or its bucket.

    The caller must hold the project's row (`projects.hold_project`).
    """
    values: dict[str, Any] = {
        "id": wanted.id,
        "project": wanted.project,
        "bucket": wanted.bucket,
        "endpoint": wanted.endpoint or None,
        "managed_by": GIT if wanted.claim is not None else None,
        **_profile_values(wanted),
    }
    if wanted.protection is not None and wanted.protection.protected:
        values |= {"protected": True, "protected_by": wanted.protection.by}
    inserted = await session.exec(insert(WarehouseRow).values(**values).on_conflict_do_nothing().returning(*_COLUMNS))
    return _written(inserted.mappings().first())


async def converge(session: AsyncSession, wanted: WantedWarehouse, *, judged: WarehouseRecord) -> tuple[WarehouseRecord, WarehouseRecord] | None:
    """Write what `wanted` names onto the warehouse that exists, and end the hold of the create that `judged` names.

    Fields `wanted` leaves out are not written, so a change another request makes beside the create is kept.

    Returns:
        The warehouse before and after, or `None` when the create no longer holds it because its lease ended.

    Raises:
        NotDeclaredByGitError: `wanted` claims the warehouse without adopting it, and git does not declare it.
        PermissionDeniedError: `wanted` has no claim, and git declares the warehouse.
    """
    statement = select(WarehouseRow).where(
        col(WarehouseRow.id) == wanted.id,
        col(WarehouseRow.project) == wanted.project,
        col(WarehouseRow.bucket) == wanted.bucket,
        col(WarehouseRow.deleted_at).is_(None),
        col(WarehouseRow.held_by).is_not_distinct_from(judged.held_by),
    )
    standing = (await session.exec(statement.with_for_update())).first()
    if standing is None:
        return None
    replaced = warehouse_record(standing)
    judge_claim(replaced.managed_by, wanted.claim, obj=f"warehouse:{wanted.id}")
    values: dict[str, Any] = {"held_by": None, "held_since": None, **_profile_values(wanted)}
    if wanted.claim is Claim.ADOPT and replaced.managed_by != GIT:
        values["managed_by"] = GIT
    if wanted.endpoint is not None:
        values["endpoint"] = wanted.endpoint or None
    if wanted.protection is not None:
        values |= protection_values(wanted.protection, protected=col(WarehouseRow.protected), protected_by=col(WarehouseRow.protected_by))
    written = await _updated(session, wanted.id, values)
    if written is None:
        raise InternalError(f"warehouse {wanted.id!r} was locked for its write and then not found")
    return replaced, written


async def _updated(
    session: AsyncSession, warehouse_id: str, values: dict[str, Any], *, project: str | None = None, judged: WarehouseRecord | None = None
) -> WarehouseRecord | None:
    """Write `values` on the warehouse, of `project` where it is given. `None` when it does not exist.

    Raises:
        ConcurrentModificationError: The warehouse is being deleted, or passed between git and its doors since `judged`.
    """
    standing = [col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleted_at).is_(None)]
    if project is not None:
        standing.append(col(WarehouseRow.project) == project)
    changeable = [col(WarehouseRow.deleting_by).is_(None)]
    if judged is not None:
        changeable.append(col(WarehouseRow.managed_by).is_not_distinct_from(judged.managed_by))
    written = await session.exec(update(WarehouseRow).where(*standing, *changeable).values(**values).returning(*_COLUMNS))
    if (row := written.mappings().first()) is not None:
        return _written(row)
    stands = (await session.exec(select(col(WarehouseRow.id), col(WarehouseRow.deleting_by)).where(*standing))).first()
    if stands is None:
        return None
    _id, deleting_by = stands
    if deleting_by is not None:
        raise ConcurrentModificationError(f"warehouse {warehouse_id!r} is being deleted; nothing changes it until its delete has ended it")
    raise ConcurrentModificationError(f"warehouse {warehouse_id!r} changed hands between git and its doors while it was changed; retry")


async def _hold(session: AsyncSession, warehouse_id: str) -> WarehouseRecord | None:
    """The warehouse as it stands, held until the transaction ends. `None` when it does not exist."""
    statement = select(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleted_at).is_(None))
    row = (await session.exec(statement.with_for_update(key_share=True).execution_options(populate_existing=True))).first()
    return None if row is None else warehouse_record(row)


async def set_status(
    session: AsyncSession, warehouse_id: str, *, status: WarehouseStatus, judged: WarehouseRecord | None = None
) -> tuple[WarehouseRecord, WarehouseRecord] | None:
    """Activate or deactivate the warehouse. Answers it before and after, or `None` when it does not exist.

    `judged` is the record the caller was admitted on.

    Raises:
        ConcurrentModificationError: The warehouse is being deleted, or passed between git and its doors since `judged`.
    """
    before = await _hold(session, warehouse_id)
    after = await _updated(session, warehouse_id, {"status": status.value}, judged=judged)
    return None if before is None or after is None else (before, after)


async def set_protection(
    session: AsyncSession, warehouse_id: str, *, project: str, change: ProtectionChange, judged: WarehouseRecord | None = None
) -> tuple[WarehouseRecord, WarehouseRecord] | None:
    """Apply `change` to the warehouse's deletion protection.

    Answers the warehouse before and after, or `None` when `project` has no such warehouse. `judged` is the record the
    caller was admitted on.

    Raises:
        ConcurrentModificationError: The warehouse is being deleted, or passed between git and its doors since `judged`.
    """
    before = await _hold(session, warehouse_id)
    values = protection_values(change, protected=col(WarehouseRow.protected), protected_by=col(WarehouseRow.protected_by))
    after = await _updated(session, warehouse_id, values, project=project, judged=judged)
    return None if before is None or after is None else (before, after)


async def release(session: AsyncSession, warehouse_id: str) -> WarehouseRecord | None:
    """Hand the warehouse back from git to its own doors. `None` when it does not exist.

    A warehouse whose delete started and stopped is released too, so that its project can finish the delete.

    Raises:
        ConcurrentModificationError: The warehouse's delete is running.
    """
    standing = (col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleted_at).is_(None))
    idle = delete_runs.free_for_another(col(WarehouseRow.deleting_attempt), col(WarehouseRow.deleting_since))
    written = await session.exec(update(WarehouseRow).where(*standing, idle).values(managed_by=None).returning(*_COLUMNS))
    if (row := written.mappings().first()) is not None:
        return _written(row)
    if (await session.exec(select(col(WarehouseRow.id)).where(*standing))).first() is None:
        return None
    raise ConcurrentModificationError(f"a delete of warehouse {warehouse_id!r} is running; retry once it has ended")


async def mark_deleting(session: AsyncSession, read: WarehouseRecord, *, by: str, purging: bool, attempt: str) -> WarehouseRecord | None:
    """Record that `attempt` runs the warehouse's delete. A delete already started keeps its first starter.

    It waits for a transaction that holds the row. A row held by a create is refused, because the create may be marking the
    bucket for this warehouse, and that is safe only while the row keeps the bucket.

    Returns:
        The warehouse, or `None` when it changed since `read` (it is gone, was made again, its protection or manager
        changed, or a delete of it was started or taken back), when a create holds it, when another attempt runs its delete
        and its lease has not ended, or, unless `purging`, when it is already deleted.
    """
    statement = update(WarehouseRow).where(
        col(WarehouseRow.id) == read.id,
        col(WarehouseRow.claim_attempt).is_(None),
        col(WarehouseRow.held_by).is_(None),
        col(WarehouseRow.created_at) == read.created_at,
        col(WarehouseRow.protected) == read.protected,
        col(WarehouseRow.managed_by).is_not_distinct_from(read.managed_by),
        # The caller tells from `read` whether this attempt sets the mark or an earlier one did.
        col(WarehouseRow.deleting_by).is_not_distinct_from(read.deleting_by),
        delete_runs.free_for_another(col(WarehouseRow.deleting_attempt), col(WarehouseRow.deleting_since)),
    )
    if not purging:
        statement = statement.where(col(WarehouseRow.deleted_at).is_(None))
    values = {"deleting_by": func.coalesce(col(WarehouseRow.deleting_by), by), "deleting_attempt": attempt, "deleting_since": func.clock_timestamp()}
    written = await session.exec(statement.values(**values).returning(*_COLUMNS))
    return _written(written.mappings().first())


async def changed_under_its_delete(session: AsyncSession, read: WarehouseRecord) -> bool:
    """Whether the warehouse is gone or was made again since `read`, or an attempt runs its delete within its lease."""
    same = select(col(WarehouseRow.id)).where(
        col(WarehouseRow.id) == read.id,
        col(WarehouseRow.created_at) == read.created_at,
        delete_runs.free_for_another(col(WarehouseRow.deleting_attempt), col(WarehouseRow.deleting_since)),
    )
    return (await session.exec(same)).first() is None


async def renew_its_delete(session: AsyncSession, warehouse_id: str, attempt: str) -> bool:
    """Renew the lease of `attempt` on the warehouse's delete. `False` when it no longer runs the delete.

    The row stays locked until the transaction ends.
    """
    renewed = await session.exec(
        update(WarehouseRow)
        .where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleting_attempt) == attempt)
        .values(deleting_since=func.clock_timestamp())
        .returning(col(WarehouseRow.id))
    )
    return renewed.first() is not None


async def stop_running_its_delete(session: AsyncSession, warehouse_id: str, attempt: str) -> None:
    """End the lease of `attempt`, so that a repeated delete can take over at once. The delete stays started."""
    await session.exec(
        update(WarehouseRow)
        .where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleting_attempt) == attempt)
        .values(deleting_attempt=None, deleting_since=None)
    )


async def take_back_its_delete(session: AsyncSession, warehouse_id: str, attempt: str) -> None:
    """Remove the mark that `attempt` set, and its lease. The warehouse is then as it was before the delete."""
    await session.exec(
        update(WarehouseRow)
        .where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleting_attempt) == attempt)
        .values(deleting_by=None, deleting_attempt=None, deleting_since=None)
    )


async def hold_for_ending(session: AsyncSession, warehouse_id: str, attempt: str) -> bool:
    """Lock the row until the transaction ends. `False` when `attempt` no longer runs the warehouse's delete."""
    held = await session.exec(
        select(WarehouseRow.id).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleting_attempt) == attempt).with_for_update()
    )
    return held.first() is not None


async def mark_deleted(session: AsyncSession, warehouse_id: str, attempt: str) -> bool:
    """Mark the warehouse deleted and keep its row, for a delete that keeps the bytes.

    git's declaration ends with it, so the project's admin can purge the bucket or bring the warehouse back. `False` when
    `attempt` no longer runs its delete.
    """
    ended = await session.exec(
        update(WarehouseRow)
        .where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleted_at).is_(None), col(WarehouseRow.deleting_attempt) == attempt)
        .values(deleted_at=func.now(), deleting_by=None, deleting_attempt=None, deleting_since=None, managed_by=None)
        .returning(col(WarehouseRow.id))
    )
    return ended.first() is not None


async def remove(session: AsyncSession, warehouse_id: str, attempt: str) -> bool:
    """Delete the warehouse's row, which frees its bucket for any project. Call it once the bucket's bytes are gone.

    `False` when `attempt` no longer runs its delete.
    """
    removed = await session.exec(
        delete(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleting_attempt) == attempt).returning(col(WarehouseRow.id))
    )
    return removed.first() is not None


def _standing(warehouse_id: str) -> tuple[ColumnElement[bool], ...]:
    """The conditions for a warehouse that exists and has no delete started."""
    return (col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleted_at).is_(None), col(WarehouseRow.deleting_by).is_(None))


async def hold_while_granted(session: AsyncSession, warehouse_id: str) -> datetime | None:
    """`standing_since`, holding the row until the transaction ends so that no delete starts meanwhile."""
    held = await session.exec(select(WarehouseRow.created_at).where(*_standing(warehouse_id)).with_for_update(read=True))
    return held.first()


async def standing_since(session: AsyncSession, warehouse_id: str) -> datetime | None:
    """When the warehouse was made, or `None` when it does not exist or its delete has started."""
    return (await session.exec(select(WarehouseRow.created_at).where(*_standing(warehouse_id)))).first()


async def stands(session: AsyncSession, warehouse_id: str) -> bool:
    """Whether the warehouse exists, even while it is being deleted."""
    row = await warehouse_row(session, warehouse_id)
    return row is not None and row.deleted_at is None


async def remove_deleted(session: AsyncSession, wanted: WantedWarehouse, *, judged: WarehouseRecord) -> WarehouseRecord | None:
    """Delete the row `judged`, a deleted warehouse or a claim, for the create that holds it and is about to insert anew.

    Returns the row as it was, or `None` when that create no longer holds it because its lease ended.
    """
    removed = await session.exec(
        delete(WarehouseRow)
        .where(
            col(WarehouseRow.id) == wanted.id,
            col(WarehouseRow.project) == wanted.project,
            col(WarehouseRow.bucket) == wanted.bucket,
            col(WarehouseRow.created_at) == judged.created_at,
            col(WarehouseRow.claim_attempt).is_not_distinct_from(judged.claim_attempt),
            col(WarehouseRow.held_by).is_not_distinct_from(judged.held_by),
            col(WarehouseRow.deleted_at).is_not(None),
            col(WarehouseRow.deleting_by).is_(None),
        )
        .returning(*_COLUMNS)
    )
    return _written(removed.mappings().first())


def new_claim_attempt() -> str:
    """A new token that identifies one create."""
    return uuid4().hex


def _lapsed(since: datetime | None) -> ColumnElement[bool]:
    """Whether a request's lease that began at the column `since` has ended."""
    return col(since) <= func.clock_timestamp() - request_lease.LEASE


def _claim_lapsed() -> tuple[ColumnElement[bool], ...]:
    """The conditions for a claim whose lease has ended."""
    return (col(WarehouseRow.claim_attempt).is_not(None), _lapsed(WarehouseRow.claim_since))


def _hold_lapsed() -> tuple[ColumnElement[bool], ...]:
    """The conditions for a warehouse's own row held by a create whose lease has ended."""
    return (col(WarehouseRow.held_by).is_not(None), _lapsed(WarehouseRow.held_since))


async def file_claim(session: AsyncSession, wanted: WantedWarehouse, *, attempt: str) -> None:
    """Try to hold the warehouse's row for the create `attempt`, before it touches the store.

    Where no row has the id or the bucket, a claim on both is inserted. It carries `deleted_at`, so no door serves it as a
    warehouse. Where the warehouse has a row, that row is held unless its delete has started. A hold whose lease has ended
    is taken over.

    It does not say whether the hold was won: read the row afterwards. The caller must hold the project's row
    (`projects.hold_project`).
    """
    mine: dict[str, Any] = {"endpoint": wanted.endpoint or None, "managed_by": GIT if wanted.claim is not None else None}
    values: dict[str, Any] = {
        "id": wanted.id,
        "project": wanted.project,
        "bucket": wanted.bucket,
        **mine,
        "deleted_at": func.now(),
        "claim_attempt": attempt,
        "claim_since": func.clock_timestamp(),
    }
    await session.exec(insert(WarehouseRow).values(**values).on_conflict_do_nothing())
    this_warehouse = (col(WarehouseRow.id) == wanted.id, col(WarehouseRow.project) == wanted.project, col(WarehouseRow.bucket) == wanted.bucket)
    await session.exec(update(WarehouseRow).where(*this_warehouse, *_claim_lapsed()).values(claim_attempt=attempt, claim_since=func.clock_timestamp(), **mine))
    free = or_(col(WarehouseRow.held_by).is_(None), and_(*_hold_lapsed()))
    await session.exec(
        update(WarehouseRow)
        .where(*this_warehouse, col(WarehouseRow.claim_attempt).is_(None), col(WarehouseRow.deleting_by).is_(None), free)
        .values(held_by=attempt, held_since=func.clock_timestamp())
    )


async def withdraw_hold(session: AsyncSession, warehouse_id: str, attempt: str) -> bool:
    """End the hold of a create that failed. Its claim is deleted, and a warehouse's own row is left as it was.

    `False` when `attempt` held nothing.
    """
    filed = delete(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.claim_attempt) == attempt)
    withdrawn = list((await session.exec(filed.returning(col(WarehouseRow.id)))).scalars())
    held = update(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.held_by) == attempt)
    withdrawn += (await session.exec(held.values(held_by=None, held_since=None).returning(col(WarehouseRow.id)))).scalars()
    return bool(withdrawn)


async def withdraw_lapsed(session: AsyncSession, *, limit: int) -> list[str]:
    """`withdraw_hold` for up to `limit` holds whose lease has ended, left by creates that stopped. Returns their ids, sorted."""
    held_past = or_(and_(*_claim_lapsed()), and_(*_hold_lapsed()))
    lapsed = list(await session.exec(select(col(WarehouseRow.id)).where(held_past).limit(limit).with_for_update(skip_locked=True)))
    among = col(WarehouseRow.id).in_(lapsed)
    claims = await session.exec(delete(WarehouseRow).where(among, col(WarehouseRow.claim_attempt).is_not(None)).returning(col(WarehouseRow.id)))
    withdrawn = list(claims.scalars())
    released = update(WarehouseRow).where(among, col(WarehouseRow.held_by).is_not(None)).values(held_by=None, held_since=None)
    withdrawn += (await session.exec(released.returning(col(WarehouseRow.id)))).scalars()
    return sorted(withdrawn)


async def release_marked(session: AsyncSession) -> list[str]:
    """Hand every warehouse git manages back to its own doors, and return their ids, sorted. Claims are left as they are."""
    marked = (col(WarehouseRow.managed_by).is_not(None), col(WarehouseRow.claim_attempt).is_(None))
    statement = update(WarehouseRow).where(*marked).values(managed_by=None)
    released = await session.exec(statement.returning(col(WarehouseRow.id)))
    return sorted(released.scalars())


#: The bucket tag that holds the id of the warehouse a bucket belongs to. Writing it takes `s3:PutBucketTagging`, which no
#: credential the catalog hands out has.
BUCKET_MARK: Final = "rask.warehouse"


class BucketClaim(StrEnum):
    """What a warehouse's create may do with a bucket that already exists."""

    #: Take it only if it is marked for this warehouse.
    MARKED = "marked"
    #: Mark it whatever mark it has. For a warehouse whose row already has the bucket: the row decides, the mark follows.
    HELD = "held"
    #: Mark it if it has no mark. One marked for another warehouse is refused.
    ADOPT = "adopt"


class Provisioned(StrEnum):
    """What a create did to its bucket, and so what must be undone if the create is then refused."""

    #: It made the bucket.
    MADE = "made"
    #: It marked a bucket that existed without a mark.
    MARKED = "marked"
    #: The bucket was already the warehouse's, by its mark or by the warehouse's row. There is nothing to undo.
    FOUND = "found"


def provision_bucket(bucket: str, storage_options: StorageOptions, *, warehouse_id: str, claim: BucketClaim) -> Provisioned:
    """Create and mark the warehouse's bucket, or take one that exists where its mark and `claim` allow. Blocking.

    A bucket that exists may hold another tenant's data or be an operator's, so its existence is never enough to take it.
    Only the create that holds the warehouse's row (`file_claim`) may call this.

    Raises:
        NamespaceAlreadyExistsError: The bucket is marked for another warehouse, or has no mark and `claim` does not adopt.
        OSError: The store refused a call or did not answer. A bucket this call made and could not mark is removed, unless
            the store refuses that too.
    """
    client = object_client(storage_options)
    try:
        with store_call(f"reading bucket {bucket}"):
            client.head_bucket(Bucket=bucket)
        made = False
    except ObjectNotFoundError:
        made = _create(client, bucket, region=storage_options.region or DEFAULT_REGION)
    # Read even after a create: another create may have made and marked the bucket first, and RustFS 1.0.3, and S3 in
    # us-east-1 for the caller's own bucket, answer CreateBucket on an existing bucket with success.
    tags = _bucket_tags(client, bucket)
    marked = tags.get(BUCKET_MARK)
    if marked == warehouse_id:
        return Provisioned.FOUND
    if claim is BucketClaim.HELD or (marked is None and (made or claim is BucketClaim.ADOPT)):
        _mark_or_remove(client, bucket, {**tags, BUCKET_MARK: warehouse_id}, made=made)
        log.info("warehouse_bucket_marked", extra={"bucket": bucket, "warehouse": warehouse_id, "claim": claim.value, "made": made})
        if made and marked is None:
            return Provisioned.MADE
        return Provisioned.FOUND if claim is BucketClaim.HELD else Provisioned.MARKED
    if marked is None:
        raise NamespaceAlreadyExistsError(
            f"bucket {bucket!r} already exists and the catalog did not make it for warehouse {warehouse_id!r}; an estate "
            "admin takes it over with `adopt_bucket: true`, or choose another bucket"
        )
    raise NamespaceAlreadyExistsError(f"bucket {bucket!r} already exists and is marked as another warehouse's; choose another bucket")


def _mark_or_remove(client: S3Client, bucket: str, tags: Mapping[str, str], *, made: bool) -> None:
    """Write the bucket's `tags`, or remove a bucket this create `made`, since every later create would refuse it unmarked.

    Raises:
        OSError: The store refused the tags, or did not answer.
    """
    try:
        with store_call(f"marking bucket {bucket}"):
            _mark(client, bucket, tags)
    except OSError:
        if made:
            with suppress(OSError):
                _remove_unmarked(client, bucket)
        raise


def _remove_unmarked(client: S3Client, bucket: str) -> None:
    """Delete `bucket` if it still has no mark. S3 refuses to delete a bucket that holds an object.

    Raises:
        OSError: The store refused the read or the delete, or did not answer.
    """
    # A create that took over this one's hold after its lease may have marked the bucket, which is then that create's.
    if BUCKET_MARK in _bucket_tags(client, bucket):
        return
    with store_call(f"removing unmarked bucket {bucket}"):
        client.delete_bucket(Bucket=bucket)


def remove_made_bucket(bucket: str, storage_options: StorageOptions) -> None:
    """Delete the bucket a create made for a warehouse that was then refused.

    Its mark would otherwise keep the name for a warehouse nobody registered. S3 refuses to delete a bucket that holds an
    object, so no data is lost.

    Raises:
        OSError: The store refused the delete, or did not answer.
    """
    with store_call(f"removing bucket {bucket}, made for a warehouse that was refused"):
        object_client(storage_options).delete_bucket(Bucket=bucket)


def unmark_bucket(bucket: str, storage_options: StorageOptions, *, warehouse_id: str) -> None:
    """Take the mark of `warehouse_id` off a bucket that a create marked for a warehouse that was then refused.

    Every other warehouse would otherwise be refused the bucket. Its other tags are kept, and so is another warehouse's mark.

    Raises:
        OSError: The store refused a call, or did not answer.
    """
    client = object_client(storage_options)
    tags = _bucket_tags(client, bucket)
    if tags.pop(BUCKET_MARK, None) != warehouse_id:
        return
    with store_call(f"unmarking bucket {bucket}, adopted for a warehouse that was refused"):
        if tags:
            _mark(client, bucket, tags)
        else:
            # Writing an empty tag set would not bring back a bucket without one. S3 checks this call against
            # `s3:PutBucketTagging` too.
            client.delete_bucket_tagging(Bucket=bucket)


def _create(client: S3Client, bucket: str, *, region: str) -> bool:
    """Create `bucket`. `False` when the store says it exists, though a store may answer success for one that does."""
    # Outside us-east-1, AWS S3 refuses a create without a LocationConstraint.
    kwargs: dict[str, Any] = {"Bucket": bucket}
    if region != "us-east-1":
        kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
    try:
        with store_call(f"creating bucket {bucket}"):
            client.create_bucket(**kwargs)
    except BucketExistsError:
        log.info("warehouse_bucket_exists", extra={"bucket": bucket})
        return False
    return True


def _bucket_tags(client: S3Client, bucket: str) -> dict[str, str]:
    """The tags on `bucket`. S3 answers a bucket without tags with a 404."""
    try:
        with store_call(f"reading the tags of bucket {bucket}"):
            answered = client.get_bucket_tagging(Bucket=bucket)
    except ObjectNotFoundError:
        return {}
    return {tag["Key"]: tag["Value"] for tag in answered["TagSet"]}


def _mark(client: S3Client, bucket: str, tags: Mapping[str, str]) -> None:
    """Replace all of the bucket's tags with `tags`."""
    client.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": [{"Key": key, "Value": value} for key, value in sorted(tags.items())]})


async def trash_owned_by(session: AsyncSession, warehouse_id: str) -> list[TrashRecord]:
    """The trash records of objects dropped in the warehouse, tables first and then namespaces from the deepest up.

    The warehouse's delete must end them: once it is gone, maintenance refuses their locations and their grants are left
    behind.
    """
    owned = await trash.under(session, warehouse_id)
    return sorted(owned, key=lambda r: (r.kind == "namespace", -len(r.id.split(CATALOG_DELIMITER))))


def bucket_is_missing(bucket: str, storage_options: StorageOptions) -> bool:
    """Whether the store says that `bucket` does not exist. Blocking.

    Raises:
        ServiceUnavailableError: The store did not answer.
        InternalError: The store refused the question, which says nothing of the bucket.
    """
    try:
        # A listing, because a `HEAD` is answered without a body, and so without the code that names a missing bucket.
        with store_call(f"looking for bucket {bucket}"):
            object_client(storage_options).list_objects_v2(Bucket=bucket, MaxKeys=1)
    except BucketNotFoundError:
        return True
    except StorageError as exc:
        raise store_refusal(exc, reading=f"whether bucket {bucket} exists", so="nothing is deleted") from exc
    return False


def is_in_a_missing_bucket(uri: str, storage_options: StorageOptions) -> bool:
    """Whether `uri` is in a bucket of the estate's store that the store says does not exist. Blocking.

    False too when the store does not say, so that a caller asking after a failed read keeps that failure.
    """
    if not on_s3(uri):
        return False
    try:
        return bucket_is_missing(split_s3_uri(uri)[0], storage_options)
    except LanceNamespaceError:
        return False


def purge_bucket(bucket: str, storage_options: StorageOptions, *, before_each_delete: Callable[[], None]) -> int:
    """Delete every version of every object in `bucket`, and then the bucket. This cannot be undone.

    S3 counts noncurrent versions and delete markers as content, and refuses to delete a bucket that has any. It may be
    repeated: a bucket that is already gone counts 0.

    Args:
        bucket: The bucket to empty and delete.
        storage_options: The options that reach the store.
        before_each_delete: Called before each delete request, and stops the purge by raising. The caller renews its lease
            here, so that a purge another delete took over does not empty a bucket made again since.

    Returns:
        The number of object versions deleted.

    Raises:
        OSError: The store refused a call or did not answer. What was deleted stays deleted, and the bucket remains.
    """
    removed = 0
    try:
        removed = stored_objects.delete_every_version(bucket, storage_options, before_each_delete=before_each_delete)
        before_each_delete()
        with store_call(f"deleting bucket {bucket}"):
            object_client(storage_options).delete_bucket(Bucket=bucket)
    except BucketNotFoundError:
        log.info("warehouse_bucket_already_absent", extra={"bucket": bucket})
    log.info("warehouse_bucket_purged", extra={"bucket": bucket, "objects": removed})
    return removed


def ensure_catalog_row(ns: LanceNamespace, warehouse_id: str) -> None:
    """Make the namespace named after the warehouse in `ns`, unless it exists.

    Every name in a warehouse begins with its id, and `ns` refuses a namespace whose parent is missing.
    """
    try:
        native.call(ns, "describe_namespace", DescribeNamespaceRequest(id=[warehouse_id]))
    except NamespaceNotFoundError:
        # Another replica may have made it first.
        with suppress(NamespaceAlreadyExistsError):
            native.call(ns, "create_namespace", CreateNamespaceRequest(id=[warehouse_id], properties=with_minted_uuid(None)))


def listing_key(record: WarehouseRecord) -> ListingKey:
    """Where `record` sorts in the warehouse listing."""
    return ListingKey(created_at=record.created_at, id=record.id)
