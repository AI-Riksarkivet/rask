"""What git declares of the estate itself, and the record of the tuples written from it ([[XC-011]], ADR 0235 §3).

The chart renders the estate declaration into a file the catalog mounts: the people who administer the estate
(``auth.bootstrapAdmin``) and the roles the release's own services hold on its root, the rask operator's ``operator``
among them. The catalog converges the estate onto it (``catalog.api.declaration_converge``), so the operator cannot grant
itself authority and no hook holds an OpenFGA token. Tenants (projects, warehouses, roles and their grants) are not in
it: they are lakehouse resources the rask operator reconciles through the catalog's doors as the declaring identity.

A tuple written from the declaration is recorded as a row of ``rask.declared_grants`` before it is written, so the
tuple git stops declaring is revoked and a grant of the same shape that somebody made at a door, which no row names, is
never taken. The declaring identity's grants at the grant doors are recorded in the same table under their own source
(ADR 0235), and neither writer reads the other's rows.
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

#: Who wrote a recorded tuple: the catalog's converge of the declaration it reads, or the declaring identity at a door.
type Source = Literal["converge", "identity"]
CONVERGE: Final = "converge"
IDENTITY: Final = "identity"


class _Declared(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class GrantTuple(BaseModel):
    """One OpenFGA tuple the declaration asks for, or the record of one written from it."""

    model_config = ConfigDict(frozen=True)

    user: str
    relation: str
    object: str

    @property
    def client_tuple(self) -> fga_writes.ClientTuple:
        """This tuple as the OpenFGA client writes and deletes it."""
        return fga_writes.ClientTuple(user=self.user, relation=self.relation, object=self.object)


class DeclaredEstateRole(_Declared):
    """A machine role on the estate root, held by one of the release's own services."""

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
    """The estate's own grants: the people who administer it and the roles the release's services hold on its root.

    An administrator holds ``admin`` on the estate root and ``owner`` of the estate's own warehouse, the grant every
    other one in the estate starts from, so it is declared rather than written by anyone: changing it in git moves it.
    """

    admins: list[PrincipalKey] = Field(default_factory=list)
    roles: list[DeclaredEstateRole] = Field(default_factory=list)

    @model_validator(mode="after")
    def _people_administer(self) -> Self:
        if machines := sorted(admin for admin in self.admins if not is_person_subject(admin)):
            raise ValueError(f"{', '.join(machines)} administer nothing: the estate's administrator is a person, and a service holds a role")
        return self

    @property
    def names_declaring_identity(self) -> bool:
        """Whether an account holds ``operator`` on the estate root: the identity that declares the estate's tenants."""
        return any(role.relation == "operator" for role in self.roles)

    def tuples(self, *, root: str, estate_warehouse: str) -> set[GrantTuple]:
        """Every tuple the declaration asks for: each administrator's two and each role on the root.

        Args:
            root: The estate root's object (``RASK_FGA_ROOT_OBJECT``).
            estate_warehouse: The estate's own warehouse's object (``RASK_FGA_DEFAULT_WAREHOUSE_OBJECT``).
        """
        admins = {
            GrantTuple(user=fga_ids.user_object(admin), relation=relation, object=obj)
            for admin in self.admins
            for relation, obj in (("admin", root), ("owner", estate_warehouse))
        }
        return admins | {GrantTuple(user=fga_ids.user_object(role.principal), relation=role.relation, object=root) for role in self.roles}


class DeclarationUnreadableError(ValueError):
    """The mounted declaration is absent or is not one: nothing is converged from it, and nothing is released."""


def load(path: str) -> Declaration:
    """The declaration mounted at ``path``.

    Raises:
        DeclarationUnreadableError: The file cannot be read, is not JSON, or does not declare what a declaration may.
    """
    try:
        return Declaration.model_validate_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValidationError) as exc:
        raise DeclarationUnreadableError(f"the declaration at {path!r} cannot be read as one: {exc}") from exc


async def recorded_grants(session: AsyncSession) -> set[GrantTuple]:
    """The tuples the catalog's converge wrote from a declaration and has not revoked."""
    rows = await session.exec(select(DeclaredGrantRow).where(col(DeclaredGrantRow.source) == CONVERGE))
    return {GrantTuple(user=row.grantee, relation=row.relation, object=row.object) for row in rows}


async def record_grant(session: AsyncSession, grant: GrantTuple, *, source: Source) -> bool:
    """Record ``grant`` as ``source``'s, before its tuple is written, and say whether this call made the record; the
    other writer's record of the tuple, where one stands, is untouched."""
    row = insert(DeclaredGrantRow).values(object=grant.object, relation=grant.relation, grantee=grant.user, source=source)
    made = await session.exec(row.on_conflict_do_nothing().returning(col(DeclaredGrantRow.object)))
    return made.first() is not None


async def is_recorded(session: AsyncSession, grant: GrantTuple, *, source: Source) -> bool:
    """Whether ``grant`` is recorded as ``source``'s."""
    found = await session.exec(select(col(DeclaredGrantRow.object)).where(*_row_of(grant, source)))
    return found.first() is not None


async def identity_grants_on(session: AsyncSession, obj: str) -> set[tuple[str, str]]:
    """Each ``(user, relation)`` on ``obj`` the declaring identity granted and has not taken back."""
    rows = await session.exec(select(DeclaredGrantRow).where(col(DeclaredGrantRow.object) == obj, col(DeclaredGrantRow.source) == IDENTITY))
    return {(row.grantee, row.relation) for row in rows}


async def identity_grants_to(session: AsyncSession, grantee: str) -> list[GrantTuple]:
    """Each tuple naming ``grantee`` the declaring identity granted and has not taken back, ordered by object and
    relation."""
    rows = await session.exec(
        select(DeclaredGrantRow)
        .where(col(DeclaredGrantRow.grantee) == grantee, col(DeclaredGrantRow.source) == IDENTITY)
        .order_by(col(DeclaredGrantRow.object), col(DeclaredGrantRow.relation))
    )
    return [GrantTuple(user=row.grantee, relation=row.relation, object=row.object) for row in rows]


async def forget_grant(session: AsyncSession, grant: GrantTuple, *, source: Source) -> None:
    """Remove ``source``'s record of ``grant``, once its tuple is revoked; another writer's record of it stays."""
    await session.exec(delete(DeclaredGrantRow).where(*_row_of(grant, source)))


async def forget_grants_on(session: AsyncSession, obj: str) -> None:
    """Remove every record of a grant the declaring identity made on ``obj``, as ``obj`` ends: an object made again
    under its id is another one, and a rung handed out on it at a door is nobody's to take back by an old record."""
    await session.exec(delete(DeclaredGrantRow).where(col(DeclaredGrantRow.object) == obj, col(DeclaredGrantRow.source) == IDENTITY))


async def forget_identity_grants(session: AsyncSession) -> None:
    """Remove every record of a grant the declaring identity made, once git names no declaring identity: nothing would
    take one back, so each rung it handed out is the doors' from then on, as a released object's are."""
    await session.exec(delete(DeclaredGrantRow).where(col(DeclaredGrantRow.source) == IDENTITY))


def _row_of(grant: GrantTuple, source: Source) -> tuple[ColumnElement[bool], ...]:
    return (
        col(DeclaredGrantRow.object) == grant.object,
        col(DeclaredGrantRow.relation) == grant.relation,
        col(DeclaredGrantRow.grantee) == grant.user,
        col(DeclaredGrantRow.source) == source,
    )
