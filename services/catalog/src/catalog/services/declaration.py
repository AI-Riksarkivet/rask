"""The estate's own grants, declared in git and mounted as a file, and the record of the tuples written from declarations.

A tuple is recorded in `rask.declared_grants` before it is written, so that only recorded tuples are revoked when git stops
declaring them, and never a grant somebody made at a door. Two writers record there, the catalog's converge of this file
and the declaring identity, and each keeps to the rows of its own source.
"""

import logging
from pathlib import Path
from typing import Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import ColumnElement
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, delete, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import DeclaredGrantRow
from lakehouse.governed import fga_ids, fga_model, fga_writes
from lakehouse.governed.principal import PrincipalKey
from lakehouse.governed.subjects import is_person_subject


log = logging.getLogger(__name__)

#: Who recorded a tuple: the catalog's converge of the mounted declaration, or the declaring identity at a grant door.
type Source = Literal["converge", "identity"]
CONVERGE: Final = "converge"
IDENTITY: Final = "identity"

#: The role the declaring identity holds on the estate root. Only the mounted declaration may grant it (ADR 0235).
DECLARING_ROLE: Final = "operator"


class _Declared(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class GrantTuple(BaseModel):
    """One OpenFGA tuple that is declared or recorded."""

    model_config = ConfigDict(frozen=True)

    user: str
    relation: str
    object: str

    @property
    def client_tuple(self) -> fga_writes.ClientTuple:
        """This tuple as the OpenFGA client writes and deletes it."""
        return fga_writes.ClientTuple(user=self.user, relation=self.relation, object=self.object)


class DeclaredEstateRole(_Declared):
    """A machine role on the estate root, held by a service account. A person is refused."""

    relation: str
    principal: PrincipalKey

    @model_validator(mode="after")
    def _a_machine_role(self) -> Self:
        if self.relation not in fga_model.machine_relations("estate"):
            raise ValueError(f"{self.relation!r} is not a machine role on the estate root")
        if is_person_subject(self.principal):
            raise ValueError(f"{self.principal!r} is a person: a machine role names a service's own account")
        return self


class Declaration(_Declared):
    """The people who administer the estate and the roles services hold on its root. A service cannot be an administrator."""

    admins: list[PrincipalKey] = Field(default_factory=list)
    roles: list[DeclaredEstateRole] = Field(default_factory=list)

    @model_validator(mode="after")
    def _people_administer(self) -> Self:
        if machines := sorted(admin for admin in self.admins if not is_person_subject(admin)):
            raise ValueError(f"{', '.join(machines)} administer nothing: the estate's administrator is a person, and a service holds a role")
        return self

    @property
    def names_declaring_identity(self) -> bool:
        """Whether an account is declared to hold `operator` on the estate root."""
        return any(role.relation == DECLARING_ROLE for role in self.roles)

    def tuples(self, *, root: str, estate_warehouse: str) -> set[GrantTuple]:
        """Every tuple the declaration asks for.

        An administrator gets `admin` on the estate root and `owner` on the estate's own warehouse.

        Args:
            root: The estate root's OpenFGA object.
            estate_warehouse: The OpenFGA object of the estate's own warehouse.
        """
        admins = {
            GrantTuple(user=fga_ids.user_object(admin), relation=relation, object=obj)
            for admin in self.admins
            for relation, obj in (("admin", root), ("owner", estate_warehouse))
        }
        return admins | {GrantTuple(user=fga_ids.user_object(role.principal), relation=role.relation, object=root) for role in self.roles}


class DeclarationUnreadableError(ValueError):
    """The mounted declaration is absent or invalid. Write and revoke nothing on its account."""


def load(path: str) -> Declaration:
    """The declaration mounted at `path`.

    Raises:
        DeclarationUnreadableError: The file cannot be read, or is not a valid declaration.
    """
    try:
        return Declaration.model_validate_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValidationError) as exc:
        raise DeclarationUnreadableError(f"the declaration at {path!r} cannot be read as one: {exc}") from exc


async def recorded_grants(session: AsyncSession) -> set[GrantTuple]:
    """The tuples the catalog's converge recorded and has not forgotten."""
    rows = await session.exec(select(DeclaredGrantRow).where(col(DeclaredGrantRow.source) == CONVERGE))
    return {GrantTuple(user=row.grantee, relation=row.relation, object=row.object) for row in rows}


async def record_grant(session: AsyncSession, grant: GrantTuple, *, source: Source, written: bool) -> bool:
    """Record `grant` for `source`, and answer whether this call made or changed the record.

    Args:
        session: The transaction to record in.
        grant: The tuple.
        source: Whose record it is. The other source's record of the same tuple is left alone.
        written: `True` for a tuple `source` is about to write: record it before writing it. `False` for one it found
            already there, which never overwrites a record that says `True`.
    """
    row = insert(DeclaredGrantRow).values(object=grant.object, relation=grant.relation, grantee=grant.user, source=source, written=written)
    if written:
        settled = row.on_conflict_do_update(
            index_elements=[col(DeclaredGrantRow.object), col(DeclaredGrantRow.relation), col(DeclaredGrantRow.grantee), col(DeclaredGrantRow.source)],
            set_={"written": True},
            where=col(DeclaredGrantRow.written).is_(False),
        )
    else:
        settled = row.on_conflict_do_nothing()
    made = await session.exec(settled.returning(col(DeclaredGrantRow.object)))
    return made.first() is not None


async def is_recorded(session: AsyncSession, grant: GrantTuple, *, source: Source) -> bool:
    """Whether `source` has a record of `grant`."""
    found = await session.exec(select(col(DeclaredGrantRow.object)).where(*_row_of(grant, source)))
    return found.first() is not None


async def identity_wrote(session: AsyncSession, grant: GrantTuple) -> bool | None:
    """Whether the declaring identity wrote `grant` (`True`) or found it already there (`False`). `None` with no record."""
    found = await session.exec(select(col(DeclaredGrantRow.written)).where(*_row_of(grant, IDENTITY)))
    return found.first()


async def identity_grants_on(session: AsyncSession, obj: str) -> dict[tuple[str, str], bool]:
    """Each `(user, relation)` on `obj` the declaring identity has recorded, with whether it wrote the tuple."""
    rows = await session.exec(select(DeclaredGrantRow).where(col(DeclaredGrantRow.object) == obj, col(DeclaredGrantRow.source) == IDENTITY))
    return {(row.grantee, row.relation): row.written for row in rows}


async def identity_grants_to(session: AsyncSession, grantee: str) -> list[GrantTuple]:
    """Each tuple for `grantee` the declaring identity has recorded, ordered by object and relation."""
    rows = await session.exec(
        select(DeclaredGrantRow)
        .where(col(DeclaredGrantRow.grantee) == grantee, col(DeclaredGrantRow.source) == IDENTITY)
        .order_by(col(DeclaredGrantRow.object), col(DeclaredGrantRow.relation))
    )
    return [GrantTuple(user=row.grantee, relation=row.relation, object=row.object) for row in rows]


async def forget_grant(session: AsyncSession, grant: GrantTuple, *, source: Source) -> bool | None:
    """Remove `source`'s record of `grant`, and answer the `written` it held, or `None` when there was none.

    Call it after the tuple is revoked. A revoke that failed must leave the record, or nothing would try again.
    """
    gone = await session.exec(delete(DeclaredGrantRow).where(*_row_of(grant, source)).returning(col(DeclaredGrantRow.written)))
    written = gone.scalars().first()
    return None if written is None else bool(written)


async def forget_found_grant(session: AsyncSession, grant: GrantTuple) -> None:
    """Remove the declaring identity's record of a tuple it found already there. A record of one it wrote stays."""
    await session.exec(delete(DeclaredGrantRow).where(*_row_of(grant, IDENTITY), col(DeclaredGrantRow.written).is_(False)))


async def forget_grants_on(session: AsyncSession, obj: str) -> None:
    """Remove the declaring identity's records of grants on `obj`, which is ending.

    A new object may take the same id, and an old record must not cause a grant made on it to be revoked.
    """
    await session.exec(delete(DeclaredGrantRow).where(col(DeclaredGrantRow.object) == obj, col(DeclaredGrantRow.source) == IDENTITY))


async def forget_identity_grants(session: AsyncSession) -> None:
    """Remove every record of the declaring identity, once git declares none. The grants stay, for the doors to manage."""
    await session.exec(delete(DeclaredGrantRow).where(col(DeclaredGrantRow.source) == IDENTITY))


def _row_of(grant: GrantTuple, source: Source) -> tuple[ColumnElement[bool], ...]:
    return (
        col(DeclaredGrantRow.object) == grant.object,
        col(DeclaredGrantRow.relation) == grant.relation,
        col(DeclaredGrantRow.grantee) == grant.user,
        col(DeclaredGrantRow.source) == source,
    )
