"""The warehouse registry's writes and the reads the catalog's doors make, and the warehouse's bucket: one row of
``rask.warehouses`` a warehouse (ADR 0230, ``lakehouse.records.warehouse_records``).

A warehouse is one bucket owned by one project, and its id is the first segment of every name beneath it ([[LH-593]],
ADR 0206): a table created as ``acme$bronze$t`` lands in warehouse ``acme``'s bucket and is absent from every other.
A bucket is one warehouse's by the table's unique constraint, so of two creates naming one bucket the database admits
one. A delete that keeps the bucket's bytes keeps the warehouse's row, marked ``deleted_at``: the row is the claim that
keeps the bucket its project's, so no other project registers a bucket still holding this project's data, until a delete
with purge removes the bytes and then the row. A row marked deleted is no warehouse to any door but the two that may act
on it: a create of the same id, project and bucket, which brings it back, and a delete with purge.

A bucket the catalog makes carries its warehouse's mark, a bucket tag (:data:`BUCKET_MARK`), and a create over a bucket
that stands is admitted only on that mark (:func:`provision_bucket`). Before it touches the store a create holds the row
of its id for its attempt and a request's lease (:func:`file_claim`): the warehouse that stands, one kept deleted, or,
where no row holds the id, a claim it files on the id and the bucket, a row that does not stand, so the database decides
two creates naming either before the store is read. Only the create holding the row touches the store: making a bucket
and marking it are two store calls, and a create reading the bucket between them could not tell it from one nobody
marked, and a warehouse's own row marks its bucket whatever it carries, which is sound only while that row still holds
the bucket. So another create of the same warehouse is told to retry, and a delete's mark lands on no row a create
holds (:func:`mark_deleting`), until the holder has finished, or its lease has passed (:func:`withdraw_lapsed`). The
bucket's IO here is blocking, and its callers threadpool it; the registry's reads and writes take the request's
session.
"""

import logging
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from datetime import datetime
from enum import StrEnum
from itertools import batched
from typing import Any, Final
from uuid import uuid4

from lance_namespace import (
    ConcurrentModificationError,
    CreateNamespaceRequest,
    DescribeNamespaceRequest,
    InternalError,
    LanceNamespace,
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
from lakehouse.records import trash
from lakehouse.records.trash import TrashRecord
from lakehouse.records.warehouse_records import DeleteMode, WarehouseRecord, WarehouseRow, WarehouseStatus, get_warehouse, warehouse_record
from lakehouse.storage import stored_objects
from lakehouse.storage.client import S3Client
from lakehouse.storage.errors import BucketExistsError, BucketNotFoundError, ObjectNotFoundError, store_call
from lakehouse.storage.options import DEFAULT_REGION, StorageOptions, object_client


log = logging.getLogger(__name__)

#: Every column of a warehouse's row, as a write's RETURNING reads it back.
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
    col(WarehouseRow.is_primary),
    col(WarehouseRow.created_at),
    col(WarehouseRow.deleted_at),
    col(WarehouseRow.deleting_by),
    col(WarehouseRow.claim_attempt),
    col(WarehouseRow.held_by),
)


def _written(row: Mapping[str, Any] | None) -> WarehouseRecord | None:
    return None if row is None else warehouse_record(WarehouseRow.model_validate(dict(row)))


class WantedWarehouse(BaseModel):
    """What a create asks of a warehouse: the fields a create owns, each ``None`` where it names nothing.

    ``endpoint`` names the store the bucket is in ([[LH-067]]), the empty string re-pointing a warehouse at the estate's;
    ``delete_mode`` is its delete profile (ADR 0146), :attr:`DeleteMode.ESTATE` clearing it back to the estate's grace
    period, with ``trash_grace_days`` beside a soft one; ``protection`` arms or clears its deletion protection
    ([[LH-548]]); ``primary`` arms the project's primary mark, which a create naming nothing carries forward; ``claim``
    makes it, or takes it over, as git's (ADR 0235).
    """

    model_config = ConfigDict(frozen=True)

    id: str
    project: str
    bucket: str
    endpoint: str | None = None
    delete_mode: DeleteMode | None = None
    trash_grace_days: float | None = None
    protection: ProtectionChange | None = None
    primary: bool = False
    claim: Claim | None = None


def grace_days(record: WarehouseRecord | None, *, estate: float) -> float:
    """The days a drop under the warehouse ``record`` stays recoverable, 0 for a destroying drop.

    A warehouse that names no profile, and the estate's own warehouse, which has no row, take the estate's grace period.
    """
    return estate if record is None else record.grace_days(estate=estate)


async def grace_days_under(session: AsyncSession, segments: list[str], *, estate: float) -> float:
    """The days a drop of the object ``segments`` names stays recoverable: its warehouse's profile, read now.

    The warehouse is the name's first segment ([[LH-593]]); the estate's own warehouse, which has no row, takes ``estate``.
    Read at the drop and stamped on the trash record, so a profile changed later shortens no window already open.
    """
    if not segments:
        return estate
    return grace_days(await get_warehouse(session, segments[0]), estate=estate)


async def warehouse_row(session: AsyncSession, warehouse_id: str) -> WarehouseRecord | None:
    """The row holding the id ``warehouse_id``: a warehouse that stands, one deleted with its bytes kept, or a create's
    claim; ``None`` while no row holds it."""
    row = (await session.exec(select(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id))).first()
    return None if row is None else warehouse_record(row)


async def bucket_holder(session: AsyncSession, bucket: str) -> WarehouseRecord | None:
    """The row holding ``bucket``: a warehouse that stands, one deleted with its bucket's bytes kept, or a create's
    claim; ``None`` while no row holds it."""
    row = (await session.exec(select(WarehouseRow).where(col(WarehouseRow.bucket) == bucket))).first()
    return None if row is None else warehouse_record(row)


async def project_of(session: AsyncSession, warehouse_id: str) -> str | None:
    """The tenant owning warehouse ``warehouse_id``, or ``None`` for the estate's own warehouse or an id no warehouse holds.

    A name's project is its first segment's warehouse's ([[LH-593]]). Its consumers are the run rule's admin, a label's
    project, a role grant's tenant, and a lineage event's ``rask_lance.project`` facet, where ``None`` costs an event its watchers
    and never its author.
    """
    record = await get_warehouse(session, warehouse_id)
    return record.project if record is not None else None


async def served_ids(session: AsyncSession, *, estate: str) -> list[str]:
    """Every warehouse a name may begin with, the estate's own among those that stand, sorted."""
    ids = await session.exec(select(WarehouseRow.id).where(col(WarehouseRow.deleted_at).is_(None)))
    return sorted({estate, *ids})


async def served_ids_after(session: AsyncSession, *, estate: str, after: str | None, limit: int, among: Collection[str] | None = None) -> list[str]:
    """Up to ``limit`` of :func:`served_ids` after the id ``after``, in order: the keyset a root listing pages by; only those
    ``among`` names where it names any."""
    statement = select(WarehouseRow.id).where(col(WarehouseRow.deleted_at).is_(None))
    if after is not None:
        statement = statement.where(col(WarehouseRow.id) > after)
    if among is not None:
        statement = statement.where(col(WarehouseRow.id).in_(list(among)))
    ids = list(await session.exec(statement.order_by(col(WarehouseRow.id)).limit(limit)))
    serves_estate = (after is None or estate > after) and (among is None or estate in among)
    return sorted({*ids, *([estate] if serves_estate else [])})[:limit]


async def warehouse_page(session: AsyncSession, *, after: ListingKey | None, limit: int) -> list[WarehouseRecord]:
    """Up to ``limit`` warehouses that stand, after ``after`` in their listing's order (creation time, then id)."""
    statement = select(WarehouseRow).where(col(WarehouseRow.deleted_at).is_(None))
    if after is not None:
        statement = statement.where(tuple_(col(WarehouseRow.created_at), col(WarehouseRow.id)) > tuple_(after.created_at, after.id))
    rows = await session.exec(statement.order_by(col(WarehouseRow.created_at), col(WarehouseRow.id)).limit(limit))
    return [warehouse_record(row) for row in rows]


async def warehouses_of(session: AsyncSession, projects: list[str]) -> dict[str, list[WarehouseRecord]]:
    """The warehouses that stand in each of ``projects``, by id; a project holding none is absent."""
    rows = await session.exec(
        select(WarehouseRow).where(col(WarehouseRow.project).in_(projects), col(WarehouseRow.deleted_at).is_(None)).order_by(col(WarehouseRow.id))
    )
    held: dict[str, list[WarehouseRecord]] = {}
    for row in rows:
        held.setdefault(row.project, []).append(warehouse_record(row))
    return held


async def named_by(session: AsyncSession, project: str) -> list[WarehouseRecord]:
    """Every row naming ``project``, by id: the warehouses that stand, those deleted with their bytes kept, and the claims
    of creates under way (a claim past its lease until the catalog's timer withdraws it)."""
    rows = await session.exec(select(WarehouseRow).where(col(WarehouseRow.project) == project).order_by(col(WarehouseRow.id)))
    return [warehouse_record(row) for row in rows]


def _profile_values(wanted: WantedWarehouse) -> dict[str, Any]:
    """The delete-profile columns ``wanted`` writes, none where it names no profile."""
    if wanted.delete_mode is None:
        return {}
    if wanted.delete_mode is DeleteMode.ESTATE:
        return {"delete_mode": None, "trash_grace_days": None}
    return {"delete_mode": wanted.delete_mode.value, "trash_grace_days": wanted.trash_grace_days if wanted.delete_mode is DeleteMode.SOFT else None}


async def add(session: AsyncSession, wanted: WantedWarehouse) -> WarehouseRecord | None:
    """Insert the warehouse ``wanted`` names, active, at the database's time; ``None`` when a row holds its id or its bucket,
    as a create racing this one may have just made it. Its project's row must stand: the caller holds it
    (``catalog.services.projects.hold_project``)."""
    values: dict[str, Any] = {
        "id": wanted.id,
        "project": wanted.project,
        "bucket": wanted.bucket,
        "endpoint": wanted.endpoint or None,
        "is_primary": wanted.primary,
        "managed_by": GIT if wanted.claim is not None else None,
        **_profile_values(wanted),
    }
    if wanted.protection is not None and wanted.protection.protected:
        values |= {"protected": True, "protected_by": wanted.protection.by}
    inserted = await session.exec(insert(WarehouseRow).values(**values).on_conflict_do_nothing().returning(*_COLUMNS))
    return _written(inserted.mappings().first())


async def converge(session: AsyncSession, wanted: WantedWarehouse, *, judged: WarehouseRecord) -> tuple[WarehouseRecord, WarehouseRecord] | None:
    """Write what ``wanted`` names onto the standing warehouse of its id, project and bucket while the create whose
    attempt ``judged`` names holds it, and end the hold; the row as it stood and as written, or ``None`` when that create
    no longer holds it: its hold lapsed and another create took it over, or the catalog's timer withdrew it.

    Only the fields the create names are written, each against the row as it stands under its lock, so a deactivation,
    an arming or a mark landing beside the create is kept: ``endpoint``, the delete profile and protection where named,
    and the primary mark where armed. Every create is judged against that row (``registries.judge_claim``), so one
    that read the warehouse before another marked or released it changes nothing, and a create that adopts marks it.

    Raises:
        NotDeclaredByGitError: ``wanted`` claims the warehouse without adopting it, and it stands unmarked.
        PermissionDeniedError: ``wanted`` claims nothing, and git declares the warehouse.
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
    if wanted.primary:
        values["is_primary"] = True
    written = await _updated(session, wanted.id, values)
    if written is None:
        raise InternalError(f"warehouse {wanted.id!r} was locked for its write and then not found")
    return replaced, written


async def _updated(
    session: AsyncSession, warehouse_id: str, values: dict[str, Any], *, project: str | None = None, judged: WarehouseRecord | None = None
) -> WarehouseRecord | None:
    """Write ``values`` on the standing warehouse ``warehouse_id`` (of ``project``, where named), only while ``judged``'s
    party still owns its declaration where one is given; the row as written, or ``None`` when no such warehouse stands.

    Raises:
        ConcurrentModificationError: The warehouse's delete has started; no change but its delete's lands until it has
            ended. Or its declaration changed hands since ``judged`` was read.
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


async def set_status(session: AsyncSession, warehouse_id: str, *, status: WarehouseStatus, judged: WarehouseRecord | None = None) -> WarehouseRecord | None:
    """Deactivate or activate the warehouse; the row as written, or ``None`` when it does not stand. Only the status is
    written, so a create converging beside it keeps it and it keeps the create's fields. With ``judged``, the record its
    caller was admitted on, the write lands only while the same party owns the warehouse's declaration."""
    return await _updated(session, warehouse_id, {"status": status.value}, judged=judged)


async def set_protection(
    session: AsyncSession, warehouse_id: str, *, project: str, change: ProtectionChange, judged: WarehouseRecord | None = None
) -> WarehouseRecord | None:
    """Apply ``change`` to ``project``'s warehouse ``warehouse_id``; the row as written, or ``None`` when no such warehouse
    of ``project`` stands. With ``judged``, the record its caller was admitted on, the write lands only while the same
    party owns the warehouse's declaration."""
    values = protection_values(change, protected=col(WarehouseRow.protected), protected_by=col(WarehouseRow.protected_by))
    return await _updated(session, warehouse_id, values, project=project, judged=judged)


async def release(session: AsyncSession, warehouse_id: str) -> WarehouseRecord | None:
    """Hand the standing warehouse ``warehouse_id`` back to its own doors; the row as written, or ``None`` when it does
    not stand. A warehouse whose delete started and stopped is released too, so the delete its declaring identity could
    not finish is its project's to finish.

    Raises:
        ConcurrentModificationError: An attempt runs the warehouse's delete; retry once it has ended or stopped.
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
    """Record that ``attempt``, started by ``by``, runs the delete of the warehouse ``read`` names, keeping the starter of a
    delete already started; the row as written, or ``None`` when the row is no longer the one the delete read and judged
    (made again since, ended, protected, or declared in git since), or, unless ``purging``, no longer stands, or another
    attempt runs its delete within the lease (``delete_runs.LEASE``, on the database's clock), or a create holds it
    (:func:`file_claim`): that create may be marking the bucket for this warehouse, which is sound only while its row
    holds the bucket. The update waits for a create's or a grant's transaction holding the row."""
    statement = update(WarehouseRow).where(
        col(WarehouseRow.id) == read.id,
        col(WarehouseRow.claim_attempt).is_(None),
        col(WarehouseRow.held_by).is_(None),
        col(WarehouseRow.created_at) == read.created_at,
        col(WarehouseRow.protected) == read.protected,
        col(WarehouseRow.managed_by).is_not_distinct_from(read.managed_by),
        delete_runs.free_for_another(col(WarehouseRow.deleting_attempt), col(WarehouseRow.deleting_since)),
    )
    if not purging:
        statement = statement.where(col(WarehouseRow.deleted_at).is_(None))
    values = {"deleting_by": func.coalesce(col(WarehouseRow.deleting_by), by), "deleting_attempt": attempt, "deleting_since": func.clock_timestamp()}
    written = await session.exec(statement.values(**values).returning(*_COLUMNS))
    return _written(written.mappings().first())


async def changed_under_its_delete(session: AsyncSession, read: WarehouseRecord) -> bool:
    """Whether the warehouse ``read`` names is no longer the one a delete read: its row gone or made again since, or its
    delete run by another attempt within the lease (``delete_runs.LEASE``, on the database's clock)."""
    same = select(col(WarehouseRow.id)).where(
        col(WarehouseRow.id) == read.id,
        col(WarehouseRow.created_at) == read.created_at,
        delete_runs.free_for_another(col(WarehouseRow.deleting_attempt), col(WarehouseRow.deleting_since)),
    )
    return (await session.exec(same)).first() is None


async def renew_its_delete(session: AsyncSession, warehouse_id: str, attempt: str) -> bool:
    """Whether ``attempt`` still runs the delete of ``warehouse_id`` (no other took it over, and no end ended it), renewing
    its lease from now where it does; the row stays locked until the transaction ends."""
    renewed = await session.exec(
        update(WarehouseRow)
        .where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleting_attempt) == attempt)
        .values(deleting_since=func.clock_timestamp())
        .returning(col(WarehouseRow.id))
    )
    return renewed.first() is not None


async def stop_running_its_delete(session: AsyncSession, warehouse_id: str, attempt: str) -> None:
    """Leave the delete of ``warehouse_id`` started and run by no attempt, where ``attempt`` runs it, so its re-issue takes it
    at once."""
    await session.exec(
        update(WarehouseRow)
        .where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleting_attempt) == attempt)
        .values(deleting_attempt=None, deleting_since=None)
    )


async def hold_for_ending(session: AsyncSession, warehouse_id: str, attempt: str) -> bool:
    """Hold the row of ``warehouse_id`` until the transaction ends, while ``attempt`` runs its delete; whether it does. A row
    another attempt runs is that attempt's to end, and one no delete marks was ended, and may have been made again since."""
    held = await session.exec(
        select(WarehouseRow.id).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleting_attempt) == attempt).with_for_update()
    )
    return held.first() is not None


async def mark_deleted(session: AsyncSession, warehouse_id: str, attempt: str) -> bool:
    """End the standing warehouse ``warehouse_id`` whose delete ``attempt`` runs and keep its row as its bucket's claim, the
    bytes being kept, clearing the mark; whether it did.

    The kept row is its project's own, whoever declared the warehouse: git's declaration of it ends with it, so the
    project's admin can purge the bucket or bring the warehouse back at its doors."""
    ended = await session.exec(
        update(WarehouseRow)
        .where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleted_at).is_(None), col(WarehouseRow.deleting_attempt) == attempt)
        .values(deleted_at=func.now(), deleting_by=None, deleting_attempt=None, deleting_since=None, managed_by=None)
        .returning(col(WarehouseRow.id))
    )
    return ended.first() is not None


async def remove(session: AsyncSession, warehouse_id: str, attempt: str) -> bool:
    """Delete the warehouse's row whose delete ``attempt`` runs, standing or deleted, once its bucket's bytes are gone;
    whether it did."""
    removed = await session.exec(
        delete(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleting_attempt) == attempt).returning(col(WarehouseRow.id))
    )
    return removed.first() is not None


def _standing(warehouse_id: str) -> tuple[ColumnElement[bool], ...]:
    """The conditions under which the warehouse ``warehouse_id`` stands with no delete started."""
    return (col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleted_at).is_(None), col(WarehouseRow.deleting_by).is_(None))


async def hold_while_granted(session: AsyncSession, warehouse_id: str) -> datetime | None:
    """Hold the row of the standing warehouse ``warehouse_id`` until the transaction ends, so no delete marks it meanwhile;
    when the warehouse it holds was made, or ``None`` when it does not stand with no delete started."""
    held = await session.exec(select(WarehouseRow.created_at).where(*_standing(warehouse_id)).with_for_update(read=True))
    return held.first()


async def standing_since(session: AsyncSession, warehouse_id: str) -> datetime | None:
    """When the warehouse ``warehouse_id`` was made, while it stands with no delete started, or ``None``."""
    return (await session.exec(select(WarehouseRow.created_at).where(*_standing(warehouse_id)))).first()


async def stands(session: AsyncSession, warehouse_id: str) -> bool:
    """Whether the warehouse stands, a delete it names included: a row whose delete has not ended it."""
    row = await warehouse_row(session, warehouse_id)
    return row is not None and row.deleted_at is None


async def remove_deleted(session: AsyncSession, wanted: WantedWarehouse, *, judged: WarehouseRecord) -> WarehouseRecord | None:
    """Delete the row ``judged`` of the warehouse ``wanted`` names while it does not stand on the same project and bucket,
    a warehouse deleted with its bytes kept or a create's claim, held by the create whose attempt ``judged`` names: the
    one create that brings it back. The row as it stood, or ``None`` when that create no longer holds it: its hold
    lapsed and another create took it over, or the catalog's timer withdrew it."""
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
    """A token naming one create's attempt at a claim."""
    return uuid4().hex


def _lapsed(since: datetime | None) -> ColumnElement[bool]:
    """Whether a create has held the row past a request's lease since ``since``, a column, on the database's clock."""
    return col(since) <= func.clock_timestamp() - request_lease.LEASE


def _claim_lapsed() -> tuple[ColumnElement[bool], ...]:
    """The conditions under which the row is a claim whose create has held it past a request's lease."""
    return (col(WarehouseRow.claim_attempt).is_not(None), _lapsed(WarehouseRow.claim_since))


def _hold_lapsed() -> tuple[ColumnElement[bool], ...]:
    """The conditions under which a create has held the warehouse's own row past a request's lease."""
    return (col(WarehouseRow.held_by).is_not(None), _lapsed(WarehouseRow.held_since))


async def file_claim(session: AsyncSession, wanted: WantedWarehouse, *, attempt: str) -> None:
    """Hold the row of the warehouse ``wanted`` names for the create ``attempt``: where no row holds the id or the bucket,
    file a claim on both, as git's where the create claims the warehouse for git; where the warehouse's row holds them,
    standing or kept deleted, hold that row while no delete has marked it. A row of the same warehouse whose create has
    held it past a request's lease is taken over as this create's own, a claim's endpoint and git's claim the taker's,
    and the bucket is then judged by its mark alone. Only the create whose attempt holds the row touches the store; any
    other create of the warehouse is told to retry, and a delete's mark waits, while it does. A claim does not stand, so
    no door serves it as a warehouse. Its project's row must stand: the caller holds it
    (``catalog.services.projects.hold_project``).

    The insert takes no lock on a row it conflicts with, so the caller reads the row that holds the id afterwards and
    meets whatever stands then, a claim withdrawn meanwhile included."""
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
    """Withdraw the hold of the create ``attempt`` on the row of ``warehouse_id`` while it still holds it, so a failed
    create leaves nothing: a claim it filed is deleted, and a warehouse's row it held is left as it was. Whether it
    held one: a create whose filing never committed, or whose hold another create took over or the timer withdrew,
    holds none, and nothing changes."""
    filed = delete(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.claim_attempt) == attempt)
    withdrawn = list((await session.exec(filed.returning(col(WarehouseRow.id)))).scalars())
    held = update(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.held_by) == attempt)
    withdrawn += (await session.exec(held.values(held_by=None, held_since=None).returning(col(WarehouseRow.id)))).scalars()
    return bool(withdrawn)


async def withdraw_lapsed(session: AsyncSession, *, limit: int) -> list[str]:
    """Withdraw up to ``limit`` holds whose create has held them past a request's lease: a create that stopped after its
    hold committed (its pod ended, or its own withdrawal failed) left them. A claim is deleted, and a warehouse's row is
    left as it was. The ids withdrawn, sorted."""
    held_past = or_(and_(*_claim_lapsed()), and_(*_hold_lapsed()))
    lapsed = list(await session.exec(select(col(WarehouseRow.id)).where(held_past).limit(limit).with_for_update(skip_locked=True)))
    among = col(WarehouseRow.id).in_(lapsed)
    claims = await session.exec(delete(WarehouseRow).where(among, col(WarehouseRow.claim_attempt).is_not(None)).returning(col(WarehouseRow.id)))
    withdrawn = list(claims.scalars())
    released = update(WarehouseRow).where(among, col(WarehouseRow.held_by).is_not(None)).values(held_by=None, held_since=None)
    withdrawn += (await session.exec(released.returning(col(WarehouseRow.id)))).scalars()
    return sorted(withdrawn)


async def release_marked(session: AsyncSession) -> list[str]:
    """Hand back to their own doors every warehouse git marked; their ids, sorted. A create's claim is no warehouse, and
    keeps what its create asked."""
    marked = (col(WarehouseRow.managed_by).is_not(None), col(WarehouseRow.claim_attempt).is_(None))
    statement = update(WarehouseRow).where(*marked).values(managed_by=None)
    released = await session.exec(statement.returning(col(WarehouseRow.id)))
    return sorted(released.scalars())


#: The bucket tag that marks a bucket as one warehouse's, its value the warehouse id. A bucket tag, so only an identity
#: whose policy grants ``s3:PutBucketTagging`` writes one: the catalog's canned policy does, and no vended session
#: policy names a bucket action at all.
BUCKET_MARK: Final = "rask.warehouse"


class BucketClaim(StrEnum):
    """What a warehouse create may do with a bucket that already stands in the store."""

    #: Admit it only when it carries this warehouse's mark: a bucket the catalog made for this id.
    MARKED = "marked"
    #: Mark it for this warehouse whatever it carries: the warehouse's row already holds the bucket for this id, and the
    #: row, under its unique constraint, is the authority the mark follows.
    HELD = "held"
    #: Mark it for this warehouse while it carries no mark; one marked for another warehouse is still refused.
    ADOPT = "adopt"


def provision_bucket(bucket: str, storage_options: StorageOptions, *, warehouse_id: str, claim: BucketClaim) -> None:
    """Make ``bucket`` the warehouse ``warehouse_id``'s in the store: create and mark it where it is absent, admit it
    where it carries the warehouse's mark, and mark it where ``claim`` allows; refuse it otherwise, changing nothing.

    A bucket that stands may hold another tenant's bytes, or be an operator's, so a create over it is admitted only on
    the mark the catalog wrote when it made the bucket for this id, never on the bucket's existence alone. Of the creates
    of one warehouse only the one whose attempt holds its row calls this (:func:`file_claim`), so no other create of it
    reads the bucket between this call's CreateBucket and its mark, and no delete ends that row before the mark.

    Existence is read with HeadBucket, and the mark is read again after a CreateBucket: a create racing this one may
    have made and marked the bucket between the two, and the store does not always say so (RustFS 1.0.3 answers
    CreateBucket on a bucket that exists with success, measured 2026-12-06, ``scripts/rustfs_admin.py``; S3 in
    us-east-1 answers one of the caller's own buckets so). So no mark is ever written over another warehouse's unless
    the warehouse's row holds the bucket (``HELD``), and a bucket this call found standing is judged by ``claim`` as
    any other. A mark the store refuses removes the bucket this call made, so no unmarked bucket is left for every
    later create to refuse; S3 refuses to delete a bucket holding objects, so that removal takes no bytes. Blocking IO;
    threadpool it.

    Raises:
        NamespaceAlreadyExistsError: The bucket stands with another warehouse's mark, or with none and ``claim`` does not
            adopt it.
        OSError: The store refused a call, or did not answer it.
    """
    client = object_client(storage_options)
    try:
        with store_call(f"reading bucket {bucket}"):
            client.head_bucket(Bucket=bucket)
        made = False
    except ObjectNotFoundError:
        made = _create(client, bucket, region=storage_options.region or DEFAULT_REGION)
    tags = _bucket_tags(client, bucket)
    marked = tags.get(BUCKET_MARK)
    if marked == warehouse_id:
        return
    if claim is BucketClaim.HELD or (marked is None and (made or claim is BucketClaim.ADOPT)):
        _mark_or_remove(client, bucket, {**tags, BUCKET_MARK: warehouse_id}, made=made)
        log.info("warehouse_bucket_marked", extra={"bucket": bucket, "warehouse": warehouse_id, "claim": claim.value, "made": made})
        return
    if marked is None:
        raise NamespaceAlreadyExistsError(
            f"bucket {bucket!r} already exists and the catalog did not make it for warehouse {warehouse_id!r}; an estate "
            "admin takes it over with `adopt_bucket: true`, or choose another bucket"
        )
    raise NamespaceAlreadyExistsError(f"bucket {bucket!r} already exists and is marked as another warehouse's; choose another bucket")


def _mark_or_remove(client: S3Client, bucket: str, tags: Mapping[str, str], *, made: bool) -> None:
    """Write ``tags``, the mark among them, as the bucket's; where the store refuses it, remove the bucket this call
    made while it still carries no mark, so no unmarked bucket is left for every later create to refuse.

    The bucket is read again before it is removed: a create that took this one's claim over past the lease may have
    admitted the bucket meanwhile, adopting it with its mark, and a bucket any create marked is that create's to keep.

    Raises:
        OSError: The store refused the mark, or did not answer.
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
    """Delete ``bucket`` while it carries no mark.

    Raises:
        OSError: The store refused the read or the delete, or did not answer.
    """
    if BUCKET_MARK in _bucket_tags(client, bucket):
        return
    with store_call(f"removing unmarked bucket {bucket}"):
        client.delete_bucket(Bucket=bucket)


def _create(client: S3Client, bucket: str, *, region: str) -> bool:
    """Create ``bucket``, and say whether the store answered that this call made it: ``False`` where it says the bucket
    exists. A store that answers success for a bucket that exists reads as made, which the caller's read of the mark
    judges."""
    # Real AWS S3 REJECTS create_bucket without a LocationConstraint outside us-east-1; RustFS ignores
    # it. Sending it only when region != us-east-1 keeps RustFS working and a real-S3 backend correct.
    # dict[str, object] makes the **splat mismatch every typed create_bucket parameter
    # (boto3-stubs types each one); Any is the correct annotation for a kwargs splat.
    kwargs: dict[str, Any] = {"Bucket": bucket}
    if region != "us-east-1":
        kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
    try:
        with store_call(f"creating bucket {bucket}"):
            client.create_bucket(**kwargs)
    except BucketExistsError:
        # Made since the HeadBucket, by a create racing this one: judged by the mark it carries, as one found standing.
        log.info("warehouse_bucket_exists", extra={"bucket": bucket})
        return False
    return True


def _bucket_tags(client: S3Client, bucket: str) -> dict[str, str]:
    """The tags on ``bucket``; none where the store answers ``NoSuchTagSet`` (a 404)."""
    try:
        with store_call(f"reading the tags of bucket {bucket}"):
            answered = client.get_bucket_tagging(Bucket=bucket)
    except ObjectNotFoundError:
        return {}
    return {tag["Key"]: tag["Value"] for tag in answered["TagSet"]}


def _mark(client: S3Client, bucket: str, tags: Mapping[str, str]) -> None:
    """Write ``tags`` as ``bucket``'s whole tag set: S3 replaces a bucket's tags, so the mark rides with those it keeps."""
    client.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": [{"Key": key, "Value": value} for key, value in sorted(tags.items())]})


async def trash_owned_by(session: AsyncSession, warehouse_id: str) -> list[TrashRecord]:
    """The trash records a delete of ``warehouse_id`` ends, each child's before its parent's.

    THE TRASH GOES WITH THE WAREHOUSE. A recoverable drop keeps a record, the object's grants, its policy and its
    location's claim for an undrop; deleting the warehouse removes what made those locations maintainable and, on
    ``?purge_bucket=true``, the bytes. Measured on the live estate 2026-09-20: 869 of 877 expired records were refused
    `outside the maintained estate`, across 45 warehouses deleted with their trash left behind, and on 2026-10-15 the
    grants such records kept were the reconciler's 17 `ghost_tables`.

    A row is this warehouse's when the name its object was dropped under begins with the warehouse's id ([[LH-593]]),
    read by that prefix (:func:`lakehouse.records.trash.under`).
    """
    owned = await trash.under(session, warehouse_id)
    return sorted(owned, key=lambda r: (r.kind == "namespace", -len(r.id.split(CATALOG_DELIMITER))))


def purge_bucket(bucket: str, storage_options: StorageOptions, *, before_each_delete: Callable[[], None]) -> int:
    """Delete every object in ``bucket`` and then the bucket itself, calling ``before_each_delete`` before each delete
    request, which refuses the next by raising. Returns the object count removed.

    The IRREVERSIBLE half of a warehouse delete, reached only through an explicit ``?purge_bucket=true``.
    S3 refuses to delete a non-empty bucket, so the contents go first, one delete request's worth of the listing at a
    time (a warehouse holds far more than one page of objects), each object's delete recorded as every delete by key is
    ([[LH-232]]). An already-absent bucket is a no-op (0), so a retry after a partial purge converges instead of erroring.
    The delete that runs the purge asks before each request whether it still runs (``delete_runs``), so a purge longer
    than its lease keeps it, and one whose delete another took over deletes no more of a bucket made again since.

    Raises:
        OSError: The store refused the listing, a key's delete or the bucket's, or did not answer it. What was deleted
            before it stays deleted, and the bucket stands.
    """
    root = f"s3://{bucket}"
    removed = 0
    try:
        for listed in batched(stored_objects.iter_under(root, storage_options), stored_objects.DELETE_BATCH, strict=False):
            before_each_delete()
            stored_objects.delete_objects(root, storage_options, [stored.path for stored in listed])
            removed += len(listed)
        before_each_delete()
        with store_call(f"deleting bucket {bucket}"):
            object_client(storage_options).delete_bucket(Bucket=bucket)
    except BucketNotFoundError:
        log.info("warehouse_bucket_already_absent", extra={"bucket": bucket})
    log.info("warehouse_bucket_purged", extra={"bucket": bucket, "objects": removed})
    return removed


def ensure_catalog_row(ns: LanceNamespace, warehouse_id: str) -> None:
    """Give warehouse ``warehouse_id`` its own row in its directory catalog ``ns``, keeping one that is there.

    Every name beneath a warehouse begins with its id ([[LH-593]]), and the directory catalog refuses a namespace whose
    parent has no row. The row carries a uuid as every namespace's does, so no reader of the index meets a row without
    one. Read before it is written: a row that stands costs one read and commits no version of the catalog's index.
    """
    try:
        native.call(ns, "describe_namespace", DescribeNamespaceRequest(id=[warehouse_id]))
    except NamespaceNotFoundError:
        # Lost to another replica making the same row, it is there all the same.
        with suppress(NamespaceAlreadyExistsError):
            native.call(ns, "create_namespace", CreateNamespaceRequest(id=[warehouse_id], properties=with_minted_uuid(None)))


def listing_key(record: WarehouseRecord) -> ListingKey:
    """Where ``record`` sorts in the warehouse listing."""
    return ListingKey(created_at=record.created_at, id=record.id)
