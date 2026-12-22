"""Writes and deletes the maintenance policies, the rows of `rask.maintenance_policies`.

Setting a policy locks the row it merges onto, so that of two changes at once the second merges onto the first.
"""

from collections.abc import Callable, Collection, Mapping
from typing import Any, Final

from lance_namespace import ConcurrentModificationError, InternalError
from pydantic import ValidationError
from sqlalchemy import Text, and_, any_, func, literal, or_
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.schemas import PolicyRequest
from lakehouse.naming import CATALOG_DELIMITER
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
#: The second round merges onto the row that another request inserted after the first round found none.
_SET_ROUNDS: Final = 2


def _of(row: Mapping[str, Any]) -> PolicyRecord:
    return policy_record(PolicyRow(**row))


def _row_values(record: PolicyRecord) -> dict[str, Any]:
    """The columns of `record`'s row except its author and time.

    Raises:
        InternalError: The request model refuses the settings, so the stored row was not written through the door.
    """
    try:
        settings = PolicyRequest.model_validate(record.model_extra or {}).model_dump(mode="json")
    except ValidationError as exc:
        raise InternalError(f"the {record.kind} policy {record.key} holds settings the policy door does not admit") from exc
    return {"kind": record.kind, "key": record.key, "name": record.id, "location": record.location, "buckets": list(record.buckets), "settings": settings}


async def read_policy(session: AsyncSession, kind: PolicyKind, key: str) -> PolicyRecord | None:
    """The policy kept under `key`, an object's uuid or a project's id, or `None` when none is set."""
    row = (await session.exec(select(PolicyRow).where(col(PolicyRow.kind) == kind, col(PolicyRow.key) == key))).first()
    return None if row is None else policy_record(row)


async def policies_of_project(session: AsyncSession, project: str, *, warehouse_ids: Collection[str]) -> list[PolicyRecord]:
    """The policy of `project` itself, and those of the tables and namespaces in its warehouses `warehouse_ids`.

    A project's policy is matched by its id, because the buckets it names may belong to another project. A table's or
    namespace's is matched by the first part of its name when the policy was set, which a rename never changes.
    """
    warehouse_of = func.split_part(col(PolicyRow.name), CATALOG_DELIMITER, 1)
    beneath = and_(col(PolicyRow.kind) != "project", warehouse_of == any_(literal(list(warehouse_ids), ARRAY(Text))))
    rows = await session.exec(select(PolicyRow).where(or_(and_(col(PolicyRow.kind) == "project", col(PolicyRow.key) == project), beneath)))
    return [policy_record(row) for row in rows]


async def keep_policy(
    session: AsyncSession, kind: PolicyKind, *, key: str, compose: Callable[[PolicyRecord | None], PolicyRecord], actor: str | None
) -> tuple[PolicyRecord, bool]:
    """Write the policy that `compose` makes of the one kept under `key`, and answer it and whether it changed anything.

    `compose` gets `None` when no policy is set. It may run twice, so it must have no side effects. A policy that equals
    the one kept is not written, so the row keeps naming who set it and when.

    Raises:
        InternalError: The merged policy holds settings the request model refuses.
        ConcurrentModificationError: The row kept changing between the reads.
    """
    for _ in range(_SET_ROUNDS):
        standing = (await session.exec(select(PolicyRow).where(col(PolicyRow.kind) == kind, col(PolicyRow.key) == key).with_for_update())).first()
        values = _row_values(compose(None if standing is None else policy_record(standing)))
        if standing is not None and all(getattr(standing, name) == values[name] for name in ("location", "buckets", "settings")):
            return policy_record(standing).model_copy(update={"id": values["name"]}), False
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
            return _of(row), True
    raise ConcurrentModificationError(f"the {kind} policy {key} kept changing while it was set; set it again")


async def forget_policy(session: AsyncSession, kind: PolicyKind, key: str, *, set_by: str | None = None) -> bool:
    """Delete the policy kept under `key`, and answer whether there was one. With `set_by`, only if that actor set it last."""
    wanted = [col(PolicyRow.kind) == kind, col(PolicyRow.key) == key]
    if set_by is not None:
        wanted.append(col(PolicyRow.set_by) == set_by)
    deleted = await session.exec(delete(PolicyRow).where(*wanted).returning(col(PolicyRow.key)))
    return deleted.first() is not None
