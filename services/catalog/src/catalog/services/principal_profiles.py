"""A principal's profile, a row of ``rask.principal_profiles``: what its own verified token said of it, so a granter finds
a person by a name or an email rather than an opaque key (revision 0035).

Zero trust: a profile is written from the caller's own verified token alone (:func:`seen_in`), at the one door the
console calls at boot (``GET /management/v1/me``), and never from a body or another principal's word, so nobody can
name someone else. Its ``kind`` is the principal's own (``Principal.is_machine``), never a claim. A machine's token
carries no display claim, so its profile is its key and kind.

The name is the token's ``name``, else its ``given_name`` and ``family_name`` joined, else its ``preferred_username``;
the email its ``email`` where ``email_verified`` is true (OpenID Connect Core §5.1). A claim is kept only while it is text every reader can be shown as written
(`catalog.core.display_text`) and within its bound, and is otherwise left out: the IdP vouched for it, and the
directory shows nothing rather than a spoofing character.

A profile is written at most once a :data:`SIGHTING_EVERY` per principal, on the database's clock (:func:`record_sighting`):
the console calls ``/me`` at every page load, and a write each time would hold a row lock and leave a dead tuple per
call for a ``last_seen`` nobody reads to the second. Fifteen minutes is the granularity ``last_seen`` is useful at, and the
longest a name changed at the IdP takes to reach the directory.

Two doors read a profile: the search a granter finds a principal by (:func:`search_page`) and the names behind keys a
caller already holds (:func:`shown_profiles`); both read a departed principal's name and email as none.
"""

from collections.abc import Collection
from datetime import timedelta
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import Text, and_, bindparam, case, exists, func, literal, null, or_, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Mapped
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.display_text import why_not_displayable
from catalog.core.pagination import refuse_nul
from catalog.core.rows import PrincipalProfileRow, PrincipalRow
from catalog.services.row_locks import hold_key
from lakehouse.governed.admission import Caller
from lakehouse.governed.idp_identity import PersonPrincipal


__all__ = [
    "EMAIL_MAX",
    "MAX_SEARCH_LENGTH",
    "NAME_MAX",
    "SIGHTING_EVERY",
    "FoundProfile",
    "ProfileKey",
    "SeenProfile",
    "ShownProfile",
    "erase",
    "hold_principal",
    "record_sighting",
    "search_page",
    "seen_in",
    "shown_profiles",
]

#: Separates the keys of a principal's profile lock from every other key the catalog's database is asked for
#: (`row_locks.hold_key`); the value is the lock's name on the database.
_PROFILE_LOCK: Final = "rask.principal-profile:"
#: How often a principal's profile is written at most.
SIGHTING_EVERY: Final = timedelta(minutes=15)
#: The longest display name kept.
NAME_MAX: Final = 256
#: The longest email kept: RFC 5321's 64-octet local part, the `@` and a 255-octet domain.
EMAIL_MAX: Final = 320
#: The longest text a search matches: a principal key's own ceiling, OpenFGA's 512-byte user (`Principal`), so an
#: exact key always fits.
MAX_SEARCH_LENGTH: Final = 512


class SeenProfile(BaseModel):
    """What one verified token says of its principal."""

    model_config = ConfigDict(frozen=True)

    principal: str
    display_name: str | None
    email: str | None
    kind: Literal["person", "machine"]


class ProfileKey(BaseModel):
    """Where a page of found profiles resumes: after ``principal`` in its ``rank`` (0 for the key the search spelled
    exactly, 1 for every other match)."""

    model_config = ConfigDict(frozen=True)

    rank: Literal[0, 1]
    principal: str

    @field_validator("principal")
    @classmethod
    def _holds_no_nul(cls, value: str) -> str:
        return refuse_nul(value)


class FoundProfile(BaseModel):
    """A profile a search found, and the key a page after it resumes from."""

    model_config = ConfigDict(frozen=True)

    principal: str
    display_name: str | None
    email: str | None
    kind: Literal["person", "machine"]
    key: ProfileKey


def _kept(value: object, *, bound: int) -> str | None:
    """``value`` when it is text within ``bound`` characters that can be shown as written, else ``None``."""
    if not isinstance(value, str) or not (text := value.strip()) or len(text) > bound or why_not_displayable(text) is not None:
        return None
    return text


def _display_name(claims: dict[str, object]) -> str | None:
    """The name a token gives its person: ``name``, then ``given_name`` and ``family_name``, then ``preferred_username``."""
    if (name := _kept(claims.get("name"), bound=NAME_MAX)) is not None:
        return name
    given = [part for part in (_kept(claims.get("given_name"), bound=NAME_MAX), _kept(claims.get("family_name"), bound=NAME_MAX)) if part]
    if given and (joined := _kept(" ".join(given), bound=NAME_MAX)) is not None:
        return joined
    return _kept(claims.get("preferred_username"), bound=NAME_MAX)


def seen_in(token: Caller) -> SeenProfile:
    """The profile ``token``, a verified caller, gives its own principal: a person's display claims, a machine's none."""
    if not isinstance(token, PersonPrincipal):
        return SeenProfile(principal=token.subject, display_name=None, email=None, kind="machine")
    claims = token.claims.model_dump()
    # OpenID Connect Core §5.1: `email_verified` false or absent says the IdP did not check the address, so it names
    # nobody a granter may trust it names.
    email = _kept(claims.get("email"), bound=EMAIL_MAX) if claims.get("email_verified") is True else None
    return SeenProfile(principal=token.subject, display_name=_display_name(claims), email=email, kind="person")


async def hold_principal(session: AsyncSession, principal: str) -> None:
    """Hold ``principal``'s profile lock until ``session``'s transaction ends, waiting for a transaction that holds it.

    A sighting and an offboarding of one principal take it before either writes, so they are ordered: a statement's
    snapshot under READ COMMITTED is taken when it starts, and without the lock a sighting whose upsert started before an
    offboarding committed reads no deletion record and writes the name and email back over the erasure.
    """
    await hold_key(session, f"{_PROFILE_LOCK}{principal}")


async def record_sighting(session: AsyncSession, seen: SeenProfile) -> bool:
    """Write ``seen`` as its principal's profile, unless it was written less than :data:`SIGHTING_EVERY` ago; whether it was
    written.

    One statement: a new principal's row is inserted, and a standing one moved on only past the interval, judged on the
    database's clock under the row's lock, so two replicas answering one principal at once write it once.

    A principal the estate admin offboarded (its row of ``rask.principals``) is written with no name and no email, in the
    same statement, so a departed person whose IdP still signs them in is not found by them again: its offboarding
    erased them (:func:`erase`), and nothing writes them back. Its key, kind and ``last_seen`` are still written, since
    a departed principal still signing in is what an auditor reads the profile for. The principal's lock is taken first,
    in a statement of its own (:func:`hold_principal`), so the upsert's snapshot follows any offboarding that committed
    while it waited.
    """
    await hold_principal(session, seen.principal)
    departed = exists().where(col(PrincipalRow.principal) == seen.principal)
    stmt = insert(PrincipalProfileRow).values(
        principal=seen.principal,
        display_name=case((departed, null()), else_=literal(seen.display_name, Text)),
        email=case((departed, null()), else_=literal(seen.email, Text)),
        kind=seen.kind,
    )
    written = await session.exec(
        stmt.on_conflict_do_update(
            index_elements=["principal"],
            set_={"display_name": stmt.excluded.display_name, "email": stmt.excluded.email, "kind": stmt.excluded.kind, "last_seen": func.now()},
            where=col(PrincipalProfileRow.last_seen) <= func.now() - literal(SIGHTING_EVERY),
        ).returning(col(PrincipalProfileRow.principal))
    )
    return written.first() is not None


async def erase(session: AsyncSession, principal: str) -> None:
    """Null the name and the email ``principal``'s profile holds, in its offboarding's transaction; its key, kind and when
    it was seen stay, as the record of who held a profile."""
    await session.exec(update(PrincipalProfileRow).where(col(PrincipalProfileRow.principal) == principal).values(display_name=None, email=None))


class ShownProfile(BaseModel):
    """What a principal's profile shows of it: the name and email its own token gave, each ``None`` for a principal
    holding a deletion record."""

    model_config = ConfigDict(frozen=True)

    display_name: str | None
    email: str | None


async def shown_profiles(session: AsyncSession, principals: Collection[str]) -> dict[str, ShownProfile]:
    """The profile of each of ``principals`` that holds a name or an email to show, by principal; a principal with no
    profile, a machine's, and a departed principal's (read as :func:`search_page` reads it) are left out."""
    if not principals:
        return {}
    name, email = _unless_departed(col(PrincipalProfileRow.display_name)), _unless_departed(col(PrincipalProfileRow.email))
    found = await session.exec(select(col(PrincipalProfileRow.principal), name, email).where(col(PrincipalProfileRow.principal).in_(sorted(set(principals)))))
    return {
        principal: ShownProfile(display_name=shown_name, email=shown_email)
        for principal, shown_name, shown_email in found.all()
        if shown_name is not None or shown_email is not None
    }


def _rank(search: str) -> ColumnElement[int]:
    return case((col(PrincipalProfileRow.principal) == bindparam("exact", search, type_=Text), literal(0)), else_=literal(1))


def _unless_departed(field: Mapped[str | None]) -> ColumnElement[str | None]:
    """``field`` of a profile, read as none for a principal holding a deletion record, whatever the row holds: a release
    that offboarded without erasing the profile, or a write the offboarding raced, leaves nothing a search can find."""
    departed = exists().where(col(PrincipalRow.principal) == col(PrincipalProfileRow.principal))
    return case((departed, null()), else_=field)


def _holding(search: str) -> ColumnElement[bool]:
    """A profile whose key, name or email holds the text searched, whatever its case, folded in the database's own collation as
    the people who write names read case (the key compares by code point, whose ``lower`` folds ASCII alone)."""
    wanted = func.lower(bindparam("search", search, type_=Text))
    fields = (
        col(PrincipalProfileRow.principal).collate("default"),
        _unless_departed(col(PrincipalProfileRow.display_name)),
        _unless_departed(col(PrincipalProfileRow.email)),
    )
    return or_(*(func.strpos(func.lower(field), wanted) > 0 for field in fields))


async def search_page(session: AsyncSession, search: str, *, after: ProfileKey | None, limit: int) -> list[FoundProfile]:
    """Up to ``limit`` profiles holding the text searched after ``after``: the one whose key the text spells exactly first, then
    the rest in the order of their keys.

    One statement over the whole table, which a sequential scan reads: no B-tree serves a substring, and the table is the
    estate's principals (revision 0035; measured there at 20,000 profiles: 267 buffers and under 4 ms a page).
    """
    rank = _rank(search)
    conditions = [_holding(search)]
    if after is not None:
        conditions.append(tuple_(rank, col(PrincipalProfileRow.principal)) > tuple_(literal(after.rank), literal(after.principal, Text)))
    name, email = _unless_departed(col(PrincipalProfileRow.display_name)), _unless_departed(col(PrincipalProfileRow.email))
    found = await session.exec(
        select(PrincipalProfileRow, name, email, rank).where(and_(*conditions)).order_by(rank, col(PrincipalProfileRow.principal)).limit(limit)
    )
    return [
        FoundProfile(
            principal=row.principal,
            display_name=shown_name,
            email=shown_email,
            kind=row.kind,
            key=ProfileKey.model_validate({"rank": ranked, "principal": row.principal}),
        )
        for row, shown_name, shown_email, ranked in found.all()
    ]
