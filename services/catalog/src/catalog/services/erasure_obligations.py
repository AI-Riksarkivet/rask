"""Erasure obligations: a subject's erasure the catalog accepted for one table, open until a verification finds it done.

The catalog does not erase anything itself, and nothing acts on a missed deadline (ADR 0163). The row is the record of the
request, so nothing deletes it, even when the table ends.

The predicate names the subject and is never stored. The row holds its SHA-256, so that a verification cannot pass with a
weaker predicate that matches nothing. A short identifier can be guessed from its digest, so the digest is wiped when the
obligation is released.

An obligation on a derived table names the one it follows (ADR 0178). Without that link, an obligation recorded there for
another subject would count for this one.
"""

import hashlib
import hmac
import re
import uuid
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Final, Literal

from lance_namespace import InvalidInputError, InvalidTableStateError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import tuple_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import ErasureObligationRow as Row
from catalog.services.erasure import OPEN_OUTCOMES, ErasureReport, PinRelease, SurfaceResult, shown
from lakehouse.governed import fga_ids


#: An obligation's id, the hex form of a uuid without hyphens.
_OBLIGATION_ID: Final = re.compile(r"[0-9a-f]{32}")

type ObligationState = Literal["open", "released"]


class ErasureObligationView(BaseModel):
    """An erasure obligation as a reader sees it. It leaves out the predicate's digest and the table's location."""

    obligation_id: str = Field(description="The obligation's id. Name it to verify the erasure.")
    table: str = Field(description="The table's current name.")
    table_uuid: str = Field(description="The uuid of the table to erase from. It stays the same when the table is renamed.")
    refs: dict[str, int] = Field(
        description=(
            "`main` and every branch the table had when the obligation was recorded, each with its version at that time. An index "
            "built after that version is not accepted as proof: drop the table's indexes, and rebuild them after the release."
        )
    )
    retain_days: int = Field(
        description=("How many days of version history to keep. A verification deletes older versions, except those a tag or a branch keeps.")
    )
    requested_by: str | None = Field(
        description="Who asked for the erasure, as `user:` and the percent-encoded principal key, the form their grants name them in."
    )
    requested_at: datetime = Field(description="When the obligation was recorded.")
    deadline: datetime = Field(description="When the erasure is due. It cannot be extended, and nothing happens when it passes.")
    follows: str | None = Field(
        description=(
            "The obligation this one follows, on a table that this table was derived from. That obligation stays open until every "
            "table derived from its table has an obligation that follows it, directly or through others."
        )
    )
    overdue: bool = Field(description="True while the obligation is open past its deadline.")
    state: ObligationState = Field(description="`open` until a verification finds the erasure done, then `released`.")
    verified_at: datetime | None = Field(description="When the last verification ran. Null before the first.")
    open_surfaces: list[SurfaceResult] = Field(
        description=(
            "What the last verification left open: work still to do, a step that failed, data that no rewrite reaches, or a derived "
            "table without an obligation that follows this one. Derived tables you may not see are counted and not named."
        )
    )
    released_at: datetime | None = Field(description="When a verification released the obligation. Null while it is open.")
    release: PinRelease | None = Field(description="The scheduled release of the branches and tags that still keep erased data readable.")
    late_derived: list[str] = Field(
        description=(
            "The uuid of each derived table that was found after the release and whose write was declared before it. Each needs an "
            "obligation of its own that names this one in `follows`. Tables you may not see are left out."
        )
    )


class ErasureObligation(BaseModel):
    """One obligation, as its row holds it."""

    model_config = ConfigDict(extra="forbid")

    obligation_id: str
    #: The table's name when the erasure was requested.
    table: str
    table_uuid: str
    #: The root of the table's dataset when the erasure was requested. A verification at another location is refused.
    location: str
    #: `None` once the obligation is released.
    predicate_digest: str | None
    retain_days: int
    #: The head version of `main` and each branch when the obligation was recorded.
    refs: dict[str, int]
    requested_by: str | None
    requested_at: datetime
    deadline: datetime
    #: The id of an obligation on a table that this one was derived from.
    follows: str | None = None
    state: ObligationState = "open"
    verified_at: datetime | None = None
    open_surfaces: list[SurfaceResult] = Field(default_factory=list)
    released_at: datetime | None = None
    release: PinRelease | None = None
    #: The uuids of the derived tables found after the release, in the order found.
    late_derived: list[str] = Field(default_factory=list)

    @property
    def object_id(self) -> str:
        """The OpenFGA object that holds the table's grants."""
        return fga_ids.table_object(self.table_uuid)

    def view(self, now: datetime, *, table: str, hidden: Collection[str]) -> ErasureObligationView:
        """The obligation as a reader sees it at `now`, with `table` as the table's name.

        `hidden` holds the uuids of the derived tables that the reader may not see.
        """
        return ErasureObligationView(
            obligation_id=self.obligation_id,
            table=table,
            table_uuid=self.table_uuid,
            refs=self.refs,
            retain_days=self.retain_days,
            requested_by=self.requested_by,
            requested_at=self.requested_at,
            deadline=self.deadline,
            follows=self.follows,
            overdue=self.state == "open" and now > self.deadline,
            state=self.state,
            verified_at=self.verified_at,
            open_surfaces=shown(self.open_surfaces, hidden=hidden),
            released_at=self.released_at,
            release=self.release,
            late_derived=[key for key in self.late_derived if key not in hidden],
        )


class ErasureVerification(BaseModel):
    """What one verification found, and the obligation as it stands after it."""

    obligation: ErasureObligationView
    report: ErasureReport


class ErasureObligations(BaseModel):
    """One page of the obligations a caller may maintain, the earliest deadline first."""

    obligations: list[ErasureObligationView]
    page_token: str | None = Field(default=None, description="Pass it back to read the next page. Null on the last page.")


def digest(predicate: str) -> str:
    """The SHA-256 of the exact text of `predicate`."""
    return hashlib.sha256(predicate.encode()).hexdigest()


def _id(obligation_id: str) -> uuid.UUID:
    """The row's key; raises `InvalidInputError` for a text that is not an obligation's id."""
    if not _OBLIGATION_ID.fullmatch(obligation_id):
        raise InvalidInputError(f"{obligation_id!r} is not an erasure obligation id")
    return uuid.UUID(obligation_id)


def _obligation(row: Row) -> ErasureObligation:
    return ErasureObligation(
        obligation_id=row.id.hex,
        table=row.table_name,
        table_uuid=str(row.table_uuid),
        location=row.location,
        predicate_digest=row.predicate_digest,
        retain_days=row.retain_days,
        refs=row.refs,
        requested_by=row.requested_by,
        requested_at=row.requested_at,
        deadline=row.deadline,
        follows=None if row.follows is None else row.follows.hex,
        state=row.state,
        verified_at=row.verified_at,
        open_surfaces=[SurfaceResult.model_validate(surface) for surface in row.open_surfaces],
        released_at=row.released_at,
        release=None if row.release is None else PinRelease.model_validate(row.release),
        late_derived=[str(key) for key in row.late_derived],
    )


async def record(session: AsyncSession, obligation: ErasureObligation) -> None:
    """Write `obligation` as open. Call `require_followable` first when it follows another."""
    session.add(
        Row(
            id=_id(obligation.obligation_id),
            table_uuid=uuid.UUID(obligation.table_uuid),
            table_name=obligation.table,
            location=obligation.location,
            predicate_digest=obligation.predicate_digest,
            retain_days=obligation.retain_days,
            refs=obligation.refs,
            requested_by=obligation.requested_by,
            requested_at=obligation.requested_at,
            deadline=obligation.deadline,
            follows=None if obligation.follows is None else _id(obligation.follows),
            state="open",
        )
    )
    await session.flush()


async def read(session: AsyncSession, obligation_id: str) -> ErasureObligation:
    """Read one obligation.

    Raises:
        InvalidInputError: `obligation_id` is not an obligation's id.
        InvalidTableStateError: No such obligation is recorded.
    """
    row = await session.get(Row, _id(obligation_id))
    if row is None:
        raise InvalidTableStateError(f"no erasure obligation {obligation_id} is recorded")
    return _obligation(row)


async def require_followable(session: AsyncSession, obligation_id: str) -> None:
    """Refuse to follow `obligation_id` unless such an obligation is recorded.

    Raises:
        InvalidInputError: `obligation_id` is not an obligation's id, or no such obligation is recorded.
    """
    found = await session.exec(select(Row.id).where(col(Row.id) == _id(obligation_id)))
    if found.first() is None:
        raise InvalidInputError(f"follows names no erasure obligation: no erasure obligation {obligation_id} is recorded")


class ListingKey(BaseModel):
    """The last obligation of a page, for the next page to start after."""

    model_config = ConfigDict(frozen=True)

    deadline: datetime
    id: uuid.UUID

    @classmethod
    def of(cls, obligation: ErasureObligation) -> ListingKey:
        """The key of `obligation`."""
        return cls(deadline=obligation.deadline, id=uuid.UUID(obligation.obligation_id))


async def page(session: AsyncSession, *, after: ListingKey | None, size: int) -> list[ErasureObligation]:
    """At most `size` obligations past `after`, the earliest deadline first."""
    found = select(Row).order_by(col(Row.deadline), col(Row.id)).limit(size)
    if after is not None:
        found = found.where(tuple_(col(Row.deadline), col(Row.id)) > tuple_(after.deadline, after.id))
    return [_obligation(row) for row in (await session.exec(found)).all()]


async def followed_tables(session: AsyncSession, source: str) -> set[str]:
    """The uuids of the tables with an obligation, open or released, that follows `source` directly or through others.

    `UNION` keeps each obligation once, so the recursion ends even on a cycle.
    """
    following = select(Row.id, Row.table_uuid).where(col(Row.follows) == _id(source)).cte("following", recursive=True)
    deeper = select(Row.id, Row.table_uuid).join(following, col(Row.follows) == following.c.id)
    chain = following.union(deeper)
    found = await session.exec(select(chain.c.table_uuid).distinct())
    return {str(table_uuid) for table_uuid in found.all()}


async def released(session: AsyncSession) -> list[ErasureObligation]:
    """Every released obligation, the earliest release first."""
    found = await session.exec(select(Row).where(col(Row.state) == "released").order_by(col(Row.released_at), col(Row.id)))
    return [_obligation(row) for row in found.all()]


async def list_late_derived(session: AsyncSession, obligation_id: str, *, late: Sequence[str]) -> list[str]:
    """Add the tables `late`, by uuid, to a released obligation, and answer those it did not hold already.

    Raises:
        InvalidTableStateError: No such obligation is recorded, or it is not released.
    """
    row = await _locked(session, obligation_id)
    if row.state != "released":
        raise InvalidTableStateError(f"erasure obligation {obligation_id} is open; a late derived table is listed on a released one")
    listed = {str(key) for key in row.late_derived}
    added = list(dict.fromkeys(key for key in late if key not in listed))
    if added:
        row.late_derived = [*row.late_derived, *(uuid.UUID(key) for key in added)]
        session.add(row)
        await session.flush()
    return added


def require_verifiable(obligation: ErasureObligation, *, table_uuid: str, location: str, predicate: str) -> None:
    """Refuse a verification that does not match the obligation.

    Raises:
        InvalidTableStateError: The obligation is on another table or location, or it is already released.
        InvalidInputError: `predicate` is not the one the obligation was recorded with.
    """
    if obligation.table_uuid != table_uuid or obligation.location != location:
        raise InvalidTableStateError(f"this table holds no erasure obligation {obligation.obligation_id}")
    if obligation.state == "released" or obligation.predicate_digest is None:
        raise InvalidTableStateError(f"erasure obligation {obligation.obligation_id} was released at {obligation.released_at}")
    if not hmac.compare_digest(digest(predicate), obligation.predicate_digest):
        raise InvalidInputError(f"the predicate is not the one erasure obligation {obligation.obligation_id} was recorded with")


class Settled(BaseModel):
    """An obligation after a verification."""

    obligation: ErasureObligation
    #: Whether this verification released it, and no earlier one.
    released_here: bool


async def settle(session: AsyncSession, obligation_id: str, *, report: ErasureReport, now: datetime) -> Settled:
    """Record the result of a verification, and release the obligation when `report` found the erasure done.

    A release wipes the digest. A released obligation is left as it is whatever `report` says, and the row is locked, so of
    two verifications at once only one releases it.

    Raises:
        InvalidTableStateError: No such obligation is recorded.
    """
    row = await _locked(session, obligation_id)
    if row.state == "released":
        return Settled(obligation=_obligation(row), released_here=False)
    row.verified_at = now
    if report.settled:
        row.state, row.predicate_digest, row.released_at, row.open_surfaces = "released", None, now, []
        row.release = None if report.release is None else report.release.model_dump(mode="json")
    else:
        row.open_surfaces = [surface.model_dump(mode="json") for surface in report.surfaces if surface.outcome in OPEN_OUTCOMES]
    session.add(row)
    await session.flush()
    return Settled(obligation=_obligation(row), released_here=report.settled)


async def _locked(session: AsyncSession, obligation_id: str) -> Row:
    found = await session.exec(select(Row).where(col(Row.id) == _id(obligation_id)).with_for_update())
    row = found.first()
    if row is None:
        raise InvalidTableStateError(f"no erasure obligation {obligation_id} is recorded")
    return row
