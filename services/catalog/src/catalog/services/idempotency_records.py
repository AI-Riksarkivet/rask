"""Makes a write that is sent again under the same idempotency key run once.

A key belongs to one caller and stands for one request to one door on one object. The first attempt claims it and stores
its answer, which later attempts get back. The key is optional, because the Lance Namespace spec defines none.

An attempt holds its key for a lease on the database's clock. When the lease runs out with no answer, the next attempt
takes the key over and must find out whether the lost one changed anything: from the `Intent` it recorded, or from the
table versions it planned.
"""

import logging
import uuid
from datetime import timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError
from sqlalchemy import ColumnElement, and_, any_, case, delete, func, literal, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import IdempotencyKeyRow as Row
from catalog.services.announcement_intents import Evidence
from lakehouse.database import Database


log = logging.getLogger(__name__)

#: How long after its last renewal an attempt keeps its key.
LEASE: Final[timedelta] = timedelta(seconds=60)
#: How often a running attempt renews its lease. It must be well below `LEASE`, or one missed renewal loses the key.
RENEW_SECONDS: Final[float] = 20.0

#: How often a claim tries again when the row it conflicted with expired before it could be read.
_ROUNDS: Final = 3


class KeyBinding(BaseModel):
    """What a key is bound to: one door, acting on one object."""

    model_config = ConfigDict(frozen=True)

    #: The door's route, such as `POST /v1/table/{id}/drop`.
    endpoint: str
    #: The canonical id of the object, or of both objects for a rename.
    target: str


class KeyAttempt(BaseModel):
    """One attempt to run a caller's request under a key."""

    model_config = ConfigDict(frozen=True)

    #: The caller the key belongs to.
    scope: str
    key: uuid.UUID
    #: A token of this attempt alone. Without it the row cannot be renewed, ended or given back.
    attempt: str


class Replay(BaseModel):
    """The answer of an earlier attempt, to send again."""

    model_config = ConfigDict(frozen=True)

    status: int
    body: JsonValue = None
    #: The object that attempt was claimed on, where the claim kept one.
    captured: Captured | None = Field(default=None, exclude=True)


class Captured(BaseModel):
    """The object a request's name stood for when its key was claimed. A takeover keeps the lost attempt's.

    The caller was authorized on this object. A request sent again after a drop or a rename finds nothing under the name,
    and is authorized on this object instead.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    #: The object in OpenFGA, `table:<uuid>` or `namespace:<uuid>`.
    object: str


class Intent(BaseModel):
    """What an attempt recorded before it changed anything."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: What the store shows once the change is made.
    evidence: list[Evidence]
    #: The answer to give when the evidence is there.
    answer: Replay


class TakenOver(BaseModel):
    """The attempt took its key over from one that never answered and may still have written.

    A door whose operation must not run twice checks `intent`, or looks for the lost attempt's commit, before it writes.
    """

    model_config = ConfigDict(frozen=True)

    intent: Intent | None = None
    captured: Captured | None = None


class KeyReusedError(Exception):
    """The key was used for another door, another object or another request. The caller must send a new key."""


class InFlightError(Exception):
    """Another attempt holds the key. The operation may not run, and there is no answer to give yet."""


class KeyRecordUnreadableError(Exception):
    """The key's row cannot be read, so it is unknown what a lost attempt did."""


async def claim(
    database: Database,
    held: KeyAttempt,
    *,
    binding: KeyBinding,
    digest: str,
    captured: Captured | None,
    lifetime: timedelta,
) -> Replay | TakenOver | None:
    """Claim the key for one request. Of two attempts at once only one gets it.

    Args:
        database: The catalog's database.
        held: The attempt that claims the key.
        binding: The door and object the request is for.
        digest: The digest of the request.
        captured: The object the request's name stands for now. A takeover keeps the lost attempt's instead.
        lifetime: How long the row is kept from now.

    Returns:
        `None` when the operation may run, a `Replay` to answer with instead, or a `TakenOver` when it may run once the
        caller has found out what the lost attempt changed.

    Raises:
        KeyReusedError: The key belongs to another door, object or request.
        InFlightError: Another attempt holds the key and its lease has not run out.
        KeyRecordUnreadableError: The row cannot be read.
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
    """One round of `claim`."""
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
        return Replay(status=row.status, body=row.body, captured=_loaded(Captured, row.captured, held.key))
    if row.state == "in_progress" and row.held_until is not None and row.held_until > read_at:
        raise InFlightError(f"idempotency key {held.key} is held by an attempt that has not finished")
    lapsed = row.state == "in_progress"
    first = _loaded(Captured, row.captured, held.key) if lapsed else None
    intent = _loaded(Intent, row.intent, held.key) if lapsed else None
    # The lost attempt's capture, intent and planned versions stay on the row, for the next takeover if this one is lost too.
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


_JSON_OBJECT: Final = TypeAdapter(dict[str, JsonValue])


def _dumped(model: BaseModel | None) -> dict[str, JsonValue] | None:
    return None if model is None else _JSON_OBJECT.validate_python(model.model_dump(mode="json"))


def _loaded[M: BaseModel](kind: type[M], stored: dict[str, object] | None, key: uuid.UUID) -> M | None:
    if stored is None:
        return None
    try:
        return kind.model_validate(stored)
    except ValidationError as exc:
        raise KeyRecordUnreadableError(f"the {kind.__name__.lower()} idempotency key {key} keeps cannot be read as one") from exc


def _held_by(held: KeyAttempt) -> ColumnElement[bool]:
    """Selects the key's row only while this attempt holds it."""
    return and_(col(Row.scope) == held.scope, col(Row.key) == held.key, col(Row.attempt) == held.attempt, col(Row.state) == "in_progress")


async def renew(database: Database, held: KeyAttempt) -> bool:
    """Hold the key for another `LEASE` from now, and answer whether the attempt still held it."""
    async with database.filing() as session:
        renewed = await session.exec(update(Row).where(_held_by(held)).values(held_until=func.clock_timestamp() + LEASE).returning(col(Row.key)))
        return renewed.first() is not None


async def mark_lost(database: Database, held: KeyAttempt) -> None:
    """End the lease now, for an attempt that failed and may have changed something.

    The next attempt takes the key over at once and finds out what the lost one did.
    """
    async with database.filing() as session:
        await session.exec(update(Row).where(_held_by(held)).values(held_until=func.clock_timestamp()))


async def release(database: Database, held: KeyAttempt) -> None:
    """Give the key back, for an attempt refused before it wrote anything. The caller may use it for a corrected request.

    When any attempt planned a commit under the key, that commit may have landed, so the lease ends as in `mark_lost` and
    the key stays bound to its request.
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
    """Record what the attempt is about to change. Call it before the change.

    Raises:
        InFlightError: Another attempt took the key over, so this one must change nothing.
    """
    async with database.filing() as session:
        landed = await session.exec(update(Row).where(_held_by(held)).values(intent=_dumped(intent)).returning(col(Row.key)))
        if landed.first() is None:
            raise InFlightError(f"idempotency key {held.key} is no longer held by this attempt")


async def plan(session: AsyncSession, held: KeyAttempt, *, version: int) -> frozenset[int]:
    """Record the table version the attempt is about to commit, and answer every version planned under the key.

    Commit only once this is recorded: a commit under the key can then only be at one of those versions.

    Raises:
        InFlightError: Another attempt took the key over, so this one must not commit.
    """
    planned_versions = col(Row.planned_versions)
    recorded_once = case((literal(version) == any_(planned_versions), planned_versions), else_=func.array_append(planned_versions, version))
    planned = await session.exec(update(Row).where(_held_by(held)).values(planned_versions=recorded_once).returning(planned_versions))
    recorded = planned.first()
    if recorded is None:
        raise InFlightError(f"idempotency key {held.key} is no longer held by this attempt")
    return frozenset(recorded[0])


async def record_outcome(database: Database, held: KeyAttempt, *, status: int, body: JsonValue, lifetime: timedelta) -> bool:
    """Store the attempt's answer for `lifetime` from now, and answer whether the attempt still held the key.

    An attempt that lost its key stores nothing and logs that. It does not raise, because its operation is done and an
    error would make the caller send it again.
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
    """The object to authorize a request on when it is sent again under its key."""

    model_config = ConfigDict(frozen=True)

    #: The object in OpenFGA, or the name's own address.
    object: str
    #: The successful answer already given. `None` when there is none yet.
    answer: Replay | None = None


async def captured_for(database: Database, *, scope: str, key: uuid.UUID, endpoint: str, name: str, digest: str) -> KeyCapture | None:
    """The object the key was claimed on, if this is the same request to the same door under the same name.

    The answer admits a caller to an object, so anything in doubt answers `None`: another request, a claim given back, a
    refusal, or a row that cannot be read.
    """
    async with database.reading() as session:
        row = await session.get(Row, (scope, key))
    if row is None or row.endpoint != endpoint or row.digest != digest:
        return None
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
    """Delete at most `limit` rows past their lifetime, and answer how many.

    A row that an attempt holds, or that a claim has locked, is left for a later call.
    """
    # The index on `expires_at` bounds the scan only for a time that is stable within the statement, which
    # `clock_timestamp` is not.
    now = func.statement_timestamp()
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
