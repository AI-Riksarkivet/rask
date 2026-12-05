"""An erasure obligation: a subject's erasure the catalog accepted for one table and holds open until it has verified it.

[[LH-493]], ADR 0163. The erasure door records the obligation and answers. A bring-your-own job holding `writer` and
`maintainer` rewrites on its own compute, each commit judged at `version/create`. The verification door judges what the
job left (`erasure.verify`) and releases the obligation only when every head is clean and nothing but a scheduled pin
release keeps a residual. The catalog never does the job's work and never retries it: a missed deadline is visible on
the obligation, and nothing acts on it.

**ONE ROW PER OBLIGATION** (``rask.erasure_obligations``, ADR 0230 §1), kept past its table's end as the record of a
request: nothing deletes it. A verification settles it under a row lock (:func:`settle`), so two verifications of one
obligation cannot lose each other's write, and a released obligation never goes back to open. The release it schedules
is written in the same transaction (:mod:`catalog.services.erasure_release`).

**AN OBLIGATION ON A DERIVED TABLE NAMES THE ONE IT FOLLOWS** ([[LH-332]], ADR 0178). A verification holds its obligation
open until every table the catalog's provenance records as derived from its table holds an obligation following it, open or
released, directly or through a chain (:func:`followed_tables`, a walk down the ``follows`` key). The link is the
obligation's own ``follows``, never an obligation recorded on the derived table later, because one recorded there for
another subject would release this one with its subject forgotten in that table.

**THE PREDICATE IS NEVER STORED, ONLY ITS DIGEST, AND THE DIGEST GOES AT RELEASE.** The predicate names the subject
([[LH-281]]). The row keeps the SHA-256 of its exact text so that a verification is held to the predicate the
requester asked to erase: a job presenting a weaker one, say one nothing matches, would otherwise verify clean and
release the obligation while the subject stays. A digest of a short identifier can be confirmed by guessing, so it binds
rather than hides; while the obligation is open the table itself still holds what it would confirm, and the digest is
wiped when the obligation is released.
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


#: An obligation id as the door mints it (`uuid4().hex`): one spelling for each obligation's key.
_OBLIGATION_ID: Final = re.compile(r"[0-9a-f]{32}")

type ObligationState = Literal["open", "released"]


class ErasureObligationView(BaseModel):
    """An erasure obligation as the doors show it: its predicate's digest and its storage location stay on the record."""

    obligation_id: str = Field(description="The obligation's id, which the verification door names.")
    table: str = Field(description="The table's name now, or the name the obligation kept when the table is gone.")
    table_uuid: str = Field(description="The uuid of the table the erasure was asked of (ADR 0173 §11): a rename keeps it.")
    refs: dict[str, int] = Field(
        description=(
            "`main` and every branch the table listed when the obligation was recorded, each with its head version then: an index "
            "segment committed after it is never taken as proof, so the job drops its indexes and rebuilds them after the release."
        )
    )
    retain_days: int = Field(description="The version history the requester keeps, in days: each verification reclaims everything older.")
    requested_by: str | None = Field(
        description="Who asked for the erasure: the OpenFGA user their token proved, as every grant naming them holds it (`user:` and the "
        "principal key, percent-encoded)."
    )
    requested_at: datetime = Field(description="When the obligation was recorded.")
    deadline: datetime = Field(description="When the erasure is due. Nothing extends it, and nothing acts on it when it passes.")
    follows: str | None = Field(
        description=(
            "The erasure obligation, on a table this one was derived from, that this one follows: that obligation stays open until "
            "every table derived from its table holds one following it, directly or through a chain."
        )
    )
    overdue: bool = Field(description="True while the obligation is open past its deadline.")
    state: ObligationState = Field(description="`open` until a verification settles it, then `released`.")
    verified_at: datetime | None = Field(description="When the last verification ran; null before the first.")
    open_surfaces: list[SurfaceResult] = Field(
        description=(
            "Every surface the last verification left open: what the job still owes, a step that did not go through, bytes nothing rewrites, "
            "a derived table no obligation follows this one on. Derived tables the reader may not see are counted, never named."
        )
    )
    released_at: datetime | None = Field(description="When a verification released it; null while open.")
    release: PinRelease | None = Field(description="The release of the refs that pinned a residual, scheduled when the obligation was released.")
    late_derived: list[str] = Field(
        description=(
            "The uuid of each table found derived from this table after the release, whose write was declared before it: whoever may erase "
            "it records an obligation of its own, naming `follows`. Tables the reader may not see are left out."
        )
    )


class ErasureObligation(BaseModel):
    """One obligation, as its row holds it."""

    model_config = ConfigDict(extra="forbid")

    obligation_id: str
    #: The table's name when the erasure was asked of it, for the log and a table that is gone.
    table: str
    #: The table's uuid (ADR 0173 §8): a verification acts on this table and no other, whatever it is named.
    table_uuid: str
    #: The dataset root it was recorded on: a verification acts on these bytes and on no other table's.
    location: str
    #: SHA-256 of the predicate's exact text; ``None`` once released.
    predicate_digest: str | None
    retain_days: int
    #: Each ref's head version when the obligation was recorded: `erasure.verify`'s ``trusted``.
    refs: dict[str, int]
    requested_by: str | None
    requested_at: datetime
    deadline: datetime
    #: The obligation this one follows, on a table this one was derived from ([[LH-332]]).
    follows: str | None = None
    state: ObligationState = "open"
    verified_at: datetime | None = None
    open_surfaces: list[SurfaceResult] = Field(default_factory=list)
    released_at: datetime | None = None
    release: PinRelease | None = None
    #: Each late derived table's uuid ([[LH-541]], ADR 0183 §5), in the order the reconciler found them.
    late_derived: list[str] = Field(default_factory=list)

    @property
    def object_id(self) -> str:
        """The FGA object its table's grants are held by (``table:<uuid>``)."""
        return fga_ids.table_object(self.table_uuid)

    def view(self, now: datetime, *, table: str, hidden: Collection[str]) -> ErasureObligationView:
        """The record as the doors show it at ``now``, naming its table ``table``, to a reader who may not see the derived
        tables ``hidden`` keys (:func:`catalog.services.erasure.shown`)."""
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
    page_token: str | None = Field(default=None, description="Pass back to read the next page; null on the last one.")


def digest(predicate: str) -> str:
    """The SHA-256 of ``predicate``'s exact text, the only trace of it an obligation keeps."""
    return hashlib.sha256(predicate.encode()).hexdigest()


def _id(obligation_id: str) -> uuid.UUID:
    """The key of the obligation ``obligation_id`` names, as the door mints it (``uuid4().hex``).

    Raises:
        InvalidInputError: ``obligation_id`` is not an id the door mints.
    """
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
    """Write ``obligation`` open, in ``session``'s transaction; the door asks :func:`require_followable` of what it
    follows first."""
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
    """The obligation ``obligation_id`` names.

    Raises:
        InvalidInputError: ``obligation_id`` is not an id the door mints.
        InvalidTableStateError: No such obligation is recorded.
    """
    row = await session.get(Row, _id(obligation_id))
    if row is None:
        raise InvalidTableStateError(f"no erasure obligation {obligation_id} is recorded")
    return _obligation(row)


async def require_followable(session: AsyncSession, obligation_id: str) -> None:
    """Refuse an obligation following ``obligation_id`` unless that names an obligation the catalog recorded.

    Raises:
        InvalidInputError: ``obligation_id`` is not an obligation id, or no such obligation is recorded.
    """
    found = await session.exec(select(Row.id).where(col(Row.id) == _id(obligation_id)))
    if found.first() is None:
        raise InvalidInputError(f"follows names no erasure obligation: no erasure obligation {obligation_id} is recorded")


class ListingKey(BaseModel):
    """Where the obligations' listing resumes: after the obligation due at ``deadline`` with id ``id``."""

    model_config = ConfigDict(frozen=True)

    deadline: datetime
    id: uuid.UUID

    @classmethod
    def of(cls, obligation: ErasureObligation) -> ListingKey:
        return cls(deadline=obligation.deadline, id=uuid.UUID(obligation.obligation_id))

    @classmethod
    def parsed(cls, token: str) -> ListingKey:
        """The key a page token names (``<deadline>|<id>``).

        Raises:
            InvalidInputError: It names no obligation's key.
        """
        deadline, _, obligation_id = token.partition("|")
        try:
            key = cls(deadline=datetime.fromisoformat(deadline), id=uuid.UUID(hex=obligation_id))
        except ValueError as exc:
            raise InvalidInputError(f"page token {token!r} names no erasure obligation") from exc
        if key.deadline.tzinfo is None:
            raise InvalidInputError(f"page token {token!r} names no erasure obligation")
        return key

    def token(self) -> str:
        return f"{self.deadline.isoformat()}|{self.id.hex}"


async def page(session: AsyncSession, *, after: ListingKey | None, size: int) -> list[ErasureObligation]:
    """Up to ``size`` obligations after ``after``, the earliest deadline first: a keyset read
    (``erasure_obligations_listing``)."""
    found = select(Row).order_by(col(Row.deadline), col(Row.id)).limit(size)
    if after is not None:
        found = found.where(tuple_(col(Row.deadline), col(Row.id)) > tuple_(after.deadline, after.id))
    return [_obligation(row) for row in (await session.exec(found)).all()]


async def followed_tables(session: AsyncSession, source: str) -> set[str]:
    """The uuids of the tables an obligation following ``source`` is recorded on, open or released: one naming it in
    ``follows``, or naming an obligation that follows it, at any depth.

    A chain counts because a table derived from ``source``'s through another is that other table's derived table too, and
    its obligation names the one it was derived from directly. One walk down the ``follows`` key
    (``erasure_obligations_following``); ``UNION`` keeps each obligation once, so the walk ends.
    """
    following = select(Row.id, Row.table_uuid).where(col(Row.follows) == _id(source)).cte("following", recursive=True)
    deeper = select(Row.id, Row.table_uuid).join(following, col(Row.follows) == following.c.id)
    chain = following.union(deeper)
    found = await session.exec(select(chain.c.table_uuid).distinct())
    return {str(table_uuid) for table_uuid in found.all()}


async def released(session: AsyncSession) -> list[ErasureObligation]:
    """Every released obligation, which the commit reconciler's watch reads for late derived tables."""
    found = await session.exec(select(Row).where(col(Row.state) == "released").order_by(col(Row.released_at), col(Row.id)))
    return [_obligation(row) for row in found.all()]


async def list_late_derived(session: AsyncSession, obligation_id: str, *, late: Sequence[str]) -> list[str]:
    """List each of ``late`` on the released obligation ``obligation_id`` as a late derived table, under its row's lock;
    answer those it did not list already.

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
    """Refuse a verification of ``obligation`` on the table ``table_uuid`` names, at ``location``, with ``predicate``.

    Raises:
        InvalidTableStateError: The obligation was recorded on another table, or it is already released.
        InvalidInputError: ``predicate`` is not the one the obligation was recorded with.
    """
    if obligation.table_uuid != table_uuid or obligation.location != location:
        raise InvalidTableStateError(f"this table holds no erasure obligation {obligation.obligation_id}")
    if obligation.state == "released" or obligation.predicate_digest is None:
        raise InvalidTableStateError(f"erasure obligation {obligation.obligation_id} was released at {obligation.released_at}")
    if not hmac.compare_digest(digest(predicate), obligation.predicate_digest):
        raise InvalidInputError(f"the predicate is not the one erasure obligation {obligation.obligation_id} was recorded with")


class Settled(BaseModel):
    """The obligation as a verification left it, and whether that verification released it."""

    obligation: ErasureObligation
    released_here: bool


async def settle(session: AsyncSession, obligation_id: str, *, report: ErasureReport, now: datetime) -> Settled:
    """Record what ``report`` found on the obligation, under its row's lock in ``session``'s transaction: released when
    it settled, with the release ``report`` scheduled and its digest wiped, else open, naming every open surface.

    A released obligation stays released whatever a later report says, so of two verifications at once one releases it.

    Raises:
        InvalidTableStateError: The obligation is no longer recorded.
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
