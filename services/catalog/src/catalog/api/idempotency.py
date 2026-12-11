"""The catalog's side of `Idempotency-Key`: an OPTIONAL header that makes a replay converge.

WHICH DOORS TAKE IT, THE RULE (XC-219). A door takes the key when a blind retry of its write would apply it AGAIN: the
doors that mint or retire an object (a table's create, declare, register, drop, deregister, rename, restore and undrop;
a namespace's create, drop and undrop; a warehouse's or a project's delete) and the four row writes (insert,
merge_insert, update, delete), since an append lands its rows again, `x = x + 1` adds again, and a merge's or a delete's
predicate takes rows another writer committed in between. No other door takes it, because a blind retry of one is
refused or converges rather than applying twice: a column's add, alter or drop, a tag's or a branch's create or delete
and `version/create` (which names the exact version it finalizes) are refused the second time, and a schema or field
metadata update, a tag's update and a project's create set the same state again. Every keyed door has the same
semantics: the first request under a key commits and records its answer under (caller, door, object, key) beside the
digest of the request (:func:`request_digest`); a replay under the key with the same request answers that and commits
nothing; the key on another door or another object, or sent with a different request, is refused `InvalidInput` (400,
code 13); a request with no key is served as it would be without this module. The claim is :meth:`KeyedDoor.begin`, the
row writes' is :meth:`KeyedDoor.begin_write` (`endpoints.data._keyed_table_write`), each binding the route that matched,
and `tests/integration/test_a_retried_create_does_not_rewrite_the_table.py` holds the roster.

AN ANSWER LOST AFTER THE CHANGE (`catalog.services.idempotency_records` § what a takeover judges). The four row writes
answer a takeover from the commit their key stamped, read at the versions the key's attempts planned, each recorded
before its commit (`tables.commits.KeyFence`). Every other door declares to
:meth:`KeyedDoor.begin` how a resend takes over from an attempt lost unanswered (:data:`Takeover`), and none may leave
it out. A JUDGED door records what it intends with :meth:`Converge.intend` before it changes anything, and the takeover
is answered from that intent where the store shows its evidence, and runs where it does not or nothing was intended. A
RERUN door runs again against the state it finds: where the first run landed and nothing changed since, the second
refuses on that state (a create of a name that exists 409, a drop of a name that holds nothing 404); where another
request changed it in between (an undrop of the table a drop removed), the second applies again. A rerun is refused
instead where the name now names another object than the one the key was first claimed on, which it would act on. An UNKNOWN door's second run would apply
again, and no evidence tells whether the first landed, so its takeover, and an evidence read that fails, is refused
``ConcurrentModification`` (409, code 14), the outcome unknown, the claim kept: the caller reads the object and sends a
new key. A resend whose name holds nothing any more is authorized against the object the key was first claimed on
(:func:`captured_object`), so the replay of a drop or a rename reaches its door; where that object holds no tuple any
more (a deregister took its grants) and the key answered a success, the resend is answered that success by the
authorization itself (:class:`AnsweredUnderTheKeyError`), since no rung can be asked of it.

WHAT IS THE SAME REQUEST. The door, its object and what the door binds besides (an insert's mode, a row write's ref) are
the key's binding; the request itself is judged by its digest: SHA-256 over the body's bytes exactly as received (an
Arrow IPC stream, a JSON document, or nothing) and the parameters that shape the write, every query parameter as sent and
the run the spec Context names (the ``x-rask-*`` run headers). The bytes are compared, not what they decode to: a client
that encodes the same rows to other Arrow bytes, or the same JSON with other spacing or key order, sends a different
request, and its resend under the first key is refused. A retry resends what it sent. A door that declares no body has
none read, and its digest is of its parameters alone.

WHY OPTIONAL, AND WHY THAT IS NOT A COMPROMISE (§ Q17-32, `rask-lance-catalog` § D3). The Lance
Namespace spec defines no `Idempotency-Key`, and a stock Lance client must work against this catalog
with no rask SDK — so requiring one would break conformance on 54 routed operations. A caller that
sends a key gets convergence; one that does not is exactly where it was, which is why each door declares the key
rather than a middleware imposing it over every write route.

WHAT IT BUYS, precisely. A 500 raised AFTER the Lance write in `create_governed_table` — the schema
read-back, `emit_create`, `emit_control` — is replayed by whoever retries it, with nothing to converge it.
With `mode=Create` the replay answers AlreadyExists, so a successful create surfaces as a 409 nobody can
tell from a name collision; with `mode=Overwrite` each replay RE-EXECUTES the destructive path. A key
closes those replays — a 500, a 503, a proxy timeout, a client retry.

THE SCOPE IS A HASH OF THE SUBJECT, NOT THE SUBJECT. A key belongs to its caller, so two tenants using
one key are two operations and must not collide. Measured on this estate, a Dex `sub` is a base64 protobuf blob
(`CiQwOGE4...EgVsb2NhbA`), which is not bounded. A short digest is stable, bounded and opaque — and being opaque is a
property rather than a cost, since the row is not an audit trail and the audit lane already carries the principal.

AN ATTEMPT RENEWS ITS KEY WHILE IT RUNS, AND A FAULT ENDS ITS LEASE (:func:`keyed_door`). The request deadline never
cancels a door (ADR 0203), so the dependency sees how every attempt ended: a refusal gives the key back, a fault (a 5xx,
or anything else) ends its lease so the resend takes it over at once, and a success has recorded its answer.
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
from typing import Annotated, Literal

from fastapi import Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from lance_namespace import ConcurrentModificationError, InvalidInputError, LanceNamespaceError, ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, JsonValue, PrivateAttr

from catalog.api.dependencies import DatabaseDep, SettingsDep, app_wire
from catalog.api.security import Caller, CurrentToken
from catalog.core.run_context import INPUTS_HEADER, JOB_HEADER, JOB_NAMESPACE_HEADER, RUN_ID_HEADER
from catalog.services import idempotency_records, request_lease
from catalog.services.announcement_intents import Evidence
from catalog.services.tables.commits import KeyFence
from lakehouse.database import Database
from lakehouse.problems.ns_errors import status_for


#: The header: a UUID, in any case. Idempotency-Key is rask's own extension (the spec defines none), so its grammar is the
#: catalog's to choose. Anything else is refused 400 (code 13) on a spec route. `None` is the ordinary case and means "no
#: convergence asked for".
_KEY_PATTERN = r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
IdempotencyKeyHeader = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        description=(
            "Optional; a UUID. The same request resent under the key (the same body bytes and parameters) is answered with "
            "the first request's response and applies nothing; the key sent with a different request, or on another door "
            "or object, is refused 400 (code 13). A resend after the first request was lost unanswered is answered with "
            "the first request's response where the catalog can prove that request landed (a recoverable drop, by its "
            "trash record, a namespace's create, by its name naming the namespace it made, and an insert, merge_insert, update or delete, by the commit its key stamped); is "
            "refused 409 (code 14), its outcome unknown, on a door whose second run would apply again (a restore, a "
            "create with mode=Overwrite, a namespace's drop, a project's or a warehouse's delete) or where the name now "
            "names another object: read the object, then send a new key; and otherwise runs again against the state it "
            "finds, so it refuses where the first landed (409 for a name that exists, 404 for one that is gone) and "
            "applies again where another request undid it in between. A resend after a deregister, whose "
            "table's grants went with it, is answered the first request's response, as long as the key's record "
            "stands."
        ),
        pattern=_KEY_PATTERN,
    ),
]

#: Whether the store shows one piece of a door's evidence (``catalog.api.announcing.Announcer.landed``).
type Judge = Callable[[Evidence], Awaitable[bool]]

#: How a door's resend takes over from an attempt lost unanswered: a :data:`Judge` of the evidence the door records with
#: :meth:`Converge.intend` (JUDGED), ``"rerun"`` for a door whose second run refuses on the state the first left, or
#: ``"unknown"`` for one whose second run would apply again and whose first leaves no evidence. Required of every door by :meth:`KeyedDoor.begin`.
type Takeover = Judge | Literal["rerun", "unknown"]


log = logging.getLogger(__name__)


#: The scope for a request that carries no verified principal — auth OFF, which the estate supports for
#: local bring-up. There is exactly one caller then, so one scope is the honest answer; the alternative,
#: refusing the key, would make the mechanism untestable on precisely the deployments used to try it.
_ANONYMOUS_SCOPE = "anonymous"


#: The request headers that shape a keyed write, so they belong to its digest: the run the spec Context names, which the
#: write stamps into its commit and announces. No other header does: the bearer, the key and the trace say who sent it and
#: how, not what it writes.
_DIGESTED_HEADERS: tuple[str, ...] = (RUN_ID_HEADER, JOB_NAMESPACE_HEADER, JOB_HEADER, INPUTS_HEADER)


def request_digest(body: bytes, *, query: Iterable[tuple[str, str]], headers: Mapping[str, str]) -> str:
    """The SHA-256 a key's record keeps of the request it was first sent with, as lower-case hex.

    Over a canonical prefix, then a newline, then ``body`` as received. The prefix is the compact JSON array of
    ``["query", name, value]`` for every query parameter as sent (a repeated one once per value) and
    ``["header", name, value]`` for each of :data:`_DIGESTED_HEADERS` present, sorted; a JSON array escapes every
    newline, so the first one ends it and no body can pose as parameters. The parts are fed to one hash in turn, so a body
    up to the cap is hashed where it lies and never copied.
    """
    pairs = sorted([["query", name, value] for name, value in query] + [["header", name, headers[name]] for name in _DIGESTED_HEADERS if name in headers])
    digest = hashlib.sha256(json.dumps(pairs, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    digest.update(b"\n")
    digest.update(body)
    return digest.hexdigest()


def _scope(token: Caller | None) -> str:
    return _ANONYMOUS_SCOPE if token is None else scope_of(token.subject)


def scope_of(subject: str) -> str:
    """The scope the keys of the caller ``subject`` live under."""
    return hashlib.blake2s(subject.encode("utf-8"), digest_size=8).hexdigest()


def door_endpoint(request: Request) -> str | None:
    """The route ``request`` matched, as a key is bound to it: ``POST /v1/table/{id}/drop``; ``None`` before routing."""
    route = request.scope.get("route")
    return f"{request.method} {route.path_format}" if isinstance(route, APIRoute) else None


async def _digest_of(request: Request) -> str:
    """:func:`request_digest` of ``request``: the body its route declares, its query and its run headers."""
    route = request.scope.get("route")
    body = await request.body() if isinstance(route, APIRoute) and route.body_field is not None else b""
    context = {name: request.headers[name] for name in _DIGESTED_HEADERS if name in request.headers}
    return await run_in_threadpool(request_digest, body, query=tuple(request.query_params.multi_items()), headers=context)


def capture(name: str, obj: str | None) -> idempotency_records.Captured | None:
    """What a door retiring or moving the object ``obj`` (``table:<uuid>``) its ``name`` resolved to keeps on its claim.

    ``obj`` comes from the request's own resolution of the name, the one its authorization asked on, never from the
    request; ``None`` when the name holds nothing, which a resend's claim finds already kept.
    """
    return None if obj is None else idempotency_records.Captured(name=name, object=obj)


class AnsweredUnderTheKeyError(Exception):
    """A keyed resend whose key already answered a success, for a name that holds nothing any more: the request is
    answered that success where its authorization reads it (:func:`answer_from_the_key`), and changes nothing."""

    def __init__(self, answer: idempotency_records.Replay) -> None:
        super().__init__("answered under the caller's idempotency key")
        self.answer = answer


async def answer_from_the_key(_request: Request, exc: Exception) -> Response:
    """The success :class:`AnsweredUnderTheKeyError` carries, as the first attempt answered it.

    Raises:
        TypeError: ``exc`` is not an :class:`AnsweredUnderTheKeyError`, which no route registers this for.
    """
    if not isinstance(exc, AnsweredUnderTheKeyError):
        raise TypeError(f"answer_from_the_key answers AnsweredUnderTheKeyError, not {type(exc).__name__}")
    return JSONResponse(status_code=exc.answer.status, content=exc.answer.body)


async def captured_object(request: Request, *, subject: str, name: str) -> idempotency_records.KeyCapture | None:
    """The object ``subject``'s ``Idempotency-Key`` on ``request`` was first claimed on for ``name``, with the success it
    answered, for a request whose name holds nothing any more; ``None`` without a key, or for a row of another door, name
    or request.

    Read only by the router's authorization, and only when the name holds no object: where the key answered a success,
    the request is answered it (the first attempt was authorized, and the object's grants may have gone with it);
    otherwise the caller is asked the same rung on that object, which the catalog captured at the claim after the first
    attempt's authorization admitted it, so a caller holds no more than it held. Every failure reads as ``None``, so the
    refusal stays the one any missing name gets.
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
    """A claimed key, or the no-op a keyless caller gets.

    `replay` is the first attempt's answer when there is one. `intend` records what this attempt is about to change,
    `remember` stores this attempt's answer, and `fence` is where a row write looks for its own commit; each is a no-op
    without a key, so a door calls them unconditionally and reads the same on both paths.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    database: Database | None = None
    #: The key and this request's attempt at it; ``None`` without a key.
    held: idempotency_records.KeyAttempt | None = None
    #: How long the key's row outlives its last write.
    lifetime: timedelta = timedelta(0)
    replay: idempotency_records.Replay | None = None
    #: Set when this attempt took the key over from one that lapsed or failed unanswered: what that attempt intended and
    #: the object the key was first claimed on.
    taken_over: idempotency_records.TakenOver | None = None
    #: Set when this takeover was refused because whether the lost attempt's change landed cannot be told: the refusal
    #: gives no claim back, so the next resend takes the key over again and is judged the same.
    outcome_unknown: bool = False

    @property
    def mark(self) -> str | None:
        """What a door stamps on its commit under this key, so a takeover can find the commit (``None`` without a key)."""
        return None if self.held is None else f"{self.held.scope}/{self.held.key}"

    def fence(self) -> KeyFence | None:
        """Where a row write under this key looks for its own commit (``None`` without a key): at the versions its attempts
        planned, each recorded before its commit (:func:`idempotency_records.plan`). The record is filed, not committed as the
        request's change: the commit it precedes marks that."""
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
        """Record, before a JUDGED door changes anything, the evidence its change leaves and the answer it then gives.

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
        """Settle the claim of an attempt the door ended with ``exc``: a refusal (a 4xx of the spec's taxonomy), which the
        keyed doors raise before any write, gives it back, so the caller's corrected retry runs ([[LH-487]]); a fault, or
        anything else, ends its lease, since the write may have landed, so a resend takes the key over at once and judges
        what it finds. A takeover refused as of unknown outcome ends its lease too: giving the claim back would let the
        next resend run the door as a new request. So does a refusal raised after the door's change committed
        (`request_lease.ChangeLanded`), whose change the resend's judge finds landed."""
        if self.database is None or self.held is None:
            return
        refused_before_any_change = isinstance(exc, LanceNamespaceError) and not isinstance(exc, request_lease.ChangeLanded)
        if refused_before_any_change and not self.outcome_unknown and status_for(int(exc.code)) < 500:
            await idempotency_records.release(self.database, self.held)
        else:
            await idempotency_records.mark_lost(self.database, self.held)

    async def remember(self, status: int, response: BaseModel | JsonValue) -> None:
        """Store what this attempt answered. A no-op without a key, so a door calls it unconditionally.

        SERIALISES INSIDE THE GUARD, and that is not only a saved cycle: the keyless path is every
        existing caller and every unit test that drives a handler with a stand-in response object, so
        a `model_dump` outside the guard would make the seam's presence change behaviour for callers
        who never asked for it — which is exactly what a door-level opt-in must not do.
        """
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
    """Claim ``held``'s key for the operation ``binding`` names and the request ``digest`` names.

    The failures are translated to the spec's own vocabulary rather than a hand-picked status, per
    `rask-lance-catalog`: a key bound to another door or another object, or sent with another request, is the CALLER's
    mistake and correctable, so `InvalidInput` (400); an attempt still running is a conflict about the world, so
    `ConcurrentModification` (409), which is what a retrying client should see; a row whose capture or intent cannot be
    read is that conflict too, the outcome of whatever wrote it unknown, so the request changes nothing.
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
    """Renew ``held``'s lease every :data:`idempotency_records.RENEW_SECONDS` until cancelled, or until another attempt
    holds the key. A renewal that fails, however, is tried again at the next, and the lease outlasts two missed: the task
    ends only by its cancel or a takeover, so it never fails the request that awaits it at its end."""
    while True:
        await asyncio.sleep(idempotency_records.RENEW_SECONDS)
        try:
            if not await idempotency_records.renew(database, held):
                log.warning("idempotency_key_taken_over", extra={"key": str(held.key)})
                return
        except Exception as exc:  # noqa: BLE001 — a failed renewal is retried; the door it guards is not failed by it
            log.warning("idempotency_key_unrenewed", extra={"key": str(held.key), "error": f"{type(exc).__name__}: {str(exc)[:300]}"})


class KeyedDoor(BaseModel):
    """A keyed door's request: the key it was sent, and the claim :meth:`begin` makes for it.

    Built per request by :func:`keyed_door`, which renews the claim while the door runs and settles it by how the door
    ended (:meth:`Converge.ended`).
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    #: Where the keys are kept; ``None`` for a door driven without a key.
    database: Database | None = None
    #: The caller the key belongs to (:func:`_scope`).
    scope: str
    key: str | None
    #: The route the request matched (:func:`door_endpoint`), which the key is bound to.
    endpoint: str | None = None
    #: How long a key's row outlives its last write.
    lifetime: timedelta = timedelta(0)
    converge: Converge | None = None
    #: The request, whose body, query and run headers :meth:`begin` digests.
    _request: Request | None = PrivateAttr(default=None)
    #: The task renewing the claim while the door runs.
    _renewal: asyncio.Task[None] | None = PrivateAttr(default=None)

    def hold(self, request: Request) -> None:
        """Keep the request :meth:`begin` digests."""
        self._request = request

    async def begin(self, *, target: str, takeover: Takeover, captured: idempotency_records.Captured | None = None) -> Converge:
        """Claim the request's key for the door acting on ``target`` (:func:`_claim`), after the door's shape refusals.

        ``target`` is the canonical id of the object the door acts on (``fga_ids.canonical_object_id``), so the same key on
        another object is refused rather than answered with this one's response ([[LH-576]]); the same key sent with
        another request is refused too. ``captured`` is the object the door's name resolved to (:func:`capture`), kept on
        the claim, by which a resend whose name holds nothing any more is authorized (:func:`captured_object`).

        ``takeover`` is how a resend takes over from an attempt lost unanswered (:data:`Takeover`). A JUDGED door's is
        answered from what that attempt intended (:meth:`Converge.intend`) where the judge shows every piece of its
        evidence, and runs where any piece is missing or nothing was intended. A RERUN door runs again. Either is refused,
        its outcome unknown, where the name now names another object than the key was first claimed on, and so is an
        UNKNOWN door's, and a judge whose read fails. The refusal keeps the claim, its lease ended
        (:attr:`Converge.outcome_unknown`), so a later resend takes the key over again and is judged the same.
        """
        converge = await self._begin(target=target, qualifier="", captured=captured)
        taken = converge.taken_over
        if taken is None or converge.held is None:
            return converge
        if takeover == "unknown":
            raise self._refused_unknown(converge, converge.held.key)
        intent = taken.intent
        if takeover != "rerun" and intent is not None:
            try:
                landed = all([await takeover(evidence) for evidence in intent.evidence])
            except ServiceUnavailableError:
                raise
            except Exception as exc:  # noqa: BLE001 — evidence that cannot be read shows neither outcome
                raise self._refused_unknown(converge, converge.held.key) from exc
            if landed:
                await converge.remember(intent.answer.status, intent.answer.body)
                self.converge = converge.model_copy(update={"replay": intent.answer})
                return self.converge
        # Run again, unless the name now names another object than the key was first claimed on: the run would act on it.
        first = taken.captured
        if first is not None and captured is not None and captured.object != first.object:
            raise self._refused_unknown(converge, converge.held.key)
        return converge

    def _refused_unknown(self, converge: Converge, key: uuid.UUID) -> ConcurrentModificationError:
        """The refusal of a takeover whose lost attempt's outcome cannot be told, its claim marked so (:meth:`Converge.ended`)."""
        self.converge = converge.model_copy(update={"outcome_unknown": True})
        return _outcome_unknown(key)

    async def begin_write(self, *, target: str, qualifier: str) -> Converge:
        """:meth:`begin` for a row write, whose key also binds ``qualifier`` (its mode and ref) and whose takeover finds
        the lost attempt's commit by the key it stamps (:meth:`Converge.fence`)."""
        return await self._begin(target=target, qualifier=qualifier, captured=None)

    async def _begin(self, *, target: str, qualifier: str, captured: idempotency_records.Captured | None) -> Converge:
        if self.database is None or self.key is None or self.endpoint is None or self._request is None:
            self.converge = Converge()
            return self.converge
        held = idempotency_records.KeyAttempt(scope=self.scope, key=uuid.UUID(self.key), attempt=uuid.uuid4().hex)
        binding = idempotency_records.KeyBinding(endpoint=f"{self.endpoint}{qualifier}", target=target)
        digest = await _digest_of(self._request)
        self.converge = await _claim(self.database, held, binding=binding, digest=digest, captured=captured, lifetime=self.lifetime)
        if self.converge.replay is None:
            self._renewal = asyncio.create_task(_renewing(self.database, held), name=f"idempotency-renew-{held.key}")
        return self.converge

    def stop_renewing(self) -> None:
        """Stop renewing the claim without waiting, for a door that may not await anything more."""
        if self._renewal is not None:
            self._renewal.cancel()

    async def settle(self, exc: BaseException | None) -> None:
        """Stop renewing the claim, then settle it by ``exc``, the exception the door ended with (:meth:`Converge.ended`);
        a door that answered has recorded its answer already."""
        if self._renewal is not None:
            self._renewal.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._renewal
        if exc is not None and self.converge is not None and self.converge.replay is None:
            await self.converge.ended(exc)


async def keyed_door(
    request: Request, settings: SettingsDep, database: DatabaseDep, *, token: CurrentToken, idempotency_key: IdempotencyKeyHeader = None
) -> AsyncIterator[KeyedDoor]:
    """The door's :class:`KeyedDoor`, its claim renewed while the door runs and settled by how it ended ([[LH-487]]).

    A dependency with ``yield`` is handed the endpoint's exception at the ``yield`` (FastAPI 0.140.13), before the
    problem handlers answer it, so every keyed door settles its claim through this one place. FastAPI reads the body a
    door declares before it solves the door's dependencies, and ``Request.body`` keeps what it read, so
    :meth:`KeyedDoor.begin` digests the door's own bytes without reading the stream again; a door that declares no body
    has none read.
    """
    door = KeyedDoor(
        database=database,
        scope=_scope(token),
        key=idempotency_key,
        endpoint=door_endpoint(request),
        lifetime=timedelta(seconds=settings.idempotency_lifetime_seconds),
    )
    door.hold(request)
    try:
        yield door
    except asyncio.CancelledError:
        # A door cancelled (the shutdown drain's deadline) settles nothing it would have to await: it stops renewing, so
        # its lease ends within one LEASE and a resend takes the key over and judges what the door left.
        door.stop_renewing()
        raise
    except Exception as exc:
        # The door's own answer is what the caller is told; a claim the database does not settle is taken over past its lease.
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
