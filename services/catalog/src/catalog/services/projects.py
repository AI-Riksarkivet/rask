"""The project registry: reads and writes of `rask.projects`.

A project exists while its row stands. Once its delete has started, `deleting_by` is set and every door but that delete
treats the project as absent. The database refuses to delete the row while a role or a warehouse names it, including a
deleted warehouse whose bytes were kept.
"""

from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any, Final

from lance_namespace import ConcurrentModificationError
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, delete, func, select, tuple_, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.not_found import ProjectNotFoundError
from catalog.services import delete_runs
from catalog.services.registries import GIT, Claim, ListingKey, ProtectionChange, judge_claim, protection_values
from catalog.services.row_locks import waiting_at_most
from lakehouse.records.project_records import ProjectRecord, ProjectRow, project_record


#: The relation the audit trail names a delete's starter by.
DELETING_BY: Final = "deleting_by"

_COLUMNS: Final = (
    col(ProjectRow.id),
    col(ProjectRow.created_at),
    col(ProjectRow.created_by),
    col(ProjectRow.protected),
    col(ProjectRow.protected_by),
    col(ProjectRow.managed_by),
    col(ProjectRow.deleting_by),
)


async def get_project(session: AsyncSession, project_id: str) -> ProjectRecord | None:
    """The project, or `None` when it does not exist or its delete has started."""
    record = await get_project_record(session, project_id)
    return None if record is None or record.is_being_deleted else record


async def hold_declared(session: AsyncSession, project_id: str) -> bool:
    """Whether git declares the project, holding its row until the transaction ends.

    A release of the project waits for the hold, and so sees what this transaction writes beneath it.
    """
    row = (await session.exec(select(ProjectRow).where(col(ProjectRow.id) == project_id).with_for_update(read=True))).first()
    return row is not None and row.deleting_by is None and row.managed_by == GIT


async def get_project_record(session: AsyncSession, project_id: str) -> ProjectRecord | None:
    """The project, even while it is being deleted, or `None`."""
    row = (await session.exec(select(ProjectRow).where(col(ProjectRow.id) == project_id))).first()
    return None if row is None else project_record(row)


async def hold_project(session: AsyncSession, project_id: str) -> ProjectRecord | None:
    """`get_project`, holding the row `FOR SHARE` until the transaction ends.

    The start of a delete updates the row and so waits for the hold. A warehouse or role created under it is committed
    before the delete reads which ones the project holds.
    """
    statement = select(ProjectRow).where(col(ProjectRow.id) == project_id, col(ProjectRow.deleting_by).is_(None)).with_for_update(read=True)
    row = (await session.exec(statement)).first()
    return None if row is None else project_record(row)


async def require_held(session: AsyncSession, project_id: str, *, judged: ProjectRecord | None = None) -> ProjectRecord:
    """`hold_project`, for a write that adds something to the project.

    Call it in the transaction that writes. A project read earlier may be gone by then, and the database would refuse the
    write for a key that names nothing. `judged` is the record the caller was admitted on.

    Raises:
        ProjectNotFoundError: The project does not exist, or its delete has started.
        ConcurrentModificationError: Another transaction held the project's row past the wait, or the project passed
            between git and its doors since `judged`.
    """
    async with waiting_at_most(session, what=f"project {project_id!r}"):
        held = await hold_project(session, project_id)
    if held is None:
        raise ProjectNotFoundError(f"project not found: {project_id}")
    if judged is not None and held.managed_by != judged.managed_by:
        raise _changed_hands(project_id)
    return held


def _changed_hands(project_id: str) -> ConcurrentModificationError:
    return ConcurrentModificationError(f"project {project_id!r} changed hands between git and its doors while it was changed; retry")


async def _held(session: AsyncSession, project_id: str) -> ProjectRecord | None:
    """`get_project_record`, holding the row `FOR SHARE` until the transaction ends."""
    row = (await session.exec(select(ProjectRow).where(col(ProjectRow.id) == project_id).with_for_update(read=True))).first()
    return None if row is None else project_record(row)


async def establish(session: AsyncSession, project_id: str, *, created_by: str | None, claim: Claim | None = None) -> tuple[ProjectRecord, bool]:
    """Insert the project, or find the one that stands, and say whether this call inserted it.

    A create may be repeated: the project keeps the time and author of its first one. The row is held until the transaction
    ends, so a delete that starts meanwhile waits for the grant the create writes and removes it too.

    Args:
        session: The caller's transaction.
        project_id: The project's id.
        created_by: Who makes it.
        claim: Given when git declares the project, which is then marked as git's. A project made at its own doors is marked
            only by a claim that adopts.

    Raises:
        ConcurrentModificationError: The project is being deleted, or was deleted during the call.
        NotDeclaredByGitError: `claim` does not adopt, and the project was made at its own doors.
        PermissionDeniedError: No `claim` was given, and git declares the project.
    """
    values = {"id": project_id, "created_by": created_by, "managed_by": GIT if claim is not None else None}
    inserted = await session.exec(insert(ProjectRow).values(**values).on_conflict_do_nothing(index_elements=["id"]).returning(*_COLUMNS))
    row = inserted.mappings().first()
    record = _written(row) if row is not None else await _held(session, project_id)
    if record is None:
        raise ConcurrentModificationError(f"project {project_id!r} was deleted while it was created; retry")
    if record.is_being_deleted:
        raise ConcurrentModificationError(f"project {project_id!r} is being deleted; create it once its delete has finished")
    judge_claim(record.managed_by, claim, obj=f"project:{project_id}")
    if claim is Claim.ADOPT and record.managed_by != GIT:
        adopted = await set_manager(session, project_id, manager=GIT)
        if adopted is None:
            raise ConcurrentModificationError(f"project {project_id!r} was deleted while it was adopted; retry")
        record = adopted
    return record, row is not None


async def set_protection(
    session: AsyncSession, project_id: str, *, change: ProtectionChange, judged: ProjectRecord | None = None
) -> tuple[ProjectRecord, ProjectRecord] | None:
    """Apply `change` to the project's deletion protection. Answers it before and after, or `None` when it does not exist.

    `judged` is the record the caller was admitted on.

    Raises:
        ConcurrentModificationError: The project is being deleted, or passed between git and its doors since `judged`.
    """
    standing = select(ProjectRow).where(col(ProjectRow.id) == project_id).with_for_update(key_share=True)
    row = (await session.exec(standing.execution_options(populate_existing=True))).first()
    before = None if row is None else project_record(row)
    values = protection_values(change, protected=col(ProjectRow.protected), protected_by=col(ProjectRow.protected_by))
    after = await _updated(session, project_id, values, judged=judged)
    return None if before is None or after is None else (before, after)


async def set_manager(session: AsyncSession, project_id: str, *, manager: str | None) -> ProjectRecord | None:
    """Record who manages the project: git, or its own doors for `None`. Returns `None` when it does not exist.

    Raises:
        ConcurrentModificationError: The project is being deleted.
    """
    return await _updated(session, project_id, {"managed_by": manager})


async def release_marked(session: AsyncSession) -> list[str]:
    """Hand every project git manages back to its own doors, and return their ids, sorted."""
    statement = update(ProjectRow).where(col(ProjectRow.managed_by).is_not(None)).values(managed_by=None)
    released = await session.exec(statement.returning(col(ProjectRow.id)))
    return sorted(released.scalars())


async def _updated(session: AsyncSession, project_id: str, values: dict[str, object], *, judged: ProjectRecord | None = None) -> ProjectRecord | None:
    """Write `values` on the project. `None` when it does not exist.

    Raises:
        ConcurrentModificationError: The project is being deleted, or passed between git and its doors since `judged`.
    """
    statement = update(ProjectRow).where(col(ProjectRow.id) == project_id, col(ProjectRow.deleting_by).is_(None))
    if judged is not None:
        statement = statement.where(col(ProjectRow.managed_by).is_not_distinct_from(judged.managed_by))
    written = await session.exec(statement.values(**values).returning(*_COLUMNS))
    if (row := written.mappings().first()) is not None:
        return _written(row)
    stands = await get_project_record(session, project_id)
    if stands is None:
        return None
    if stands.is_being_deleted:
        raise ConcurrentModificationError(f"project {project_id!r} is being deleted; nothing changes it until its delete has ended it")
    raise _changed_hands(project_id)


def _written(row: Mapping[str, Any]) -> ProjectRecord:
    """The project a write's RETURNING gave back."""
    return project_record(ProjectRow.model_validate(dict(row)))


async def mark_deleting(session: AsyncSession, read: ProjectRecord, *, by: str, attempt: str) -> ProjectRecord | None:
    """Record that `attempt` runs the project's delete. A delete already started keeps its first starter.

    It waits for every warehouse create and grant that holds the project.

    Returns:
        The project, or `None` when it changed since `read` (it is gone, was made again, or its protection or manager
        changed), or when another attempt runs its delete and its lease has not ended.
    """
    statement = update(ProjectRow).where(
        col(ProjectRow.id) == read.id,
        col(ProjectRow.created_at) == read.created_at,
        col(ProjectRow.protected) == read.protected,
        col(ProjectRow.managed_by).is_not_distinct_from(read.managed_by),
        delete_runs.free_for_another(col(ProjectRow.deleting_attempt), col(ProjectRow.deleting_since)),
    )
    values = {"deleting_by": func.coalesce(col(ProjectRow.deleting_by), by), "deleting_attempt": attempt, "deleting_since": func.clock_timestamp()}
    written = await session.exec(statement.values(**values).returning(*_COLUMNS))
    row = written.mappings().first()
    return None if row is None else _written(row)


async def renew_its_delete(session: AsyncSession, project_id: str, attempt: str) -> bool:
    """Renew the lease of `attempt` on the project's delete. `False` when it no longer runs the delete.

    The row stays locked until the transaction ends.
    """
    renewed = await session.exec(
        update(ProjectRow)
        .where(col(ProjectRow.id) == project_id, col(ProjectRow.deleting_attempt) == attempt)
        .values(deleting_since=func.clock_timestamp())
        .returning(col(ProjectRow.id))
    )
    return renewed.first() is not None


async def stop_running_its_delete(session: AsyncSession, project_id: str, attempt: str) -> None:
    """End the lease of `attempt`, so that a repeated delete can take over at once. The delete stays started."""
    await session.exec(
        update(ProjectRow)
        .where(col(ProjectRow.id) == project_id, col(ProjectRow.deleting_attempt) == attempt)
        .values(deleting_attempt=None, deleting_since=None)
    )


async def hold_for_its_end(session: AsyncSession, project_id: str) -> None:
    """Keep every new row that names the project waiting until the transaction ends.

    What names it can then be read once and the project's row deleted, with nothing arriving in between.
    """
    await session.exec(select(ProjectRow.id).where(col(ProjectRow.id) == project_id).with_for_update())


async def delete_project(session: AsyncSession, project_id: str, attempt: str) -> bool:
    """Delete the project's row. `False` when `attempt` no longer runs its delete.

    The database refuses it while a warehouse or a role names the project.
    """
    deleted = await session.exec(
        delete(ProjectRow).where(col(ProjectRow.id) == project_id, col(ProjectRow.deleting_attempt) == attempt).returning(col(ProjectRow.id))
    )
    return deleted.first() is not None


async def hold_while_granted(session: AsyncSession, project_id: str) -> datetime | None:
    """`standing_since`, holding the row until the transaction ends so that no delete starts meanwhile."""
    held = await hold_project(session, project_id)
    return None if held is None else held.created_at


async def standing_since(session: AsyncSession, project_id: str) -> datetime | None:
    """When the project was made, or `None` when it does not exist or its delete has started."""
    record = await get_project(session, project_id)
    return None if record is None else record.created_at


async def stands(session: AsyncSession, project_id: str) -> bool:
    """Whether the project's row exists, even while it is being deleted."""
    return await get_project_record(session, project_id) is not None


def listing_key(record: ProjectRecord) -> ListingKey:
    """Where `record` sorts in the project listing."""
    return ListingKey(created_at=record.created_at, id=record.id)


async def project_page(session: AsyncSession, *, after: ListingKey | None, limit: int, among: Collection[str] | None = None) -> list[ProjectRecord]:
    """Up to `limit` projects after `after`, by creation time and then id, only those in `among` where it is given.

    Those being deleted are left out.
    """
    statement = select(ProjectRow).where(col(ProjectRow.deleting_by).is_(None))
    if among is not None:
        statement = statement.where(col(ProjectRow.id).in_(list(among)))
    if after is not None:
        statement = statement.where(tuple_(col(ProjectRow.created_at), col(ProjectRow.id)) > tuple_(after.created_at, after.id))
    rows = await session.exec(statement.order_by(col(ProjectRow.created_at), col(ProjectRow.id)).limit(limit))
    return [project_record(row) for row in rows]
