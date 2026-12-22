"""The record that a principal was offboarded, by whom and when.

A principal otherwise exists only as the tuples that name it, so once they are revoked nothing else shows it was removed.
"""

from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import PrincipalRow
from catalog.schemas import PrincipalRecord
from catalog.services import principal_profiles
from lakehouse.governed.principal import Principal


async def read_record(session: AsyncSession, principal: str) -> PrincipalRecord | None:
    """The deletion record of `principal`, or `None` if it was never offboarded."""
    row = (await session.exec(select(PrincipalRow).where(col(PrincipalRow.principal) == principal))).first()
    return None if row is None else PrincipalRecord.model_validate(row.model_dump())


async def record_deletion(session: AsyncSession, principal: str, *, deleted_by: str) -> tuple[PrincipalRecord, bool]:
    """Record that `deleted_by` deleted `principal`, and erase the name and email in its profile.

    Answers the record and whether this call wrote it. A second call keeps the first record.
    """
    # The profile's lock first, so a concurrent sighting waits for this to commit and then reads the record.
    await principal_profiles.hold_principal(session, principal)
    await principal_profiles.erase(session, principal)
    kind = "service" if Principal.parse(principal).is_machine else "person"
    inserted = await session.exec(
        insert(PrincipalRow)
        .values(principal=principal, kind=kind, deleted_by=deleted_by)
        .on_conflict_do_nothing(index_elements=["principal"])
        .returning(col(PrincipalRow.principal), col(PrincipalRow.kind), col(PrincipalRow.deleted_at), col(PrincipalRow.deleted_by))
    )
    if (row := inserted.mappings().first()) is not None:
        return PrincipalRecord.model_validate(dict(row)), True
    standing = await read_record(session, principal)
    if standing is None:
        raise RuntimeError(f"the insert of {principal!r}'s record conflicted with a row the same transaction cannot read")
    return standing, False
