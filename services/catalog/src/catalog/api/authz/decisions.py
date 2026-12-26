"""One permission question, asked of OpenFGA, audited, and refused.

An unwired client and an OpenFGA outage both raise 503, so neither is ever read as an allow.
"""

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from lance_namespace import (
    NamespaceNotFoundError,
    PermissionDeniedError,
    ServiceUnavailableError,
    TableNotFoundError,
    UnauthenticatedError,
    UnsupportedOperationError,
)
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict, SkipValidation

from catalog.api import idempotency
from catalog.api.authz.context import AuthzContext
from catalog.api.authz.objects import resolve_rung, rung_label, standing_ancestors, trashed_at_or_above
from catalog.api.authz.rungs import UUID_KEYED
from catalog.api.dependencies import Resolver
from catalog.core import write_judge
from catalog.services import object_uuids
from lakehouse.governed import fga_ids, fga_reads
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.settings import FgaSettings
from lakehouse.records.trash import TrashRecord


__all__ = [
    "Authorization",
    "Right",
    "audit_refusal_of_any",
    "authorization",
    "check_both_recording_outage",
    "check_recording_outage",
    "holds_any",
    "record_undeclared",
    "refusal_of_absent",
    "refusal_of_any",
    "refuse_as_absent",
    "require_audited",
    "require_fga",
    "require_rung",
    "require_trashed",
    "require_wired",
    "wired",
]


log = logging.getLogger(__name__)


def record_undeclared(path: str, fga_type: str, suffix: str, *, user: str, obj: str) -> None:
    """Log and audit the refusal of a route no rung is declared for.

    The caller's 500 is redacted, so the ERROR line is where an operator finds which route it was.
    """
    log.error("undeclared_door", extra={"path": path, "fga_type": fga_type, "suffix": suffix})
    audit(AuditAction.AUTHZ, AuditOutcome.FAILURE, subject=user, resource=obj, reason="undeclared_door", suffix=suffix)


async def check_recording_outage(
    client: OpenFgaClient, *, user: str, relation: str, obj: str, context: Mapping[str, Any] | None = None, **recorded: str
) -> bool:
    """Whether `user` holds `relation` on `obj`. An outage is audited as a failure; the verdict is the caller's to audit.

    Args:
        client: The OpenFGA client.
        user: The caller's subject.
        relation: The relation asked.
        obj: The OpenFGA object.
        context: What a condition is evaluated against in place of now (`fga_reads.condition_context`).
        **recorded: Fields of the outage's audit record, over its defaults.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    try:
        return await fga_reads.check(client, user=user, relation=relation, obj=obj, context=context)
    except ServiceUnavailableError:
        audit(AuditAction.AUTHZ, AuditOutcome.FAILURE, relation=relation, subject=user, **{"resource": obj, **recorded, "reason": "authz_unavailable"})
        raise


async def check_both_recording_outage(
    client: OpenFgaClient, *, user: str, relations: tuple[str, str], obj: str, context: Mapping[str, Any] | None = None, **recorded: str
) -> tuple[bool, bool]:
    """Whether `user` holds each of `relations` on `obj`, asked in one call. An outage is audited once, under the first.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer both.
    """
    questions = {relation: fga_reads.CheckQuestion(fga_user=fga_ids.user_object(user), relation=relation, obj=obj) for relation in relations}
    try:
        held = await fga_reads.check_each(client, questions, context=None if context is None else dict(context))
    except ServiceUnavailableError:
        audit(AuditAction.AUTHZ, AuditOutcome.FAILURE, relation=relations[0], subject=user, **{"resource": obj, **recorded, "reason": "authz_unavailable"})
        raise
    return held[relations[0]], held[relations[1]]


def _named(obj: str, label: str | None) -> dict[str, str]:
    """The audit field that names a table or namespace, whose uuid tells nobody which one it was once it is gone."""
    kind = obj.partition(":")[0]
    return {kind: label.removeprefix(f"{kind}:")} if label is not None and kind in UUID_KEYED else {}


async def require_audited(
    client: OpenFgaClient,
    *,
    user: str,
    relation: str,
    obj: str,
    label: str | None = None,
    context: Mapping[str, Any] | None = None,
    beside: str | None = None,
    **recorded: str,
) -> bool | None:
    """Refuse unless `user` holds `relation` on `obj`, the decision audited.

    Args:
        client: The OpenFGA client.
        user: The caller's subject.
        relation: The relation asked.
        obj: The OpenFGA object.
        label: What the refusal names: a table's or namespace's name, so that it reads the same whether the name holds an
            object or not. The audit record then carries the name too.
        context: As in `check_recording_outage`.
        beside: A second relation to ask on `obj` in the same call. It decides nothing here, so it is not audited.
        **recorded: More fields of the audit record.

    Returns:
        Whether `user` holds `beside`; `None` when it was not asked.

    Raises:
        PermissionDeniedError: The caller does not hold the relation.
        ServiceUnavailableError: OpenFGA did not answer.
    """
    fields = {**_named(obj, label), **recorded}
    held_beside: bool | None = None
    if beside is None:
        allowed = await check_recording_outage(client, user=user, relation=relation, obj=obj, context=context, **fields)
    else:
        allowed, held_beside = await check_both_recording_outage(client, user=user, relations=(relation, beside), obj=obj, context=context, **fields)
    audit(AuditAction.AUTHZ, AuditOutcome.ALLOW if allowed else AuditOutcome.DENY, relation=relation, subject=user, resource=obj, **fields)
    if not allowed:
        log.info("access_denied", extra={"relation": relation, "object": obj})
        raise PermissionDeniedError(f"{relation} required on {label or obj}")
    return held_beside


def refusal_of_absent(*, user: str, relation: str, label: str, **recorded: str) -> PermissionDeniedError:
    """The refusal of `relation` on a name that holds no object, audited under the name with the fields `recorded`."""
    fields = {**_named(label, label), **recorded}
    audit(AuditAction.AUTHZ, AuditOutcome.DENY, relation=relation, subject=user, resource=label, reason="no_such_object", **fields)
    log.info("access_denied", extra={"relation": relation, "object": label})
    return PermissionDeniedError(f"{relation} required on {label}")


async def require_rung(
    client: OpenFgaClient,
    resolver: Resolver,
    *,
    user: str,
    rung: write_judge.Rung,
    context: Mapping[str, Any] | None = None,
    absent_succeeds: bool = False,
    beside: str | None = None,
    **recorded: str,
) -> str:
    """Refuse unless `user` holds `rung` on the object its name resolves to, and return that object.

    A name that holds no object is refused in the same words, so the refusal does not tell the two apart. A refusal on a
    name is told as `refuse_as_absent` tells it, whatever the relation; one on an OpenFGA id is always a 403.

    A repeat of a request under the same `Idempotency-Key` may come after its first attempt dropped, deregistered or
    renamed the object. It is asked the rung on the object the first attempt acted on, so a caller whose grants were
    revoked since is refused. An object that holds no tuple any more, as after a deregister, can be asked nothing, and the
    repeat is given the first attempt's answer.

    Args:
        client: The OpenFGA client.
        resolver: The request's name resolver.
        user: The caller's subject.
        rung: The relation, and the object or the name it is asked on.
        context: As in `check_recording_outage`. Not used for a name in the trash.
        absent_succeeds: Whether the endpoint answers a not found with success. One raised for a name that holds no object
            is then no refusal, and is not audited; one that hides an object the caller may not act on is.
        beside: A second relation the endpoint will need on the same object, asked in the same call and its answer left on
            `resolver` (`Resolver.answered`). Not asked for a name in the trash.
        **recorded: More fields of the audit record.

    Raises:
        PermissionDeniedError: The caller does not hold the rung, or the name holds no object.
        TableNotFoundError: As in `refuse_as_absent`.
        NamespaceNotFoundError: As in `refuse_as_absent`.
        ServiceUnavailableError: OpenFGA did not answer.
        UnidentifiedTableError: The first attempt under the key acted on a table no uuid identifies.
        AnsweredUnderTheKeyError: The first attempt under the key succeeded and its object holds no tuple; carries the
            answer to give.
    """
    label = rung_label(rung)
    if not isinstance(rung.on, str) and rung.on.in_trash:
        segments = list(rung.on.segments)
        trashed = await resolver.trashed(rung.on.kind, segments)
        if trashed:
            return await require_trashed(client, resolver, user=user, relation=rung.relation, named=rung.on, label=label, trashed=trashed, **recorded)
        resolver.admit_trashed(rung.on.kind, segments, [])
    obj = await resolve_rung(resolver, rung)
    if obj is None and not isinstance(rung.on, str):
        segments = list(rung.on.segments)
        claim = await idempotency.captured_object(resolver.request, subject=user, name=fga_ids.canonical_object_id(segments))
        obj = None if claim is None else claim.object
        if obj is not None and obj == fga_ids.addressed_object(rung.on.kind, segments):
            # The first attempt acted on a table no uuid identifies, so the key holds its name.
            raise object_uuids.UnidentifiedTableError(segments)
        if claim is not None and claim.answer is not None and not (await fga_reads.read_tuples(client, obj=claim.object, page_size=1))[0]:
            named = _named(claim.object, label)
            audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation=rung.relation, subject=user, resource=claim.object, reason="answered_under_key", **named)
            audit(AuditAction.IDEMPOTENT_REPLAY, AuditOutcome.SUCCESS, subject=user, resource=claim.object, **named)
            raise idempotency.AnsweredUnderTheKeyError(claim.answer)
        if obj is None and absent_succeeds:
            await refuse_as_absent(client, resolver, user=user, named=rung.on, asked=[])
            raise refusal_of_absent(user=user, relation=rung.relation, label=label, **recorded)
    try:
        if obj is None:
            raise refusal_of_absent(user=user, relation=rung.relation, label=label, **recorded)
        resolver.keep_answer(
            beside, obj, await require_audited(client, user=user, relation=rung.relation, obj=obj, label=label, context=context, beside=beside, **recorded)
        )
    except PermissionDeniedError:
        if not isinstance(rung.on, str):
            await refuse_as_absent(client, resolver, user=user, named=rung.on, asked=[] if obj is None else [obj])
        raise
    return obj


async def require_trashed(
    client: OpenFgaClient,
    resolver: Resolver,
    *,
    user: str,
    relation: str,
    named: write_judge.Named,
    label: str,
    trashed: list[TrashRecord],
    **recorded: str,
) -> str:
    """Ask `relation` on each of `trashed`, admit those the caller holds it on to `resolver`, and return one of them.

    Several dropped objects may have had one name, each with grants of its own. The endpoint sees only the admitted ones,
    so the uuids it lists to choose from name nothing the caller holds no grant on. Each admitted one is audited, and the
    others only where none is admitted, as one denial. `recorded` is as in `require_rung`.

    Raises:
        PermissionDeniedError: The caller holds the relation on none of them.
        TableNotFoundError: As in `refuse_as_absent`.
        NamespaceNotFoundError: As in `refuse_as_absent`.
        ServiceUnavailableError: OpenFGA did not answer.
    """
    objects = {fga_ids.object_of(named.kind, record.uuid): record for record in trashed}
    allowed = await fga_reads.batch_check(client, user=user, relation=relation, objects=sorted(objects))
    fields = {named.kind: fga_ids.canonical_object_id(list(named.segments)), **recorded}
    admitted = {obj: record for obj, record in objects.items() if allowed.get(obj, False)}
    for obj in sorted(admitted):
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation=relation, subject=user, resource=obj, **fields)
    resolver.admit_trashed(named.kind, list(named.segments), list(admitted.values()))
    if not admitted:
        about = fga_ids.addressed_object(named.kind, list(named.segments))
        audit_refusal_of_any(user=user, doors=[Right(relation=relation, obj=obj) for obj in sorted(objects)], about=about, **fields)
        log.info("access_denied", extra={"relation": relation, "object": label})
        await refuse_as_absent(client, resolver, user=user, named=named, asked=sorted(objects))
        raise PermissionDeniedError(f"{relation} required on {label}")
    return next(iter(admitted))


class Right(BaseModel):
    """One relation on one OpenFGA object, or on any object of a type where `obj` is the type alone."""

    model_config = ConfigDict(frozen=True)

    relation: str
    obj: str


async def holds_any(client: OpenFgaClient, *, user: str, doors: Sequence[Right]) -> bool:
    """Whether the caller holds one of `doors`. The first one held is audited.

    A "no" is not audited: the caller of this function may still admit the request, and calls `refusal_of_any` if not.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer about one of them.
    """
    for door in doors:
        if await check_recording_outage(client, user=user, relation=door.relation, obj=door.obj):
            audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation=door.relation, subject=user, resource=door.obj)
            return True
    return False


class _Refusal(BaseModel):
    """How a refusal is told: the audit record's fields, the log line's, and the answer's words."""

    model_config = ConfigDict(frozen=True)

    audited: dict[str, str]
    logged: dict[str, str]
    words: str


def _refusal(doors: Sequence[Right], *, about: str) -> _Refusal:
    """The refusal of a caller who holds none of `doors`: one right is named by itself, and several as a choice."""
    if len(doors) == 1:
        relation, obj = doors[0].relation, doors[0].obj
        return _Refusal(audited={"relation": relation, "resource": obj}, logged={"relation": relation, "object": obj}, words=f"{relation} required on {obj}")
    wanted = " or ".join(f"{door.relation} on {door.obj}" for door in doors)
    return _Refusal(
        audited={"any_of": ",".join(f"{door.relation}@{door.obj}" for door in doors), "resource": about},
        logged={"relation": "any_of", "object": wanted},
        words=f"one of [{wanted}] required",
    )


def audit_refusal_of_any(*, user: str, doors: Sequence[Right], about: str, **recorded: str) -> None:
    """Audit one denial of a request that any of `doors` would have admitted.

    Args:
        user: The caller's subject.
        doors: The rights asked.
        about: What the request is about, recorded as the resource where there are several doors.
        **recorded: More fields of the audit record.
    """
    audit(AuditAction.AUTHZ, AuditOutcome.DENY, subject=user, **_refusal(doors, about=about).audited, **recorded)


def refusal_of_any(*, user: str, doors: Sequence[Right], about: str) -> PermissionDeniedError:
    """The refusal of a caller who holds none of `doors`, audited as `audit_refusal_of_any` audits it."""
    audit_refusal_of_any(user=user, doors=doors, about=about)
    refusal = _refusal(doors, about=about)
    log.info("access_denied", extra=refusal.logged)
    return PermissionDeniedError(refusal.words)


def require_wired(client: OpenFgaClient | None) -> OpenFgaClient:
    """The client, or a `ServiceUnavailableError` where authorization is on and none is wired."""
    if client is None:
        raise ServiceUnavailableError("authorization service is not available")
    return client


def wired(settings: FgaSettings, client: OpenFgaClient | None) -> OpenFgaClient | None:
    """The client to write and read grants with, `None` only where the settings turn authorization off.

    A caller that read a missing client as "off" would, where the client failed to build, silently leave a new object
    without an owner, or keep a dropped object's grants.

    Raises:
        ServiceUnavailableError: Authorization is on and no client is wired.
    """
    return require_wired(client) if settings.fga_enabled else None


def require_fga(settings: FgaSettings, client: OpenFgaClient | None, *, feature: str) -> OpenFgaClient:
    """The client, for an endpoint that has nothing to answer where authorization is off.

    Raises:
        UnsupportedOperationError: Authorization is off; the message names `feature`.
        ServiceUnavailableError: Authorization is on and no client is wired.
    """
    if not settings.fga_enabled:
        raise UnsupportedOperationError(f"{feature} requires OpenFGA (this stack runs auth-off)")
    return require_wired(client)


class Authorization(BaseModel):
    """The wired client and the subject a request is decided for."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    client: SkipValidation[OpenFgaClient]
    subject: str

    async def require(self, relation: str, obj: str, *, label: str | None = None, **recorded: str) -> None:
        """Refuse as `require_audited` does unless the subject holds `relation` on `obj`."""
        await require_audited(self.client, user=self.subject, relation=relation, obj=obj, label=label, context=None, **recorded)

    async def batch_check(self, relation: str, objects: Sequence[str], *, lists: fga_reads.SightLists | None = None) -> dict[str, bool]:
        """Whether the subject holds `relation` on each of `objects`; `lists` is `fga_reads.check_each`'s."""
        return await fga_reads.batch_check(self.client, user=self.subject, relation=relation, objects=list(objects), lists=lists)


def authorization(context: AuthzContext) -> Authorization | None:
    """The client and the subject a decision is asked with, `None` only with FGA off, when every decision allows.

    Raises:
        ServiceUnavailableError: FGA is on and unwired.
        UnauthenticatedError: FGA is on and nobody is signed in.
    """
    if not context.settings.fga_enabled:
        return None
    wired = require_wired(context.client)
    if context.token is None:
        raise UnauthenticatedError("authentication required")
    return Authorization(client=wired, subject=context.token.subject)


async def refuse_as_absent(client: OpenFgaClient, resolver: Resolver, *, user: str, named: write_judge.Named, asked: Sequence[str]) -> None:
    """Refuse as not found, to a caller who can see something above the name; otherwise return.

    The caller of this function raises its 403 when this returns. The 404 is the same for a name that holds nothing and for
    an object the caller cannot see: telling the two apart would name every object the listings hide. A caller who sees the
    object is told which permission is missing, and one who sees nothing above the name is told nothing about it.

    Args:
        client: The OpenFGA client.
        resolver: The request's name resolver.
        user: The caller's subject.
        named: The table or namespace the request names.
        asked: The OpenFGA objects the refused permission was asked on; empty for a name that holds none.

    Raises:
        TableNotFoundError: The request named a table.
        NamespaceNotFoundError: The request named a namespace.
    """
    segments = list(named.segments)
    if not await _hidden_beneath_what_is_seen(client, resolver, user=user, named=named, asked=asked):
        return
    absent = TableNotFoundError if named.kind == "table" else NamespaceNotFoundError
    raise absent(f"{named.kind} {fga_ids.canonical_object_id(segments)!r} not found")


async def _hidden_beneath_what_is_seen(client: OpenFgaClient, resolver: Resolver, *, user: str, named: write_judge.Named, asked: Sequence[str]) -> bool:
    """Whether a refused caller may be answered that the name holds nothing, which is said alike of an object hidden from it.

    True only where both of these hold:

    - The caller holds `can_get_metadata` on a namespace or warehouse above the name, at any depth, or on an object
      dropped into the trash at the name or above it. Every standing ancestor is asked: stopping at a hidden one would
      answer names beneath it differently from names beneath an absent one.
    - The caller sees neither what the name holds now nor any of `asked`, which a dropped object may be.

    False when OpenFGA or the trash does not answer.
    """
    segments = list(named.segments)
    try:
        live = await resolver.object(named.kind, segments)
        if await _reads_any(client, user=user, objects=sorted({*asked, *([] if live is None else [live])})):
            return False
        # The trash is asked last: it is a read of every record.
        return await _reads_any(client, user=user, objects=await standing_ancestors(resolver, segments)) or await _reads_any(
            client, user=user, objects=await trashed_at_or_above(resolver, named.kind, segments)
        )
    except ServiceUnavailableError:
        return False
    except OSError, ValueError:
        log.warning("refused_read_trash_unreadable", extra={"object": fga_ids.canonical_object_id(segments)}, exc_info=True)
        return False


async def _reads_any(client: OpenFgaClient, *, user: str, objects: list[str]) -> bool:
    """Whether `user` holds `can_get_metadata` on any of `objects`."""
    if not objects:
        return False
    allowed = await fga_reads.batch_check(client, user=user, relation="can_get_metadata", objects=objects)
    return any(allowed.get(obj, False) for obj in objects)
