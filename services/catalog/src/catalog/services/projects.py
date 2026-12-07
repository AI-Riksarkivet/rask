"""The project registry's writes, and the reads the catalog's doors make: one row of ``rask.projects`` a tenant
(ADR 0230, ``lakehouse.records.project_records``).

A tenant exists while its row stands, so existence is no warehouse's inference and no OpenFGA tuple's:
``POST /management/v1/projects`` inserts the row and grants its admin in one operation. A warehouse names its project by
a foreign key, so the database refuses a project's delete while any warehouse names it, one deleted with its bytes kept
included. A project whose delete has started names who started it (``deleting_by``) and is absent to every door but that
delete ([[LH-576]]); a warehouse's create holds the project's row while it inserts, so a delete starting meanwhile waits
for it and then finds the warehouse.
"""

from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any, Final

from lance_namespace import ConcurrentModificationError
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, delete, func, select, tuple_, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services import delete_runs
from catalog.services.registries import GIT, Claim, ListingKey, NotDeclaredByGitError, ProtectionChange, declared_in_git, protection_values
from lakehouse.records.project_records import ProjectRecord, ProjectRow, project_record


#: The relation a delete's starter is named by on the trail, as the column that keeps them.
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
    """The project ``project_id``, or ``None`` when it does not exist or its delete has started ([[LH-576]]): no warehouse,
    role, grant or policy is made for a project whose delete is ending what it held."""
    record = await get_project_record(session, project_id)
    return None if record is None or record.is_being_deleted else record


async def get_project_record(session: AsyncSession, project_id: str) -> ProjectRecord | None:
    """The project's row as it stands, a delete it names included, or ``None``: what the delete door reads to start or
    finish a delete."""
    row = (await session.exec(select(ProjectRow).where(col(ProjectRow.id) == project_id))).first()
    return None if row is None else project_record(row)


async def hold_project(session: AsyncSession, project_id: str) -> ProjectRecord | None:
    """The project ``project_id`` while it stands and no delete of it has started, its row held until the transaction
    ends, or ``None``.

    Held ``FOR SHARE``, which a delete's start (an update of the row) waits for: a warehouse created under the hold is
    committed before the delete reads which warehouses the project holds.
    """
    statement = select(ProjectRow).where(col(ProjectRow.id) == project_id, col(ProjectRow.deleting_by).is_(None)).with_for_update(read=True)
    row = (await session.exec(statement)).first()
    return None if row is None else project_record(row)


async def _held(session: AsyncSession, project_id: str) -> ProjectRecord | None:
    """The project's row, a delete it names included, held ``FOR SHARE`` until the transaction ends, or ``None``."""
    row = (await session.exec(select(ProjectRow).where(col(ProjectRow.id) == project_id).with_for_update(read=True))).first()
    return None if row is None else project_record(row)


async def establish(session: AsyncSession, project_id: str, *, created_by: str | None, claim: Claim | None = None) -> tuple[ProjectRecord, bool]:
    """Insert the project ``project_id``, made by ``created_by`` at the database's time, or answer the one that stands;
    the project, and whether this call inserted it.

    With ``claim`` the project is git's (ADR 0235): a new one is inserted marked, one git already declares is answered
    as it stands, and one made at its doors is marked only where the claim adopts it. With none, one git declares is
    refused: a create at its door changes nothing of it, its admins included.

    A project made again keeps the time and author of its first create, so a create retried after its grant failed
    converges. Of two creates at once the database inserts one and the other answers its row. Either way the row is held
    until the transaction ends, so a delete of the project starting meanwhile waits for the grant the create writes, and
    then takes it with the rest.

    Raises:
        ConcurrentModificationError: The project's delete has started; its id is free once that delete has ended
            what it held.
        NotDeclaredByGitError: ``claim`` does not adopt, and the project stands unmarked; it is left as it stood.
        PermissionDeniedError: No ``claim``, and git declares the project that stands.
    """
    values = {"id": project_id, "created_by": created_by, "managed_by": GIT if claim is not None else None}
    inserted = await session.exec(insert(ProjectRow).values(**values).on_conflict_do_nothing(index_elements=["id"]).returning(*_COLUMNS))
    row = inserted.mappings().first()
    # An inserted row is this transaction's own; one that stood is held as a warehouse create holds it.
    record = _written(row) if row is not None else await _held(session, project_id)
    if record is None:
        raise ConcurrentModificationError(f"project {project_id!r} was deleted while it was created; retry")
    if record.is_being_deleted:
        raise ConcurrentModificationError(f"project {project_id!r} is being deleted; create it once its delete has finished")
    judge_claim(record, claim)
    if claim is Claim.ADOPT and record.managed_by != GIT:
        adopted = await set_manager(session, project_id, manager=GIT)
        if adopted is None:
            raise ConcurrentModificationError(f"project {project_id!r} was deleted while it was adopted; retry")
        record = adopted
    return record, row is not None


def judge_claim(stands: ProjectRecord, claim: Claim | None) -> None:
    """Refuse a create whose ``claim`` the project that ``stands`` does not admit, before anything of it is written.

    Raises:
        NotDeclaredByGitError: ``claim`` declares without adopting, and git does not declare the project.
        PermissionDeniedError: No ``claim``, and git declares the project.
    """
    if claim is None and stands.managed_by == GIT:
        raise declared_in_git(f"project:{stands.id}")
    if claim is Claim.DECLARE and stands.managed_by != GIT:
        raise NotDeclaredByGitError(
            f"project {stands.id!r} exists and git does not declare it; nothing was changed. Declare it with `adopt: true` to take it over as it stands"
        )


async def set_protection(session: AsyncSession, project_id: str, *, change: ProtectionChange, judged: ProjectRecord | None = None) -> ProjectRecord | None:
    """Apply ``change`` to the project's deletion protection; the project as written, or ``None`` when it does not stand.

    With ``judged``, the record its caller was admitted on, the write lands only while the same party owns the
    project's declaration.

    Raises:
        ConcurrentModificationError: The project's delete has started, or its declaration changed hands since ``judged``.
    """
    values = protection_values(change, protected=col(ProjectRow.protected), protected_by=col(ProjectRow.protected_by))
    return await _updated(session, project_id, values, judged=judged)


async def set_manager(session: AsyncSession, project_id: str, *, manager: str | None) -> ProjectRecord | None:
    """Record who owns the project's declaration ([[XC-213]]): ``git``, or its own doors for ``None``; the project as written,
    or ``None`` when it does not stand."""
    return await _updated(session, project_id, {"managed_by": manager})


async def release_undeclared(session: AsyncSession, declared: Collection[str]) -> list[str]:
    """Hand back to their own doors the projects git marked and no longer declares; their ids, sorted."""
    statement = update(ProjectRow).where(col(ProjectRow.managed_by).is_not(None), col(ProjectRow.id).not_in(list(declared))).values(managed_by=None)
    released = await session.exec(statement.returning(col(ProjectRow.id)))
    return sorted(released.scalars())


async def _updated(session: AsyncSession, project_id: str, values: dict[str, object], *, judged: ProjectRecord | None = None) -> ProjectRecord | None:
    """Write ``values`` on the project ``project_id``, only while ``judged``'s party still owns its declaration where
    one is given; the project as written, or ``None`` when it does not stand.

    Raises:
        ConcurrentModificationError: The project's delete has started; no change but its delete's lands until it has
            ended. Or its declaration changed hands since ``judged`` was read.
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
    raise ConcurrentModificationError(f"project {project_id!r} changed hands between git and its doors while it was changed; retry")


def _written(row: Mapping[str, Any]) -> ProjectRecord:
    """The project a write's RETURNING read back, as every reader reads it."""
    return project_record(ProjectRow.model_validate(dict(row)))


async def mark_deleting(session: AsyncSession, read: ProjectRecord, *, by: str, attempt: str) -> ProjectRecord | None:
    """Record that ``attempt``, started by ``by``, runs the delete of the project ``read`` names ([[LH-576]]), keeping the
    starter of a delete already started; the project as written, or ``None`` when its row is no longer the one the delete
    read and judged (gone, made again since, protected, or declared in git since) or another attempt runs its delete within
    the lease (``delete_runs.LEASE``, on the database's clock). The update waits for every warehouse create and every grant
    holding the project (:func:`hold_project`, :func:`hold_while_granted`)."""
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
    """Whether ``attempt`` still runs the delete of ``project_id`` (no other took it over, and no end ended it), renewing its
    lease from now where it does; the row stays locked until the transaction ends."""
    renewed = await session.exec(
        update(ProjectRow)
        .where(col(ProjectRow.id) == project_id, col(ProjectRow.deleting_attempt) == attempt)
        .values(deleting_since=func.clock_timestamp())
        .returning(col(ProjectRow.id))
    )
    return renewed.first() is not None


async def stop_running_its_delete(session: AsyncSession, project_id: str, attempt: str) -> None:
    """Leave the delete of ``project_id`` started and run by no attempt, where ``attempt`` runs it, so its re-issue takes it
    at once."""
    await session.exec(
        update(ProjectRow)
        .where(col(ProjectRow.id) == project_id, col(ProjectRow.deleting_attempt) == attempt)
        .values(deleting_attempt=None, deleting_since=None)
    )


async def delete_project(session: AsyncSession, project_id: str, attempt: str) -> bool:
    """Delete the project's row whose delete ``attempt`` runs; whether it did. The database refuses it while a warehouse
    names the project."""
    deleted = await session.exec(
        delete(ProjectRow).where(col(ProjectRow.id) == project_id, col(ProjectRow.deleting_attempt) == attempt).returning(col(ProjectRow.id))
    )
    return deleted.first() is not None


async def hold_while_granted(session: AsyncSession, project_id: str) -> datetime | None:
    """Hold the row of the project ``project_id`` until the transaction ends, so no delete marks it meanwhile; when the
    project it holds was made, or ``None`` when it does not stand with no delete started."""
    held = await hold_project(session, project_id)
    return None if held is None else held.created_at


async def standing_since(session: AsyncSession, project_id: str) -> datetime | None:
    """When the project ``project_id`` was made, while it stands with no delete started, or ``None``."""
    record = await get_project(session, project_id)
    return None if record is None else record.created_at


async def stands(session: AsyncSession, project_id: str) -> bool:
    """Whether the project's row stands, a delete it names included."""
    return await get_project_record(session, project_id) is not None


def listing_key(record: ProjectRecord) -> ListingKey:
    """Where ``record`` sorts in the project listing."""
    return ListingKey(created_at=record.created_at, id=record.id)


async def project_page(session: AsyncSession, *, after: ListingKey | None, limit: int) -> list[ProjectRecord]:
    """Up to ``limit`` projects that stand and are not being deleted, after ``after`` in their listing's order (creation
    time, then id)."""
    statement = select(ProjectRow).where(col(ProjectRow.deleting_by).is_(None))
    if after is not None:
        statement = statement.where(tuple_(col(ProjectRow.created_at), col(ProjectRow.id)) > tuple_(after.created_at, after.id))
    rows = await session.exec(statement.order_by(col(ProjectRow.created_at), col(ProjectRow.id)).limit(limit))
    return [project_record(row) for row in rows]
