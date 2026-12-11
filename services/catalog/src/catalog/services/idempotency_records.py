"""Converge a REPLAYED write onto the caller's key instead of executing it twice.

WHY THIS EXISTS (§ Q17-32). A write door's failure is replayed by whoever sent it — a client's retry,
a pipeline's re-run, a request the Gateway's data plane timed out. No service of the estate replays it,
because none calls the catalog through a retrying mesh. And `python-infrastructure`'s rule
offers exactly two outs: *"Always pair retry with an idempotency key OR mark the operation
non-retryable"*. A replay the estate does not send is not one it can mark, so this is the first: a
key makes a replay — a 503, a proxy timeout, a client retry — converge rather than
re-execute.

THE KEY IS OPTIONAL AT THE DOOR, AND THAT IS A SPEC CONSTRAINT, NOT A COMPROMISE. The Lance Namespace
spec defines no `Idempotency-Key` and a stock Lance client must work with no rask SDK, so requiring it
would break conformance on 54 routed operations. A caller that sends one gets convergence; one that
does not is exactly where it was. Which doors declare the key is the rule `catalog.api.idempotency` states.

A KEY IS A ROW OF THE CATALOG'S DATABASE (``rask.idempotency_keys``, ADR 0230), and a claim is one transaction on it: the
row is inserted, or the row there is locked and judged, so of two attempts of one key exactly one holds it, across
replicas, with no lock held past the transaction.

A KEY IS ONE REQUEST OF ONE OPERATION ON ONE OBJECT (:class:`KeyBinding` and the request's digest): its door, the
canonical id of the object the door acts on, and the digest of the request the key was first sent with. The same key on
another door, on the same door for another object, or with another request, is the caller's mistake, refused rather than
answered with an operation that did not touch the object named or did not do what was asked. A claim given back
(:func:`release`) was refused before it wrote, so the corrected request that takes it next binds its own digest.

AN ATTEMPT HOLDS ITS KEY FOR A LEASE IT RENEWS (:data:`LEASE`, :func:`renew`), on the database's clock, so no two pods'
clocks are compared. Its request renews the lease while it runs and ends it at once when it ends in a fault
(:func:`mark_lost`), so a resend after a 5xx is judged at once, and one after the pod died waits a lease at most.

WHAT A TAKEOVER JUDGES. A door that retires or moves an object records, at its claim, the object its name resolved to
(:class:`Captured`), which the request's authorization had admitted the caller on; a resend that finds the name holding
nothing is authorized against that object (``catalog.api.authz``). Before it changes anything, a door whose change can
be proven records what it intends (:class:`Intent`): the evidence the store shows once its change lands, tied to the
attempt, and the answer it gives. A row write records each table version it plans before it commits it (:func:`plan`),
so its commit, carrying the key, is looked for at those versions alone. An attempt that takes the key over from one lost unanswered answers that answer when
the evidence holds, and runs when it does not or when the lost attempt intended nothing, since it then changed nothing.
How each door takes a key over is the door's to declare (``catalog.api.idempotency.Takeover``).

A ROW LIVES A LIFETIME PAST ITS LAST WRITE (``expires_at``), and the catalog's own timer deletes rows past it in bounded
batches (:func:`expire`), never one an attempt holds.
"""

import logging
import uuid
from datetime import timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError
from sqlalchemy import ColumnElement, and_, any_, case, delete, func, literal, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import IdempotencyKeyRow as Row
from catalog.services.announcement_intents import Evidence
from lakehouse.database import Database


log = logging.getLogger(__name__)

#: How long an attempt holds its key past its last renewal before another may take it over. The request renews it every
#: :data:`RENEW_SECONDS` while it runs, so only an attempt whose pod died, or whose renewals the database did not answer
#: for this long, is taken over; three renewals fit in it.
LEASE: Final[timedelta] = timedelta(seconds=60)
#: How often a running attempt renews its lease.
RENEW_SECONDS: Final[float] = 20.0

#: Rounds a claim spends when the row it conflicted with is gone by the time it is read (the expiry deleted it).
_ROUNDS: Final = 3


class KeyBinding(BaseModel):
    """What a key is bound to: one door, acting on one object."""

    model_config = ConfigDict(frozen=True)

    #: The door's route, e.g. ``POST /v1/table/{id}/drop``.
    endpoint: str
    #: The canonical id of the object the door acts on; a door that names a second object (a rename's destination)
    #: binds both.
    target: str


class KeyAttempt(BaseModel):
    """One attempt at one caller's key: the row it holds and the token only it renews, ends or gives back."""

    model_config = ConfigDict(frozen=True)

    #: The caller the key belongs to.
    scope: str
    key: uuid.UUID
    #: This attempt's token.
    attempt: str


class Replay(BaseModel):
    """What the first attempt answered, to be returned instead of executing again."""

    model_config = ConfigDict(frozen=True)

    status: int
    body: JsonValue = None


class Captured(BaseModel):
    """The object a door's name resolved to when the key was first claimed, after the request's authorization admitted it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: The canonical name the request named it by.
    name: str
    #: Its authorization object, ``table:<uuid>`` or ``namespace:<uuid>``.
    object: str


class Intent(BaseModel):
    """What an attempt was about to change: the evidence its change leaves, and the answer it gives once it has."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence: list[Evidence]
    answer: Replay


class TakenOver(BaseModel):
    """This attempt holds the key, taken over from one that held it past its lease, or ended in a fault, and never answered.

    That attempt may have written before it was lost, so a door whose operation is not safe to run twice judges what it
    intended (``intent``) or looks for its commit before writing again.
    """

    model_config = ConfigDict(frozen=True)

    intent: Intent | None = None
    #: The object the key was first claimed on, if the door captured one.
    captured: Captured | None = None


class KeyReusedError(Exception):
    """The key is already bound to a DIFFERENT operation, to the same door acting on another object, or to another request.

    Replaying here would hand the caller another operation's response body — a wrong answer rather than
    a slow one — so this is refused instead. The door maps it to a 400: the caller made a mistake and
    can fix it, unlike a conflict, which is about the world.
    """


class InFlightError(Exception):
    """Another attempt holds the key and its lease runs, or this attempt no longer holds it.

    Neither available answer is safe: "no replay" lets the operation execute twice, and an empty replay
    answers with a result nobody produced. The door maps it to 409.
    """


class KeyRecordUnreadableError(Exception):
    """The key's row holds a capture or an intent that cannot be read as one, so a takeover cannot be judged."""


async def claim(
    database: Database,
    held: KeyAttempt,
    *,
    binding: KeyBinding,
    digest: str,
    captured: Captured | None,
    lifetime: timedelta,
) -> Replay | TakenOver | None:
    """Claim ``held``'s key for ``binding``'s operation, sent as the request ``digest`` names.

    ``None`` means proceed; a :class:`Replay` means answer with it; a :class:`TakenOver` means proceed, after an attempt
    that may have written and never answered. An attempt whose lease ran out, or that ended in a fault, is taken over,
    and so is a key an attempt gave back; whichever attempt finishes records the answer.

    Raises:
        KeyReusedError: The key is bound to another door or another object, or held for another request.
        InFlightError: Another attempt holds the key and its lease runs.
        KeyRecordUnreadableError: The row's capture or intent cannot be read.
    """
    for _ in range(_ROUNDS):
        async with database.filing() as session:
            claimed = await _claim(session, held, binding=binding, digest=digest, captured=captured, lifetime=lifetime)
        if claimed is not _GONE:
            return claimed
    raise InFlightError(f"idempotency key {held.key} kept going while it was claimed: retry")


#: The row a claim conflicted with was deleted before it was read.
_GONE = sentinel("_GONE")


async def _claim(
    session: AsyncSession, held: KeyAttempt, *, binding: KeyBinding, digest: str, captured: Captured | None, lifetime: timedelta
) -> Replay | TakenOver | _GONE | None:
    """One round of :func:`claim` in ``session``'s transaction."""
    now = func.clock_timestamp()
    fresh = {
        "endpoint": binding.endpoint,
        "target": binding.target,
        "digest": digest,
        "state": "in_progress",
        "attempt": held.attempt,
        "held_until": now + LEASE,
        "expires_at": now + lifetime,
    }
    inserted = await session.exec(
        insert(Row)
        .values(scope=held.scope, key=held.key, captured=_dumped(captured), **fresh)
        .on_conflict_do_nothing(index_elements=[col(Row.scope), col(Row.key)])
        .returning(col(Row.key))
    )
    if inserted.first() is not None:
        return None
    found = (await session.exec(select(Row, func.clock_timestamp()).where(col(Row.scope) == held.scope, col(Row.key) == held.key).with_for_update())).first()
    if found is None:
        return _GONE
    row, read_at = found
    if row.endpoint != binding.endpoint or row.target != binding.target:
        raise KeyReusedError(f"idempotency key {held.key} is bound to {row.endpoint} on {row.target}, not {binding.endpoint} on {binding.target}")
    if row.state != "released" and row.digest != digest:
        raise KeyReusedError(f"idempotency key {held.key} was used for a different request to {binding.endpoint} on {binding.target}: send a new key")
    if row.state == "done" and row.status is not None:
        return Replay(status=row.status, body=row.body)
    if row.state == "in_progress" and row.held_until is not None and row.held_until > read_at:
        raise InFlightError(f"idempotency key {held.key} is held by an attempt that has not finished")
    lapsed = row.state == "in_progress"
    first = _loaded(Captured, row.captured, held.key)
    intent = _loaded(Intent, row.intent, held.key) if lapsed else None
    # A lapsed attempt's capture, intent and planned versions are kept: they are what the next takeover judges, should this
    # one be lost too. A key given back holds no planned version (:func:`release`).
    await session.exec(
        update(Row)
        .where(col(Row.scope) == held.scope, col(Row.key) == held.key)
        .values(
            **fresh,
            captured=_dumped(first or captured),
            intent=_dumped(intent),
        )
    )
    return TakenOver(intent=intent, captured=first) if lapsed else None


def _dumped(model: BaseModel | None) -> dict[str, JsonValue] | None:
    return None if model is None else model.model_dump(mode="json")


def _loaded[M: BaseModel](kind: type[M], stored: dict[str, object] | None, key: uuid.UUID) -> M | None:
    if stored is None:
        return None
    try:
        return kind.model_validate(stored)
    except ValidationError as exc:
        raise KeyRecordUnreadableError(f"the {kind.__name__.lower()} idempotency key {key} keeps cannot be read as one") from exc


def _held_by(held: KeyAttempt) -> ColumnElement[bool]:
    """The row ``held``'s attempt holds, and nothing else."""
    return and_(col(Row.scope) == held.scope, col(Row.key) == held.key, col(Row.attempt) == held.attempt, col(Row.state) == "in_progress")


async def renew(database: Database, held: KeyAttempt) -> bool:
    """Extend the lease ``held``'s attempt holds by :data:`LEASE` from now; whether it still held the key."""
    async with database.filing() as session:
        renewed = await session.exec(update(Row).where(_held_by(held)).values(held_until=func.clock_timestamp() + LEASE).returning(col(Row.key)))
        return renewed.first() is not None


async def mark_lost(database: Database, held: KeyAttempt) -> None:
    """End the lease ``held``'s attempt holds now, for an attempt that ended in a fault: its change may have landed, so its
    key is not given back, and a resend takes it over at once and judges what it finds."""
    async with database.filing() as session:
        await session.exec(update(Row).where(_held_by(held)).values(held_until=func.clock_timestamp()))


async def release(database: Database, held: KeyAttempt) -> None:
    """Give back the claim ``held``'s attempt holds, for an attempt refused before it wrote anything.

    Its caller's corrected retry under the same key then runs at once instead of meeting :class:`InFlightError`. Only
    that claim is released, never a key another attempt took over or an answered one. A key under which an attempt
    planned a commit (:func:`plan`) is never given back, however the attempt was refused: that commit may have landed,
    so the lease ends instead (:func:`mark_lost`), and a resend takes the key over and looks for it, while another
    request under the key is refused as one.
    """
    unplanned = func.cardinality(col(Row.planned_versions)) == 0
    async with database.filing() as session:
        await session.exec(
            update(Row)
            .where(_held_by(held))
            .values(
                state=case((unplanned, "released"), else_=col(Row.state)),
                held_until=case((unplanned, None), else_=func.clock_timestamp()),
                intent=case((unplanned, None), else_=col(Row.intent)),
            )
        )


async def intend(database: Database, held: KeyAttempt, intent: Intent) -> None:
    """Record, before ``held``'s attempt changes anything, what it is about to change (:class:`Intent`).

    Raises:
        InFlightError: Another attempt took the key over since, so this one must change nothing.
    """
    async with database.filing() as session:
        landed = await session.exec(update(Row).where(_held_by(held)).values(intent=_dumped(intent)).returning(col(Row.key)))
        if landed.first() is None:
            raise InFlightError(f"idempotency key {held.key} is no longer held by this attempt")


async def plan(session: AsyncSession, held: KeyAttempt, *, version: int) -> frozenset[int]:
    """Record that ``held``'s attempt plans its commit as ``version`` of its table, before it commits, and answer every
    version an attempt under the key planned: a commit carrying the key is one of them, since each attempt records its
    version before it commits and a superseded attempt can record none.

    Raises:
        InFlightError: Another attempt took the key over since, so this one must not commit.
    """
    planned_versions = col(Row.planned_versions)
    recorded_once = case((literal(version) == any_(planned_versions), planned_versions), else_=func.array_append(planned_versions, version))
    planned = await session.exec(update(Row).where(_held_by(held)).values(planned_versions=recorded_once).returning(planned_versions))
    recorded = planned.first()
    if recorded is None:
        raise InFlightError(f"idempotency key {held.key} is no longer held by this attempt")
    return frozenset(recorded[0])


async def record_outcome(database: Database, held: KeyAttempt, *, status: int, body: JsonValue, lifetime: timedelta) -> bool:
    """Store what this attempt answered, so a replay returns it rather than re-executing, for ``lifetime`` from now; whether
    the attempt still held the key to store it.

    A key this attempt no longer holds (another attempt took it over, or the row is past its lifetime) is logged and left:
    the answer belongs to the attempt holding it, and failing this one's answer now would only send the caller back to run
    it again.
    """
    async with database.filing() as session:
        answered = await session.exec(
            update(Row)
            .where(_held_by(held))
            .values(state="done", status=status, body=body, held_until=None, intent=None, expires_at=func.clock_timestamp() + lifetime)
            .returning(col(Row.key))
        )
        if answered.first() is None:
            log.warning("idempotency_outcome_unrecorded", extra={"key": str(held.key), "status": status, "reason": "the attempt no longer holds the key"})
            return False
    return True


class KeyCapture(BaseModel):
    """What a keyed resend's authorization reads of its key's row: the object the first attempt was claimed on, and the
    success it answered once it did."""

    model_config = ConfigDict(frozen=True)

    #: The object's authorization object, ``table:<uuid>`` or ``namespace:<uuid>``, or the name's own address.
    object: str
    #: The success the key answered; ``None`` while an attempt holds it.
    answer: Replay | None = None


async def captured_for(database: Database, *, scope: str, key: uuid.UUID, endpoint: str, name: str, digest: str) -> KeyCapture | None:
    """The object ``scope``'s ``key`` was first claimed on, when its row is ``endpoint``'s for ``name`` and this request,
    held by an attempt or answered with a success, with that success where it answered one.

    ``None`` for anything else: no row, another door, another name, another request, a claim given back, a refusal
    answered, or a capture that cannot be read.
    """
    async with database.reading() as session:
        row = await session.get(Row, (scope, key))
    if row is None or row.endpoint != endpoint or row.digest != digest:
        return None
    # A claim given back was refused before it changed anything, and a refusal answered admits nothing either.
    if row.state == "released" or (row.state == "done" and (row.status or 0) >= 300):
        return None
    try:
        captured = _loaded(Captured, row.captured, key)
    except KeyRecordUnreadableError:
        return None
    if captured is None or captured.name != name:
        return None
    answer = Replay(status=row.status, body=row.body) if row.state == "done" and row.status is not None else None
    return KeyCapture(object=captured.object, answer=answer)


async def expire(database: Database, *, limit: int) -> int:
    """Delete at most ``limit`` rows past their lifetime, none an attempt holds; how many went.

    Rows another transaction holds locked (a claim judging one) are skipped for the next batch.
    """
    now = func.clock_timestamp()
    due = (
        select(col(Row.scope), col(Row.key))
        .where(col(Row.expires_at) < now, (col(Row.state) != "in_progress") | (col(Row.held_until) < now))
        .order_by(col(Row.expires_at))
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    async with database.filing() as session:
        gone = await session.exec(delete(Row).where(tuple_(col(Row.scope), col(Row.key)).in_(due)).returning(col(Row.key)))
        return len(gone.all())


__all__ = [
    "LEASE",
    "RENEW_SECONDS",
    "Captured",
    "InFlightError",
    "Intent",
    "KeyAttempt",
    "KeyBinding",
    "KeyCapture",
    "KeyRecordUnreadableError",
    "KeyReusedError",
    "Replay",
    "TakenOver",
    "captured_for",
    "claim",
    "expire",
    "intend",
    "mark_lost",
    "plan",
    "record_outcome",
    "release",
    "renew",
]
