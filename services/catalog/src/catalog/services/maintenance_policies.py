"""The catalog's side of the maintenance policies (ADR 0230): the rows of ``rask.maintenance_policies`` it writes, and the
reads only its own doors make. What a policy is, and the read maintenance shares, is
`lakehouse.records.maintenance_policies`'s.

A set is one transaction that locks the row it merges onto, so of two sets of one object's policy the second merges onto
the first's, and a delete landing between a set's read and its write is waited out rather than undone. A first set
inserts the row; one that finds a concurrent first set inserted it first merges onto that one instead. The merged policy
is validated by the door's own model before it is written (``catalog.schemas.PolicyRequest``), so a malformed policy is
refused when it is set and never stored.
"""

from collections.abc import Callable, Mapping
from typing import Any, Final

from lance_namespace import ConcurrentModificationError, InternalError
from pydantic import ValidationError
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.schemas import PolicyRequest
from lakehouse.records.maintenance_policies import PolicyKind, PolicyRecord, PolicyRow, policy_record


_COLUMNS: Final = (
    col(PolicyRow.kind),
    col(PolicyRow.key),
    col(PolicyRow.name),
    col(PolicyRow.location),
    col(PolicyRow.buckets),
    col(PolicyRow.settings),
    col(PolicyRow.set_by),
    col(PolicyRow.set_at),
)
#: How many reads a set merges onto: the row it found, and the one a concurrent first set inserted first.
_SET_ROUNDS: Final = 2


def _of(row: Mapping[str, Any]) -> PolicyRecord:
    return policy_record(PolicyRow(**row))


def _row_values(record: PolicyRecord) -> dict[str, Any]:
    """The columns of ``record``'s row but its author and time, its settings as the door's own model admits them.

    Raises:
        InternalError: The policy is not one the door admits, which only a row written past the door can make: every other
            setting it holds was admitted by the door that set it.
    """
    try:
        settings = PolicyRequest.model_validate(record.model_extra or {}).model_dump(mode="json")
    except ValidationError as exc:
        raise InternalError(f"the {record.kind} policy {record.key} holds settings the policy door does not admit") from exc
    return {"kind": record.kind, "key": record.key, "name": record.id, "location": record.location, "buckets": list(record.buckets), "settings": settings}


async def read_policy(session: AsyncSession, kind: PolicyKind, key: str) -> PolicyRecord | None:
    """The ``kind`` policy kept under ``key`` (its object's uuid, a project's id), or ``None`` when none is set."""
    row = (await session.exec(select(PolicyRow).where(col(PolicyRow.kind) == kind, col(PolicyRow.key) == key))).first()
    return None if row is None else policy_record(row)


async def list_every_policy(session: AsyncSession) -> list[PolicyRecord]:
    """Every policy the estate holds."""
    return [policy_record(row) for row in await session.exec(select(PolicyRow))]


async def keep_policy(
    session: AsyncSession, kind: PolicyKind, *, key: str, compose: Callable[[PolicyRecord | None], PolicyRecord], actor: str | None
) -> PolicyRecord:
    """Write the policy ``compose`` makes of the one kept under ``key``, which this transaction holds locked, as set by
    ``actor``; the policy written. ``compose`` may run once per round, so it is a pure function of its argument.

    Raises:
        InternalError: The merged policy is not one the door admits (:func:`_row_values`).
        ConcurrentModificationError: The row kept changing between this set's reads.
    """
    for _ in range(_SET_ROUNDS):
        standing = (await session.exec(select(PolicyRow).where(col(PolicyRow.kind) == kind, col(PolicyRow.key) == key).with_for_update())).first()
        values = _row_values(compose(None if standing is None else policy_record(standing)))
        if standing is None:
            statement = insert(PolicyRow).values(**values, set_by=actor).on_conflict_do_nothing(index_elements=["kind", "key"]).returning(*_COLUMNS)
        else:
            changed = {name: value for name, value in values.items() if name not in {"kind", "key"}}
            statement = (
                update(PolicyRow)
                .where(col(PolicyRow.kind) == kind, col(PolicyRow.key) == key)
                .values(**changed, set_by=actor, set_at=func.now())
                .returning(*_COLUMNS)
            )
        if (row := (await session.exec(statement)).mappings().first()) is not None:
            return _of(row)
    raise ConcurrentModificationError(f"the {kind} policy {key} kept changing while it was set; set it again")


async def forget_policy(session: AsyncSession, kind: PolicyKind, key: str, *, set_by: str | None = None) -> bool:
    """Delete the ``kind`` policy kept under ``key``, only where ``set_by`` set it last when it is named; whether one was."""
    wanted = [col(PolicyRow.kind) == kind, col(PolicyRow.key) == key]
    if set_by is not None:
        wanted.append(col(PolicyRow.set_by) == set_by)
    deleted = await session.exec(delete(PolicyRow).where(*wanted).returning(col(PolicyRow.key)))
    return deleted.first() is not None
