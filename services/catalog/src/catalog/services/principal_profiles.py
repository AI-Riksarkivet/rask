"""The name and email a principal's own token gave, so a granter can find a person by them.

A profile is written only from the caller's own verified token, never from a request body, so nobody can name someone else.
A claim with characters that could spoof another name is left out. Every read shows a departed principal without name and
email.
"""

from collections.abc import Collection
from datetime import timedelta
from typing import Final, Literal, cast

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

#: Keeps the profile lock's keys apart from the database's other lock keys.
_PROFILE_LOCK: Final = "rask.principal-profile:"
#: The shortest time between two writes of one profile, but for one that fills an empty field. The console calls `/me` on every page load.
SIGHTING_EVERY: Final = timedelta(minutes=15)
#: The longest display name kept, in characters.
NAME_MAX: Final = 256
#: The longest email kept: RFC 5321's 64-octet local part, the `@` and a 255-octet domain.
EMAIL_MAX: Final = 320
#: The longest text a search takes. OpenFGA's user is at most 512 bytes, so an exact key always fits.
MAX_SEARCH_LENGTH: Final = 512
#: The claims each field of a profile is read from. A token carries those its client's scopes asked for.
_GIVEN_BY: Final[frozendict[Literal["display_name", "email"], tuple[str, ...]]] = frozendict(
    {"display_name": ("name", "given_name", "family_name", "preferred_username"), "email": ("email",)}
)
_STORED: Final = frozendict({"display_name": col(PrincipalProfileRow.display_name), "email": col(PrincipalProfileRow.email)})


class SeenProfile(BaseModel):
    """What one verified token says of its principal.

    A field is `None` where the token's claim cannot be kept, which clears what an earlier token gave, and where the token
    carries no claim for it, which `unsaid` names and which clears nothing.
    """

    model_config = ConfigDict(frozen=True)

    principal: str
    display_name: str | None
    email: str | None
    kind: Literal["person", "machine"]
    unsaid: frozenset[Literal["display_name", "email"]] = frozenset()


class ProfileKey(BaseModel):
    """The profile a page of a search resumes after. Rank 0 is the key the search spelled exactly, 1 every other match."""

    model_config = ConfigDict(frozen=True)

    rank: Literal[0, 1]
    principal: str

    @field_validator("principal")
    @classmethod
    def _holds_no_nul(cls, value: str) -> str:
        return refuse_nul(value)


class FoundProfile(BaseModel):
    """A profile a search found."""

    model_config = ConfigDict(frozen=True)

    principal: str
    display_name: str | None
    email: str | None
    kind: Literal["person", "machine"]
    key: ProfileKey


def _kept(value: object, *, bound: int) -> str | None:
    """`value`, trimmed, if it is text of at most `bound` characters that is safe to display, else `None`."""
    if not isinstance(value, str) or not (text := value.strip()) or len(text) > bound or why_not_displayable(text) is not None:
        return None
    return text


def _display_name(claims: dict[str, object]) -> str | None:
    """A person's name: `name`, else `given_name` and `family_name` joined, else `preferred_username`."""
    if (name := _kept(claims.get("name"), bound=NAME_MAX)) is not None:
        return name
    given = [part for part in (_kept(claims.get("given_name"), bound=NAME_MAX), _kept(claims.get("family_name"), bound=NAME_MAX)) if part]
    if given and (joined := _kept(" ".join(given), bound=NAME_MAX)) is not None:
        return joined
    return _kept(claims.get("preferred_username"), bound=NAME_MAX)


def seen_in(token: Caller) -> SeenProfile:
    """The profile a verified caller's token gives its own principal. A machine has no name and no email."""
    if not isinstance(token, PersonPrincipal):
        return SeenProfile(principal=token.subject, display_name=None, email=None, kind="machine")
    claims = token.claims.model_dump()
    # Without `email_verified` the IdP did not check the address (OpenID Connect Core §5.1), and it could be another person's.
    email = _kept(claims.get("email"), bound=EMAIL_MAX) if claims.get("email_verified") is True else None
    unsaid = frozenset(field for field, given_by in _GIVEN_BY.items() if all(claims.get(claim) is None for claim in given_by))
    return SeenProfile(principal=token.subject, display_name=_display_name(claims), email=email, kind="person", unsaid=unsaid)


async def hold_principal(session: AsyncSession, principal: str) -> None:
    """Take `principal`'s profile lock, waiting for whoever holds it, and keep it until `session`'s transaction ends.

    A sighting and an offboarding both take it before they write. Without it, a sighting that started before the offboarding
    committed would see no deletion record and write the erased name and email back.
    """
    await hold_key(session, f"{_PROFILE_LOCK}{principal}")


async def record_sighting(session: AsyncSession, seen: SeenProfile) -> bool:
    """Write `seen` as its principal's profile, and say whether it was written.

    Within `SIGHTING_EVERY` of the last write, only a field that holds nothing is written. A field the token leaves unsaid
    keeps what is stored. An offboarded principal whose IdP still signs them in is written without name and email, so the
    erasure stands; `last_seen` still moves, to show an auditor the sign-in.
    """
    # A statement of its own, so the upsert's snapshot includes an offboarding that committed during the wait.
    await hold_principal(session, seen.principal)
    departed = exists().where(col(PrincipalRow.principal) == seen.principal)
    said = {
        "display_name": literal(seen.display_name, Text),
        "email": literal(seen.email, Text),
    } | {field: select(_STORED[field]).where(col(PrincipalProfileRow.principal) == seen.principal).scalar_subquery() for field in seen.unsaid}
    stmt = insert(PrincipalProfileRow).values(
        principal=seen.principal, kind=seen.kind, **{field: case((departed, null()), else_=value) for field, value in said.items()}
    )
    due = col(PrincipalProfileRow.last_seen) <= func.now() - literal(SIGHTING_EVERY)
    fills = [and_(stored.is_(None), stmt.excluded[field].is_not(None)) for field, stored in _STORED.items()]
    # An early write only fills. If it also changed or cleared a field, two clients taking turns could write on every request.
    fields = {field: case((due, stmt.excluded[field]), else_=func.coalesce(stored, stmt.excluded[field])) for field, stored in _STORED.items()}
    # `now()` is the transaction's start, which is before the stored time when a later sign-in wrote while this one waited.
    last_seen = func.greatest(col(PrincipalProfileRow.last_seen), func.now())
    written = await session.exec(
        stmt.on_conflict_do_update(
            index_elements=["principal"],
            set_=fields | {"kind": stmt.excluded.kind, "last_seen": last_seen},
            where=or_(due, *fills),
        ).returning(col(PrincipalProfileRow.principal))
    )
    return written.first() is not None


async def erase(session: AsyncSession, principal: str) -> None:
    """Null the name and email in `principal`'s profile. Its key, kind and times stay."""
    await session.exec(update(PrincipalProfileRow).where(col(PrincipalProfileRow.principal) == principal).values(display_name=None, email=None))


class ShownProfile(BaseModel):
    """The name and email a profile shows, both `None` for an offboarded principal."""

    model_config = ConfigDict(frozen=True)

    display_name: str | None
    email: str | None


async def shown_profiles(session: AsyncSession, principals: Collection[str]) -> dict[str, ShownProfile]:
    """The profiles of `principals` that have a name or an email to show, by principal. The others are left out."""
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
    ranked = case((col(PrincipalProfileRow.principal) == bindparam("exact", search, type_=Text), literal(0)), else_=literal(1))
    return cast("ColumnElement[int]", ranked)  # SQLAlchemy types every `case()` as `Case[Any]`


def _unless_departed(field: Mapped[str | None]) -> ColumnElement[str | None]:
    """`field` of a profile, or NULL for an offboarded principal, even where the row was not erased."""
    departed = exists().where(col(PrincipalRow.principal) == col(PrincipalProfileRow.principal))
    return cast("ColumnElement[str | None]", case((departed, null()), else_=field))  # SQLAlchemy types every `case()` as `Case[Any]`


def _holding(search: str) -> ColumnElement[bool]:
    """Whether a profile's key, name or email holds the searched text, in any case.

    The key is folded in the database's collation, since its own collation folds ASCII only.
    """
    wanted = func.lower(bindparam("search", search, type_=Text))
    fields = (
        col(PrincipalProfileRow.principal).collate("default"),
        _unless_departed(col(PrincipalProfileRow.display_name)),
        _unless_departed(col(PrincipalProfileRow.email)),
    )
    return or_(*(func.strpos(func.lower(field), wanted) > 0 for field in fields))


async def search_page(session: AsyncSession, search: str, *, after: ProfileKey | None, limit: int) -> list[FoundProfile]:
    """Up to `limit` profiles that hold the searched text, after `after`: an exact key first, then the rest by key.

    Each page scans the whole table, since no B-tree serves a substring.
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
