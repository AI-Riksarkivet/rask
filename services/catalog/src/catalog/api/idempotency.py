"""The optional `Idempotency-Key` header: a request resent under its key is answered once and applied once.

A door takes the key when a blind retry would apply its change again: one that makes or retires an object, and the four
row writes. Any other door refuses the second request or sets the same state again. The Lance Namespace spec defines no
such header, so it must stay optional for a stock client to work.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import timedelta
from typing import Annotated, Final, Literal

from fastapi import Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from lance_namespace import ConcurrentModificationError, InvalidInputError, LanceNamespaceError, ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, JsonValue, PrivateAttr

from catalog.api.dependencies import DatabaseDep, app_wire
from catalog.api.security import Caller, CurrentToken
from catalog.core.run_context import INPUTS_HEADER, JOB_HEADER, JOB_NAMESPACE_HEADER, RUN_ID_HEADER
from catalog.services import idempotency_records, request_lease
from catalog.services.announcement_intents import Evidence
from catalog.services.tables.commits import KeyFence
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.naming import ANONYMOUS
from lakehouse.problems.ns_errors import status_for


#: How long a key is remembered after its last write. A retry sent later runs as a new request.
LIFETIME: Final = timedelta(days=1)

#: A UUID, in any case.
_KEY_PATTERN = r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
IdempotencyKeyHeader = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        description=(
            "Optional; a UUID. The same request resent under the key within a day of the first is answered with the first "
            "request's response and applies nothing. The same request means the same body bytes, query parameters and "
            "x-rask-* headers: the same JSON with other spacing is a different one. The key sent with a different "
            "request, or for another operation or object, is refused 400 (code 13); one sent while the first request "
            "still runs is refused 409 (code 14). If the first request ended without an answer, the resend is answered "
            "with the first request's response where the catalog can prove that its change was made: a table's create, "
            "declare, register, rename, deregister, undrop or recoverable drop, a namespace's create or undrop, and an "
            "insert, merge_insert, update or delete. It is refused 409 (code 14) where the outcome cannot be known and "
            "running again could apply the change twice (a restore, a table's create with mode=Overwrite, a namespace's "
            "drop, a project's or a warehouse's delete), or where the name now names another object: read the object, "
            "then send a new key. In every other case the resend runs again on what it finds, so it may be refused "
            "because the first request's change stands, or apply again if another request undid it in between."
        ),
        pattern=_KEY_PATTERN,
    ),
]

#: Whether the store shows one piece of the evidence a change leaves.
type Judge = Callable[[Evidence], Awaitable[bool]]

#: How a resend is settled when the first attempt ended without an answer: by a judge of the evidence the door recorded
#: with `Converge.intend`, or `"unknown"` for a door whose change leaves none and would be applied twice.
type Takeover = Judge | Literal["unknown"]


log = logging.getLogger(__name__)


#: The scope of every key when authentication is off.
_ANONYMOUS_SCOPE = "anonymous"


#: The headers that change what a write commits: the run it is stamped with.
_DIGESTED_HEADERS: tuple[str, ...] = (RUN_ID_HEADER, JOB_NAMESPACE_HEADER, JOB_HEADER, INPUTS_HEADER)


def request_digest(body: bytes, *, query: Iterable[tuple[str, str]], headers: Mapping[str, str]) -> str:
    """The SHA-256, in hex, that tells the same request from another one under its key.

    It covers the query and the run headers as a JSON array, a newline, and the body's bytes as received. JSON escapes a
    newline, so no body can pass for parameters.
    """
    pairs = sorted([["query", name, value] for name, value in query] + [["header", name, headers[name]] for name in _DIGESTED_HEADERS if name in headers])
    digest = hashlib.sha256(json.dumps(pairs, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    digest.update(b"\n")
    digest.update(body)
    return digest.hexdigest()


def _scope(token: Caller | None) -> str:
    return _ANONYMOUS_SCOPE if token is None else scope_of(token.subject)


def scope_of(subject: str) -> str:
    """The scope a caller's keys live under: a short hash, since an identity provider's subject has no bounded length."""
    return hashlib.blake2s(subject.encode("utf-8"), digest_size=8).hexdigest()


def door_endpoint(request: Request) -> str | None:
    """The route `request` matched, such as `POST /v1/table/{id}/drop`; `None` before routing."""
    route = request.scope.get("route")
    return f"{request.method} {route.path_format}" if isinstance(route, APIRoute) else None


async def _digest_of(request: Request) -> str:
    """The `request_digest` of `request`, with an empty body for a route that declares none."""
    route = request.scope.get("route")
    body = await request.body() if isinstance(route, APIRoute) and route.body_field is not None else b""
    context = {name: request.headers[name] for name in _DIGESTED_HEADERS if name in request.headers}
    return await run_in_threadpool(request_digest, body, query=tuple(request.query_params.multi_items()), headers=context)


def capture(name: str, obj: str | None) -> idempotency_records.Captured | None:
    """The object a door is about to retire or move, for its claim to keep; `None` when the name holds nothing.

    `obj` must be the object the request was authorized on: a resend, whose name holds nothing any more, is authorized
    on what is kept here.
    """
    return None if obj is None else idempotency_records.Captured(name=name, object=obj)


class AnsweredUnderTheKeyError(Exception):
    """Raised by the authorization of a resend whose key already answered a success, to answer it that success again."""

    def __init__(self, answer: idempotency_records.Replay) -> None:
        super().__init__("answered under the caller's idempotency key")
        self.answer = answer


async def answer_from_the_key(_request: Request, exc: Exception) -> Response:
    """The exception handler of `AnsweredUnderTheKeyError`: the first attempt's answer again."""
    if not isinstance(exc, AnsweredUnderTheKeyError):
        raise TypeError(f"answer_from_the_key answers AnsweredUnderTheKeyError, not {type(exc).__name__}")
    return JSONResponse(status_code=exc.answer.status, content=exc.answer.body)


async def captured_object(request: Request, *, subject: str, name: str) -> idempotency_records.KeyCapture | None:
    """The object the caller's key was claimed on, and its success if it had one, for a `name` that holds nothing.

    The authorization of a repeated drop or rename uses it: the name is gone, and the object's grants may be too. It
    grants nothing new, since the key is the caller's own and the first attempt was authorized. `None` without a key,
    for a key of another operation, name or request, and when the lookup fails: the caller then gets the refusal any
    missing name gets.
    """
    key = request.headers.get("Idempotency-Key")
    endpoint = door_endpoint(request)
    if key is None or endpoint is None or re.match(_KEY_PATTERN, key) is None:
        return None
    try:
        captured = await idempotency_records.captured_for(
            app_wire(request, "database", Database),
            scope=scope_of(subject),
            key=uuid.UUID(key),
            endpoint=endpoint,
            name=name,
            digest=await _digest_of(request),
        )
    except Exception as exc:  # noqa: BLE001 — a lookup that fails admits nothing, and the caller meets the refusal
        log.warning("idempotency_capture_unread", extra={"error": str(exc)[:300]})
        return None
    return captured


class Converge(BaseModel):
    """A claimed key. Without a key every method does nothing, so a door calls them unconditionally."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    database: Database | None = None
    #: This request's attempt at the key; `None` without a key.
    held: idempotency_records.KeyAttempt | None = None
    #: How long the key is remembered after its last write.
    lifetime: timedelta = timedelta(0)
    #: The first attempt's answer, which the door must return without running.
    replay: idempotency_records.Replay | None = None
    #: What an attempt that ended without an answer had recorded, when this one took the key over from it.
    taken_over: idempotency_records.TakenOver | None = None
    #: Set when this attempt was refused because the lost one's outcome cannot be told. The claim is then kept, or the
    #: next resend would run as a new request.
    outcome_unknown: bool = False

    @property
    def mark(self) -> str | None:
        """What a row write stamps on its commit, so that a resend can find the commit."""
        return None if self.held is None else f"{self.held.scope}/{self.held.key}"

    def fence(self) -> KeyFence | None:
        """Where a row write under this key looks for its own commit: the versions its attempts recorded before committing."""
        database, held, mark = self.database, self.held, self.mark
        if database is None or held is None or mark is None:
            return None

        def planned(version: int) -> frozenset[int]:
            try:
                return database.file_blocking(lambda session: idempotency_records.plan(session, held, version=version))
            except idempotency_records.InFlightError as exc:
                raise ConcurrentModificationError(str(exc)) from exc

        return KeyFence(mark=mark, plan=planned)

    async def intend(self, evidence: Sequence[Evidence], answer: BaseModel) -> None:
        """Record the evidence the door's change will leave and the answer it will give; call it before changing anything.

        Raises:
            ConcurrentModificationError: Another attempt took the key over since; this one changed nothing.
        """
        if self.database is None or self.held is None:
            return
        replay = idempotency_records.Replay(status=200, body=answer.model_dump(mode="json", exclude_none=True))
        try:
            await idempotency_records.intend(self.database, self.held, idempotency_records.Intent(evidence=list(evidence), answer=replay))
        except idempotency_records.InFlightError as exc:
            raise ConcurrentModificationError(str(exc)) from exc

    async def ended(self, exc: BaseException) -> None:
        """Settle the claim of an attempt that ended with `exc`.

        A refusal (4xx) comes before any change, so it gives the key back and a corrected request may use it. After
        anything else the change may have been made, so only the lease ends: a resend takes the key over at once and
        judges what it finds. `ChangeLanded` is a refusal raised after the change, and counts as the second kind.
        """
        if self.database is None or self.held is None:
            return
        refused_before_any_change = isinstance(exc, LanceNamespaceError) and not isinstance(exc, request_lease.ChangeLanded)
        if refused_before_any_change and not self.outcome_unknown and status_for(int(exc.code)) < 500:
            await idempotency_records.release(self.database, self.held)
        else:
            await idempotency_records.mark_lost(self.database, self.held)

    async def remember(self, status: int, response: BaseModel | JsonValue) -> None:
        """Store what this attempt answered, for a resend to be answered the same."""
        if self.database is None or self.held is None:
            return
        body = response.model_dump(mode="json", exclude_none=True) if isinstance(response, BaseModel) else response
        await idempotency_records.record_outcome(self.database, self.held, status=status, body=body, lifetime=self.lifetime)


def _outcome_unknown(key: uuid.UUID) -> ConcurrentModificationError:
    return ConcurrentModificationError(
        f"the attempt under idempotency key {key} was lost before it answered, and whether its change landed cannot be told: "
        "read the object, then send a new key"
    )


async def _claim(
    database: Database,
    held: idempotency_records.KeyAttempt,
    *,
    binding: idempotency_records.KeyBinding,
    digest: str,
    captured: idempotency_records.Captured | None,
    lifetime: timedelta,
) -> Converge:
    """Claim the key for one operation and one request.

    Raises:
        InvalidInputError: The key was used for another operation, object or request.
        ConcurrentModificationError: An attempt under the key still runs, or its record cannot be read.
    """
    try:
        claimed = await idempotency_records.claim(database, held, binding=binding, digest=digest, captured=captured, lifetime=lifetime)
    except idempotency_records.KeyReusedError as exc:
        raise InvalidInputError(str(exc)) from exc
    except idempotency_records.InFlightError as exc:
        raise ConcurrentModificationError(str(exc)) from exc
    except idempotency_records.KeyRecordUnreadableError as exc:
        raise _outcome_unknown(held.key) from exc
    return Converge(
        database=database,
        held=held,
        lifetime=lifetime,
        replay=claimed if isinstance(claimed, idempotency_records.Replay) else None,
        taken_over=claimed if isinstance(claimed, idempotency_records.TakenOver) else None,
    )


async def _renewing(database: Database, held: idempotency_records.KeyAttempt) -> None:
    """Renew the lease until cancelled, or until another attempt holds the key; the lease outlasts two failed renewals."""
    while True:
        await asyncio.sleep(idempotency_records.RENEW_SECONDS)
        try:
            if not await idempotency_records.renew(database, held):
                log.warning("idempotency_key_taken_over", extra={"key": str(held.key)})
                return
        except Exception as exc:  # noqa: BLE001 — a failed renewal is retried; the door it guards is not failed by it
            log.warning("idempotency_key_unrenewed", extra={"key": str(held.key), "error": f"{type(exc).__name__}: {str(exc)[:300]}"})


class KeyedDoor(BaseModel):
    """One request to a door that takes a key, with the claim `begin` makes for it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    database: Database | None = None
    #: Which caller the key belongs to.
    scope: str
    #: The caller, for the audit record of a replay.
    subject: str = ANONYMOUS
    key: str | None
    #: The route the key is bound to.
    endpoint: str | None = None
    #: How long the key is remembered after its last write.
    lifetime: timedelta = timedelta(0)
    converge: Converge | None = None
    _request: Request | None = PrivateAttr(default=None)
    #: The canonical id the key was claimed for.
    _target: str = PrivateAttr(default="")
    #: The task renewing the claim while the door runs.
    _renewal: asyncio.Task[None] | None = PrivateAttr(default=None)

    def hold(self, request: Request) -> None:
        """Keep the request `begin` takes the digest of."""
        self._request = request

    async def begin(self, *, target: str, takeover: Takeover, captured: idempotency_records.Captured | None = None) -> Converge:
        """Claim the request's key for a door acting on `target`; a door whose `replay` is then set must return it.

        Call it once the request's shape has been accepted and before anything changes.

        When an earlier attempt ended without an answer, `takeover` settles this one. If every piece of the evidence that
        attempt recorded is there, its answer is the replay; if any is missing, or none was recorded, the door runs again.

        Args:
            target: The canonical id of the object acted on.
            takeover: How to settle a resend whose first attempt gave no answer.
            captured: The object the name resolved to, for a door that retires or moves it (`capture`).

        Raises:
            InvalidInputError: The key was used for another operation, object or request.
            ConcurrentModificationError: An attempt under the key still runs, or the outcome of a lost one cannot be told:
                `takeover` is `"unknown"`, its evidence could not be read, or the name now names another object.
        """
        converge = await self._begin(target=target, qualifier="", captured=captured)
        taken = converge.taken_over
        if taken is None or converge.held is None:
            return converge
        if takeover == "unknown":
            raise self._refused_unknown(converge, converge.held.key)
        intent = taken.intent
        if intent is not None:
            try:
                landed = all([await takeover(evidence) for evidence in intent.evidence])
            except ServiceUnavailableError:
                raise
            except Exception as exc:  # evidence that cannot be read shows neither outcome
                raise self._refused_unknown(converge, converge.held.key) from exc
            if landed:
                await converge.remember(intent.answer.status, intent.answer.body)
                self.record_replay(taken.captured)
                self.converge = converge.model_copy(update={"replay": intent.answer})
                return self.converge
        # Running again would act on another object if the name was given to one since the lost attempt claimed the key.
        first = taken.captured
        if first is not None and captured is not None and captured.object != first.object:
            raise self._refused_unknown(converge, converge.held.key)
        return converge

    def _refused_unknown(self, converge: Converge, key: uuid.UUID) -> ConcurrentModificationError:
        """The refusal of a resend whose first attempt's outcome cannot be told, with the claim marked to be kept."""
        self.converge = converge.model_copy(update={"outcome_unknown": True})
        return _outcome_unknown(key)

    async def begin_write(self, *, target: str, qualifier: str) -> Converge:
        """Claim the key for a row write; `qualifier` is its mode and branch, which the key is bound to as well.

        A lost attempt is settled later, by finding the commit it stamped (`Converge.fence`).
        """
        return await self._begin(target=target, qualifier=qualifier, captured=None)

    async def _begin(self, *, target: str, qualifier: str, captured: idempotency_records.Captured | None) -> Converge:
        if self.database is None or self.key is None or self.endpoint is None or self._request is None:
            self.converge = Converge()
            return self.converge
        self._target = target
        held = idempotency_records.KeyAttempt(scope=self.scope, key=uuid.UUID(self.key), attempt=uuid.uuid4().hex)
        binding = idempotency_records.KeyBinding(endpoint=f"{self.endpoint}{qualifier}", target=target)
        digest = await _digest_of(self._request)
        self.converge = await _claim(self.database, held, binding=binding, digest=digest, captured=captured, lifetime=self.lifetime)
        if self.converge.replay is None:
            self._renewal = asyncio.create_task(_renewing(self.database, held), name=f"idempotency-renew-{held.key}")
        else:
            self.record_replay(self.converge.replay.captured)
        return self.converge

    def record_replay(self, captured: idempotency_records.Captured | None = None) -> None:
        """Audit that the request is answered with an earlier attempt's answer.

        A table or namespace whose claim kept no object is recorded by its name, since the name may be another object's by
        now. Any other target is the object itself.
        """
        kind = next((kind for kind in ("table", "namespace") if f"/{kind}/" in (self.endpoint or "")), None)
        if kind is None:
            audit(AuditAction.IDEMPOTENT_REPLAY, AuditOutcome.SUCCESS, subject=self.subject, resource=self._target)
            return
        acted_on = captured or idempotency_records.Captured(name=self._target, object=fga_ids.addressed_object(kind, self._target))
        audit(AuditAction.IDEMPOTENT_REPLAY, AuditOutcome.SUCCESS, subject=self.subject, resource=acted_on.object, **{kind: acted_on.name})

    def stop_renewing(self) -> None:
        """Stop renewing the claim, without waiting for the renewal to end."""
        if self._renewal is not None:
            self._renewal.cancel()

    async def settle(self, exc: BaseException | None) -> None:
        """Stop renewing the claim and settle it by the exception the door ended with; `None` when it answered."""
        if self._renewal is not None:
            self._renewal.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._renewal
        if exc is not None and self.converge is not None and self.converge.replay is None:
            await self.converge.ended(exc)


async def keyed_door(request: Request, database: DatabaseDep, *, token: CurrentToken, idempotency_key: IdempotencyKeyHeader = None) -> AsyncIterator[KeyedDoor]:
    """The door's `KeyedDoor`, whose claim is renewed while the door runs and settled by how it ended.

    It relies on FastAPI raising the endpoint's exception at the `yield`, before the exception handlers answer it, and
    on it reading a declared body before the dependencies run, so `begin` can read the same bytes again.
    """
    door = KeyedDoor(
        database=database,
        scope=_scope(token),
        subject=caller_subject(token),
        key=idempotency_key,
        endpoint=door_endpoint(request),
        lifetime=LIFETIME,
    )
    door.hold(request)
    try:
        yield door
    except asyncio.CancelledError:
        # A cancelled door may not wait for the database. Its lease runs out, and a resend then takes the key over.
        door.stop_renewing()
        raise
    except Exception as exc:
        # The caller must get the door's own error, also when the claim cannot be settled; its lease then runs out.
        try:
            await door.settle(exc)
        except Exception as settle_exc:  # noqa: BLE001 — never answered over the door's own
            log.warning("idempotency_settle_failed", extra={"key": door.key, "error": str(settle_exc)[:300]})
        raise
    else:
        await door.settle(None)


KeyedDoorDep = Annotated[KeyedDoor, Depends(keyed_door)]


__all__ = [
    "AnsweredUnderTheKeyError",
    "Converge",
    "IdempotencyKeyHeader",
    "Judge",
    "KeyedDoor",
    "KeyedDoorDep",
    "answer_from_the_key",
    "capture",
    "captured_object",
    "door_endpoint",
    "request_digest",
    "scope_of",
]
