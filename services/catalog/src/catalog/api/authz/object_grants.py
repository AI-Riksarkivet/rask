"""An object's grants over its life, from its create to its removal."""

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Collection, Coroutine, Sequence
from functools import partial
from typing import Any, Literal

import anyio.from_thread
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ConcurrentModificationError, InvalidInputError, LanceNamespace, ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, Field

from catalog.api.authz.context import AuthzContext
from catalog.api.authz.decisions import Authorization, authorization, wired
from catalog.api.authz.objects import GovernedObject, namespace_parent, owned_object, parent_object_of, trashed_among
from catalog.api.authz.rungs import moves_namespace
from catalog.api.dependencies import Resolver, app_wire
from catalog.api.security import Caller
from catalog.core.config import Settings
from catalog.services import cascade_fences, namespace_judgements, object_endings, object_uuids
from catalog.services.grant_reconcile import Judgement
from catalog.services.tables import creation, rename
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.door_caller import caller_subject
from lakehouse.governed.machine_identity import ServicePrincipal
from lakehouse.governed.settings import FgaSettings
from lakehouse.governed.subjects import is_person_subject
from lakehouse.problems.ns_errors import PartiallyAppliedError


__all__ = [
    "GhostEnding",
    "GhostTrees",
    "GrantsBeforeWrite",
    "ParentChangedError",
    "complete_namespace_arrival",
    "end_removed_subtree",
    "name_namespace_child",
    "orphaned_children",
    "parent_edge_mover",
    "project_admin_for",
    "read_ghost_trees",
    "require_no_cascade_above",
    "require_parent_as_authorized",
    "revoke_expired_object",
    "revoke_ownership",
    "revoke_removed_object",
    "seed_before_write",
    "seed_namespace_before_write",
    "seed_ownership",
    "seed_project_admin",
    "take_back_seed",
    "take_back_unless_namespace_stands",
    "undo_a_create_whose_parent_is_unread",
    "undo_then_take_back",
    "write_registry_edges",
]


log = logging.getLogger(__name__)


def project_admin_for(token: Caller | None, named: str | None) -> str | None:
    """The subject seeded as admin of a project ``token`` creates: the person creating it, or the person
    a machine names. ``None`` only for an unauthenticated stack, where nothing is seeded.

    A MACHINE NEVER ADMINISTERS A TENANT (LH-433, the 2026-09-10 ruling ``seed_ownership`` applies to
    tables). A project has no parent to own it transitively, so a machine-created project would be left
    with no admin; the machine names the person instead (ADR 0143's provisioning operator knows the
    tenant's owner). The name must be a person: not a userset or wildcard, and not a service account's subject
    (``is_person_subject``). The caller's own type is judged by how it was proved, never by its name.
    """
    if not isinstance(token, ServicePrincipal):
        if named is not None:
            raise InvalidInputError("`admin` is named only by a machine creating a project; a person creating one is its admin")
        return token.subject if token is not None else None
    if named is None:
        raise InvalidInputError("a machine creating a project names the person who administers it in `admin`")
    if not is_person_subject(named):
        raise InvalidInputError(f"`admin` must name a person; {named!r} is not one")
    return named


async def seed_project_admin(
    client: OpenFgaClient | None,
    settings: FgaSettings,
    actor: str | None,
    *,
    project: str,
    admin: str | None,
) -> bool:
    """Grant ``admin`` (from :func:`project_admin_for`) on the new ``project:<id>`` — the tuple that makes
    a tenant self-sustaining (every later warehouse/namespace/table grant cascades from it). ``actor``,
    the caller or the declaration, is recorded as its writer.

    Written by ``POST /management/v1/projects`` in the same operation as the registry record, which is the whole
    point of Decision 1: existence and permission are minted together and cannot drift. Idempotent —
    ``write_tuples`` swallows duplicate writes on a create retry. Returns True when the tuple was
    actually written, so the caller audits a grant that really happened (never one an FGA-off stack
    silently skipped)."""
    if not (settings.fga_enabled and actor is not None and client is not None and admin is not None):
        return False
    await fga_writes.write_tuples(  # noqa: TID251
        client,
        [fga_writes.ClientTuple(user=fga_ids.user_object(admin), relation="admin", object=fga_ids.project_object(project))],
        actor=actor,
        origin="project_create",
    )
    return True


async def seed_ownership(
    context: AuthzContext,
    *,
    resolver: Resolver,
    resource: str,
    segments: list[str],
    uuid: str,
) -> None:
    """Grant the creator ``owner`` and the link to its parent on the table ``table:<uuid>`` its door brings into being.

    The object is keyed by the uuid the create minted (ADR 0173 §8, [[LH-524]]), so no tuple an earlier object at the
    same name left can reach it: a table dropped and created again under that name is another uuid.

    FOR AN OBJECT THIS REQUEST BRINGS INTO BEING, and for no other: granting ``owner`` on a table the request only
    found (an ExistOk that kept it, its owner's Overwrite) would seize another caller's table. A table's door seeds it
    before the table is written (:func:`seed_before_write`, [[LH-588]]), and a door that finds the table standing writes
    no grant.

    No-op when FGA is off or the request is unauthenticated, and a 503 when FGA is on with no client wired, so a
    door calls it unconditionally with one line. Who owns what a create makes is decided here and in
    :func:`seed_namespace_before_write`, and nowhere else. The ``parent`` edge names :func:`parent_object_of`.
    """
    if context.token is None or (client := wired(context.settings, context.client)) is None:
        return
    # A MACHINE DOES NOT OWN WHAT IT REGISTERS (owner ruling 2026-09-10, zero trust). A service principal
    # registering its own output would become that table's owner, keeping `can_drop`, `can_deregister`,
    # `can_restore` and `manage_grants` on every governed table of every tenant it ever wrote to.
    #
    # THE TABLE IS NOT LEFT UNOWNED. `warehouse.owner: … or admin from project` →
    # `namespace.owner: … or owner from parent` → `table.owner: … or owner from parent`, so the
    # project's admin already owns it transitively — which is what makes this a withdrawal rather than
    # an orphaning, and is why the parent edge below is still written unconditionally. Pinned against
    # the real evaluator in `model.fga.yaml`, not argued from the model text.
    #
    # THE PRINCIPAL'S TYPE IS THE DISCRIMINATOR, never a name pattern: a verifier builds a `ServicePrincipal`
    # only for a machine it proved, a service account or a Dex client signed in for itself (ADR 0181), so the
    # question is answered by how the caller was proved, not by what its subject is called — a name test
    # drifts the moment a service is renamed.
    await fga_writes.grant_on_create(  # noqa: TID251
        client,
        owner=None if isinstance(context.token, ServicePrincipal) else context.token.subject,
        obj=owned_object(resource, uuid),
        actor=context.token.subject,
        origin="create",
        parent_object=await parent_object_of(resolver, context.settings, resource, segments=segments),
    )


async def seed_before_write(context: AuthzContext, *, resolver: Resolver, segments: list[str], uuid: str) -> None:
    """:func:`seed_ownership` for the table ``uuid`` its door minted and is about to write: its grants stand before the
    table does ([[LH-588]]), so no table stands without them.

    A process killed between the two writes leaves the grants alone, which the drift repair revokes as a ghost's once
    no table's row records their uuid (:func:`catalog.services.grant_reconcile.row_refusal`). A seed
    that fails is taken back before its error is raised, so a grant whose answer OpenFGA lost leaves nothing either.
    """
    try:
        await seed_ownership(context, resolver=resolver, resource="table", segments=segments, uuid=uuid)
    except Exception:
        await take_back_seed(context, segments=segments, uuid=uuid, reason="grant_failed")
        raise


async def seed_namespace_before_write(context: AuthzContext, *, resolver: Resolver, segments: list[str], uuid: str) -> None:
    """Grant the creator ``owner`` of the namespace ``uuid`` its door minted and is about to write, and the ``parent``
    edge it inherits through, so no namespace stands without them ([[LH-585]]).

    Every ``namespace`` relation resolves through a direct tuple or ``from parent``, so one standing with no tuple is
    invisible to its creator and its project's admin alike, while its name refuses every retry. A machine owns no
    namespace it creates (:func:`seed_ownership`). The inverse ``child`` edge waits until the namespace stands
    (:func:`name_namespace_child`): it is the one tuple that confers something on the parent's side, so what a door
    killed between its two writes leaves behind, on a uuid no object holds, grants nothing to anyone. A seed that fails
    is taken back before its error is raised.
    """
    if context.token is None or (client := wired(context.settings, context.client)) is None:
        return
    try:
        await fga_writes.grant_before_arrival(  # noqa: TID251
            client,
            owner=None if isinstance(context.token, ServicePrincipal) else context.token.subject,
            obj=fga_ids.namespace_object(uuid),
            actor=context.token.subject,
            origin="create",
            parent_object=await namespace_parent(resolver, context.settings, segments),
        )
    except Exception:
        await take_back_seed(
            AuthzContext(client=client, settings=context.settings, token=context.token),
            segments=segments,
            uuid=uuid,
            reason="grant_failed",
            resource="namespace",
        )
        raise


async def name_namespace_child(context: AuthzContext, *, resolver: Resolver, segments: list[str], uuid: str) -> None:
    """Name the namespace ``uuid`` a child of its parent, now that it stands there: the end of its create.

    The namespace exists by now, owned and inheriting, so an outage here is logged at ERROR and raised over nothing:
    it is then named a child of no parent, which costs whoever holds a rung only beneath it the sight of the namespaces
    above, and which its parent's listing covers for a removal.
    """
    if context.token is None or (client := wired(context.settings, context.client)) is None:
        return
    try:
        await complete_namespace_arrival(client, context.settings, resolver=resolver, segments=segments, uuid=uuid, actor=context.token.subject)
    except ServiceUnavailableError as exc:
        obj = fga_ids.namespace_object(uuid)
        log.error("namespace_arrival_not_settled", extra={"object": obj, "name": fga_ids.canonical_object_id(segments), "error": str(exc)})


async def complete_namespace_arrival(  # noqa: PLR0913 — the edge's two ends and who writes it
    client: OpenFgaClient, settings: FgaSettings, *, resolver: Resolver, segments: list[str], uuid: str, actor: str
) -> None:
    """Write the ``child`` edge naming the namespace ``uuid``, standing at ``segments``, a child of its parent, as ``actor``;
    an edge already there is kept. The end of a namespace's create, by its door or, for a door that stopped after its
    write, by whoever judges the create landed (`catalog.services.announcement_intents.NamespaceCreated`).

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    parent = await namespace_parent(resolver, settings, segments)
    await fga_writes.name_child(client, obj=fga_ids.namespace_object(uuid), parent=parent, actor=actor, origin="create")  # noqa: TID251


async def take_back_created(settings: Settings, client: OpenFgaClient | None, *, obj: str, actor: str) -> None:
    """Revoke every tuple a create wrote on the project or warehouse ``obj``, whose row the database did not keep.

    Best effort, and never raised: the caller is answering the failure that brought it here. A tuple left behind names an
    object no row holds, which the drift repair revokes. ``actor`` is who made the create, the declaration included.
    """
    if (authz := wired(settings, client)) is None:
        return
    try:
        await fga_writes.revoke_object_tuples(authz, obj, actor=actor, origin="create")  # noqa: TID251
    except Exception as exc:  # noqa: BLE001 — the create's own failure is what the caller is told
        log.warning("seed_not_taken_back", extra={"object": obj, "error": str(exc)[:300]})


async def take_back_seed(
    context: AuthzContext,
    *,
    segments: list[str],
    uuid: str,
    reason: str,
    resource: Literal["table", "namespace"] = "table",
) -> None:
    """Revoke what :func:`seed_before_write` wrote for the ``resource`` ``uuid``, whose door wrote no object under it.

    Best effort, and never raised: the caller is answering the failure that brought it here. Grants left behind are a
    ghost's, which the drift repair revokes once nothing keeps them (``grant_reconcile.judging``); a namespace's
    name a uuid no object holds and no ``child`` edge, so they grant nothing meanwhile.
    """
    try:
        await revoke_ownership(context, obj=owned_object(resource, uuid), origin="create")
    except Exception as exc:  # noqa: BLE001 — the door's own failure is what the caller is told
        log.warning("seed_not_taken_back", extra={"object": fga_ids.canonical_object_id(segments), "uuid": uuid, "reason": reason, "error": str(exc)[:300]})


async def take_back_unless_namespace_stands(ns: LanceNamespace, context: AuthzContext, *, segments: list[str], uuid: str, reason: str) -> None:
    """Take back the grants written for the namespace ``uuid``, whose create door is failing or kept another namespace,
    unless the namespace stands under ``segments``: a create whose answer the store lost may have landed, and a namespace
    never stands without its grants ([[LH-585]]). An answer that cannot be read is read on the side that keeps them.
    """
    try:
        standing = await run_in_threadpool(object_uuids.resolve_namespace_uuid, ns, segments)
    except Exception as exc:  # noqa: BLE001 — an unreadable answer may be the namespace standing
        log.warning("namespace_standing_unread", extra={"namespace": fga_ids.canonical_object_id(segments), "uuid": uuid, "error": str(exc)[:300]})
        return
    if standing != uuid:
        await take_back_seed(context, segments=segments, uuid=uuid, reason=reason, resource="namespace")


class ParentChangedError(ConcurrentModificationError):
    """A create's parent namespace was dropped or replaced between the request's authorization and its write.

    A conflict of its own kind, so a door that reads a conflict on its table as a race it lost to another create of the
    same name (an ExistOk) never reads this one so: the table such a door would keep is in a namespace its caller was
    not judged on.
    """


async def undo_a_create_whose_parent_is_unread(
    context: AuthzContext,
    *,
    resource: Literal["table", "namespace"],
    segments: list[str],
    uuid: str,
    undo: Callable[[], Awaitable[None]],
    remedy: str,
) -> None:
    """Take back the ``resource`` a door recorded and could not confirm in the namespace it was authorized on
    (:func:`require_parent_as_authorized` refused it, or could not read the parent), for the door to raise what stopped it.

    Raises:
        PartiallyAppliedError: The undo failed, so the object stands, with its grants, where nobody confirmed it belongs: a
            retry would meet it as already there, so the answer names it and its remedy.
    """
    if await undo_then_take_back(context, segments=segments, uuid=uuid, undo=undo, reason="parent_unconfirmed", resource=resource):
        return
    name = fga_ids.canonical_object_id(segments)
    raise PartiallyAppliedError(
        f"the {resource} {name} was recorded, its parent namespace could not be confirmed as the one authorized, and it could not be removed",
        extensions={resource: name, "recorded": True, "remedy": remedy},
    )


async def require_parent_as_authorized(
    ns: LanceNamespace, settings: FgaSettings, client: OpenFgaClient | None, *, resolver: Resolver, resource: str, segments: list[str]
) -> None:
    """Refuse a create whose parent namespace is not the one the request was authorized on, asked once the backend
    has recorded the new object ([[LH-585]]).

    The router authorizes a create on its parent's uuid and the backend records the object by name, so a namespace
    dropped and created again between the two would receive an object its caller was never judged on, hanging off a
    ``parent`` edge to a namespace that is gone. The reading is made after the write because a namespace holding the
    new object is not dropped without it, so no drop can follow the reading. A parent that is a warehouse is its
    id, which no re-create changes. With FGA off nothing was authorized, and nothing is asked.

    Raises:
        ParentChangedError: The parent's name holds another namespace, or none; the caller's door undoes what it
            recorded, as it does when the parent cannot be read at all.
    """
    parent = segments[:-1]
    if wired(settings, client) is None or len(parent) < 2:
        return
    authorized = await resolver.namespace_uuid(parent)
    standing = await run_in_threadpool(object_uuids.resolve_namespace_uuid, ns, parent)
    if standing != authorized:
        log.warning(
            "create_refused_parent_changed",
            extra={"object": fga_ids.canonical_object_id(segments), "resource": resource, "authorized": authorized, "standing": standing},
        )
        raise ParentChangedError(
            f"namespace {fga_ids.canonical_object_id(parent)} was dropped or replaced while {resource} {fga_ids.canonical_object_id(segments)} was being created; retry"
        )


async def require_no_cascade_above(resolver: Resolver, *, resource: str, segments: list[str]) -> None:
    """Refuse a create recorded under a namespace a cascade is dropping (:mod:`catalog.services.cascade_fences`), asked
    once the backend has recorded the object, as its parent is: a cascade commits its fence before it lists, so an
    object this reading finds unfenced was recorded before the cascade listed, and is among what it drops.

    Raises:
        ConcurrentModificationError: A namespace above the object is being dropped; the caller's door undoes what it
            recorded.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    above: list[str] = []
    for depth in range(2, len(segments)):
        try:
            uuid = await resolver.namespace_uuid(segments[:depth])
        except object_uuids.UnidentifiedObjectError:
            continue
        if uuid is not None:
            above.append(uuid)
    await cascade_fences.require_unfenced(app_wire(resolver.request, "database", Database), above, resource=resource, segments=segments)


async def undo_then_take_back(
    context: AuthzContext,
    *,
    segments: list[str],
    uuid: str,
    undo: Callable[[], Awaitable[None]],
    reason: str,
    resource: Literal["table", "namespace"] = "table",
) -> bool:
    """Undo the ``resource`` ``uuid`` its door brought into being and is about to fail for, then take its grants back;
    whether the undo went through.

    The object first, its grants once it is gone ([[LH-588]]): an undo that fails leaves the object standing, and it
    keeps its grants, so it never stands without them; the failure is logged for the operator and answered ``False``.
    Never raised: the caller is answering the failure that brought it here.
    """
    name = fga_ids.canonical_object_id(segments)
    try:
        await undo()
    except Exception as undo_exc:  # noqa: BLE001 — the door's own failure is what the caller is told
        log.error("create_compensation_failed", extra={"object": name, "resource": resource, "reason": reason, "error": str(undo_exc)[:300]})
        return False
    log.warning("create_compensated", extra={"object": name, "resource": resource, "reason": reason})
    await take_back_seed(context, segments=segments, uuid=uuid, reason=reason, resource=resource)
    return True


class GrantsBeforeWrite:
    """The ``before_register`` a create or declare door hands :func:`tables.creation.declare_table`: called on the backend
    write's worker thread with the uuid the declaration minted and claimed and the location it claimed, it writes the
    table's grants on the request's event loop (:func:`seed_before_write`) and remembers whose they are and where that
    table lives. :meth:`parent_as_authorized` is the door's ``after_register``.
    """

    def __init__(self, context: AuthzContext, *, resolver: Resolver, segments: list[str]) -> None:
        self._context = context
        self._resolver = resolver
        self._segments = segments
        #: The table the grants were written for, and its location, once they were.
        self.uuid: str | None = None
        self._location: str | None = None

    def __call__(self, uuid: str, location: str) -> None:
        anyio.from_thread.run(
            partial(
                seed_before_write,
                self._context,
                resolver=self._resolver,
                segments=self._segments,
                uuid=uuid,
            )
        )
        self.uuid, self._location = uuid, location

    def parent_as_authorized(self, ns: LanceNamespace) -> None:
        """:func:`require_parent_as_authorized` and :func:`require_no_cascade_above` for the table, from the backend
        write's worker thread."""
        anyio.from_thread.run(
            partial(
                require_parent_as_authorized,
                ns,
                self._context.settings,
                self._context.client,
                resolver=self._resolver,
                resource="table",
                segments=self._segments,
            )
        )
        anyio.from_thread.run(partial(require_no_cascade_above, self._resolver, resource="table", segments=self._segments))

    async def take_back(self, *, reason: str) -> None:
        """Take back the grants written, the door having undone the table they were written for."""
        if self.uuid is not None:
            await take_back_seed(self._context, segments=self._segments, uuid=self.uuid, reason=reason)

    async def take_back_unless_kept(self, kept: str | None) -> None:
        """Take back the grants written for a table the door did not keep: ``kept`` is the uuid of the table the door
        answers for, another table's when it found one standing under the name."""
        if self.uuid != kept:
            await self.take_back(reason="not_kept")

    async def take_back_unless_standing(self, ns: LanceNamespace) -> None:
        """Take back the grants written for a table that does not stand, its door having failed. One that stands, its
        door having failed after the backend recorded it and its undo having failed too, keeps them, so it never stands
        without them."""
        if self._location is None or await run_in_threadpool(creation.stands_at, ns, self._segments, self._location):
            return
        await self.take_back(reason="not_written")


async def _parents_of(authz: Authorization, obj: str) -> list[str]:
    """The objects ``obj``'s ``parent`` edges name, sorted: one for an object any door left."""
    return sorted(held.user for held in await fga_reads.read_object_tuples(authz.client, obj) if held.relation == "parent")


async def _leave_source(authz: Authorization, *, obj: str, source: str, destination: str) -> None:
    """Move ``obj``'s ``parent`` edge from namespace ``source`` to ``destination``, before its name moves ([[LH-568]]).

    Every grant stays on ``obj``, the table's uuid ([[LH-524]]). Only where the table inherits from moves, as it would
    for a table created in ``destination``, and that edge moves in one Write (``fga_writes.move_parent``): the table at no
    moment inherits from both namespaces or from neither. Its ``child`` edge on ``source`` is then taken away, and none
    is written on ``destination`` until the table is named there (:func:`_arrive_at_destination`): a namespace's
    removal ends every object its ``child`` edges name (:func:`end_removed_subtree`), and a table between its two names
    is in neither namespace's listing, so one named a child of either could be ended while it lives.

    A move that does not commit found the edge elsewhere than ``source`` alone, and is settled on what stands
    (:func:`_settle_an_unmoved_edge`): an earlier move into ``destination`` that went no further is finished here, and
    anything else refuses the rename before it moves the table. When OpenFGA gives no answer at any step, whether a
    Write committed is unknown, so both edges are returned to ``source`` before the outage is answered, as far as
    OpenFGA then answers (:func:`_return_to_source`).

    Raises:
        ConcurrentModificationError: ``obj``'s parent edge did not move and no earlier move into ``destination`` explains it.
        ServiceUnavailableError: OpenFGA gave no answer.
    """
    try:
        if not await fga_writes.move_parent(authz.client, obj=obj, source=source, destination=destination, actor=authz.subject, origin="rename"):  # noqa: TID251
            await _settle_an_unmoved_edge(authz, obj=obj, source=source, destination=destination)
        await fga_writes.unname_child(authz.client, obj=obj, parent=source, actor=authz.subject, origin="rename")  # noqa: TID251
    except ServiceUnavailableError:
        await _return_to_source(authz, obj=obj, source=source, destination=destination)
        raise


async def _settle_an_unmoved_edge(authz: Authorization, *, obj: str, source: str, destination: str) -> None:
    """Settle where ``obj`` inherits from when its move from ``source`` to ``destination`` did not commit, by what stands.

    - Its ``parent`` edge names ``destination`` alone: an earlier rename moved it and went no further. It stands.
    - It names ``source`` and ``destination`` both ([[LH-586]]): the table inherits from the namespace it is leaving
      beside the one it is entering, which no door leaves. Its mover holds what a move asks on both ends, and taking
      the edge to ``source`` away admits nobody the move would not, so the move is finished rather than left for an
      operator's hands on the store.
    - Anything else is an edge where no move into ``destination`` left it, or another Write that met this one in the
      store: nothing is written, and the rename is refused.

    Raises:
        ConcurrentModificationError: ``obj``'s parent edge is not one an earlier move into ``destination`` left.
        ServiceUnavailableError: OpenFGA gave no answer.
    """
    parents = await _parents_of(authz, obj)
    if parents == [destination]:
        return
    inherits_from_both = parents == sorted([source, destination])
    if inherits_from_both and await fga_writes.leave_parent(authz.client, obj=obj, parent=source, actor=authz.subject, origin="rename"):  # noqa: TID251
        return
    log.error("rename_parent_edge_not_moved", extra={"object": obj, "source": source, "destination": destination, "parents": parents})
    raise ConcurrentModificationError(
        "cannot rename the table into another namespace: where it inherits its grants from did not move, so nothing else did. "
        "It is not the namespace its name is in, or it changed as it was moved. A rename of it that went no further is finished "
        "by renaming it into that rename's namespace"
    )


async def _arrive_at_destination(authz: Authorization, *, obj: str, destination: str) -> None:
    """Name ``obj`` a child of namespace ``destination`` once its name is registered there: the end of its move.

    The rename is still owed on the table's row ([[LH-586]]), so between the registration and this step no other
    rename moves the table on, no drop ends it and no cascade removes it: its ``parent`` edge is where
    :func:`_leave_source` put it, and the ``child`` edge written here names a table that lives in ``destination``.
    A removal of the namespace the table left ends only what it removed itself, so it takes no tuple of this table.

    The rename has happened by now, so an outage here is logged at ERROR and raised over nothing: the table is then
    named a child of no namespace, which only a removal's recovery walk reads and the namespace's listing covers.
    """
    try:
        await fga_writes.name_child(authz.client, obj=obj, parent=destination, actor=authz.subject, origin="rename")  # noqa: TID251
    except ServiceUnavailableError as exc:
        log.error("rename_arrival_not_settled", extra={"object": obj, "parent": destination, "error": str(exc)})


async def _return_to_source(authz: Authorization, *, obj: str, source: str, destination: str) -> None:
    """Return ``obj``'s ``parent`` edge to namespace ``source`` and name it a child there again: the undo of
    :func:`_leave_source`, for a rename whose name stayed in ``source``.

    It moves the edge back when the move committed and leaves it when it never did, so it is also what follows a move
    whose answer was lost. What it cannot put back, it cannot answer to anyone either, since the rename's own refusal
    is the caller's answer: an edge that names neither namespace, or an OpenFGA that gives no answer, is logged at
    ERROR. The table then inherits from ``destination`` under a name in ``source``, which shuts ``source``'s readers
    out, admits nobody the move did not, and is finished by renaming the table into ``destination`` again.
    """
    try:
        if not await fga_writes.move_parent(authz.client, obj=obj, source=destination, destination=source, actor=authz.subject, origin="rename"):  # noqa: TID251
            parents = await _parents_of(authz, obj)
            if parents != [source]:
                log.error("rename_parent_edge_not_restored", extra={"object": obj, "source": source, "destination": destination, "parents": parents})
                return
        await fga_writes.name_child(authz.client, obj=obj, parent=source, actor=authz.subject, origin="rename")  # noqa: TID251
    except ServiceUnavailableError as exc:
        log.error("rename_parent_edge_not_restored", extra={"object": obj, "source": source, "destination": destination, "error": str(exc)})


async def parent_edge_mover(context: AuthzContext, *, resolver: Resolver, obj: str, source: list[str], destination: list[str]) -> rename.Reparent | None:
    """How a rename of table ``source`` to ``destination`` takes ``obj``'s parent edge along, or ``None`` when it has
    none to take: the rename keeps its namespace, or FGA is off (:func:`authorization`).

    A rename into another namespace moves its table while it owes the rename on the table's row, in a thread
    (``tables.rename.rename_table``), and its parent edge moves there too, so the name and where the table inherits from
    change under one arbiter: until the destination is registered no other rename moves this table's edge, and an
    undone rename has returned the edge before its step is cleared ([[LH-568]]). The arrival runs once the name is
    registered, while the rename is still owed (:func:`_arrive_at_destination`). Each step runs on the
    event loop this was built on, the request's, and the thread waits for it.

    Raises:
        NamespaceNotFoundError: A namespace the rename names is gone.
        ServiceUnavailableError: FGA is on and unwired.
        UnauthenticatedError: FGA is on and nobody is signed in.
    """
    if not moves_namespace(source, destination) or (authz := authorization(context)) is None:
        return None
    left = await parent_object_of(resolver, context.settings, "table", segments=source)
    entered = await parent_object_of(resolver, context.settings, "table", segments=destination)
    if left is None or entered is None:
        return None
    loop = asyncio.get_running_loop()

    def waited(step: Callable[[], Coroutine[Any, Any, None]]) -> Callable[[], None]:
        return lambda: asyncio.run_coroutine_threadsafe(step(), loop).result()

    return rename.Reparent(
        leave=waited(partial(_leave_source, authz, obj=obj, source=left, destination=entered)),
        arrive=waited(partial(_arrive_at_destination, authz, obj=obj, destination=entered)),
        put_back=waited(partial(_return_to_source, authz, obj=obj, source=left, destination=entered)),
        left=left,
        entered=entered,
    )


async def revoke_ownership(context: AuthzContext, *, obj: str, origin: fga_writes.TupleOrigin) -> None:
    """Delete every FGA tuple on ``obj`` (the revoke counterpart of :func:`seed_ownership`), recorded as ``origin``:
    ``lifecycle_delete`` for an object a door dropped or detached, ``create`` for a create taking back the grants it
    wrote. The trail is the only record of why a grant went, so the two are never one label ([[LH-585]]).

    No-op when FGA is off, and a 503 when it is on with no client wired, so the grants are never silently kept.
    Removes the owner grant, the ``parent`` edge, AND any later reader or writer grants. Needs no token: the
    mutation was already authorized by :func:`authorize`, and the cleanup deletes every subject's tuple regardless of
    who.

    Revoke runs AFTER the (irreversible) native mutation, so on an OpenFGA outage it fails closed (503)
    with the tuples left stale until the drift repair revokes them — the mutation itself already committed. A stale tuple
    grants nothing: the object is a uuid no other object will hold, so it reaches nothing created later, and the revoke
    takes the object's ``child`` edge first (``fga_writes.revoke_object_tuples``), so it lends no sight of the parent
    either.
    """
    if (client := wired(context.settings, context.client)) is None:
        return
    # The revoked tuples' writer is the caller who dropped the object.
    actor = caller_subject(context.token)
    removed = await fga_writes.revoke_object_tuples(client, obj, actor=actor, origin=origin)  # noqa: TID251
    if removed:
        log.info("fga_tuples_revoked", extra={"object": obj, "removed": len(removed)})


async def revoke_removed_object(context: AuthzContext, obj: str, *, ending: Collection[str] = ()) -> int:
    """Delete every tuple on ``obj``, an object a lifecycle delete removed, and return how many the server removed.

    Distinct from :func:`revoke_ownership` in two ways that matter to a cascade: the audit origin is
    ``lifecycle_delete`` (a deletion of the hierarchy, not one object's drop), and the count comes back for the door to
    report. 0 when FGA is off; a 503 when it is on with no client wired. An outage part-way raises :class:`fga_writes.RevokeInterruptedError` naming what went.
    ``ending`` names the containers the same walk is ending (``fga_writes.revoke_object_tuples``).
    """
    if (client := wired(context.settings, context.client)) is None:
        return 0
    actor = caller_subject(context.token)
    removed = await fga_writes.revoke_object_tuples(client, obj, actor=actor, origin="lifecycle_delete", ending=ending)  # noqa: TID251
    if removed:
        log.info("fga_tuples_revoked", extra={"object": obj, "removed": len(removed)})
    return len(removed)


class GhostTrees(BaseModel):
    """What the ghost door read of the namespaces it was asked to end, before it judged anything: each one's parent, the
    objects each namespace at or beneath it names by its ``child`` edges, and the namespaces the read's bound left
    unread, whose ``child`` edges are not known."""

    parents: dict[str, str | None] = Field(default_factory=dict)
    children: dict[str, list[str]] = Field(default_factory=dict)
    unread: set[str] = Field(default_factory=set)

    def named(self) -> list[str]:
        """Every object the reading names, each once: the namespaces walked, what they name, their roots' parents and the
        namespaces left unread."""
        found = [*self.children, *(child for named in self.children.values() for child in named), *self.parents.values(), *sorted(self.unread)]
        return list(dict.fromkeys(each for each in found if each is not None))


async def read_ghost_trees(context: AuthzContext, roots: Sequence[str], *, limit: int) -> GhostTrees:
    """Read the parent of each namespace of ``roots`` and the ``child`` edges of every namespace at or beneath it, each
    namespace once, so a cycle of edges or a namespace two edges name is read once. Empty when FGA is off.

    BOUNDED BY THE REQUEST'S LIMIT: at most ``limit`` namespaces are read, one OpenFGA read of a namespace's tuples each,
    since a request ends at most ``limit`` objects and every namespace it ends is read first. The namespaces asked for are
    read first, in the order asked, then what they name, depth first. A namespace past the bound is left in
    :attr:`GhostTrees.unread`; it, and every namespace above it, waits for a later request, which a drift report asks
    for again: every ghost namespace holds grants, so each is a finding of its own, and one asked for itself is read.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer a read.
    """
    trees = GhostTrees()
    if (client := wired(context.settings, context.client)) is None:
        return trees
    left = limit

    async def read(node: str) -> list[fga_writes.ClientTuple]:
        nonlocal left
        left -= 1
        edges = await fga_reads.read_object_tuples(client, node)
        trees.children[node] = [each.user for each in edges if each.relation == "child" and each.user]
        return edges

    for root in dict.fromkeys(roots):
        if left <= 0:
            trees.unread.add(root)
            continue
        edges = await read(root)
        trees.parents[root] = next((each.user for each in edges if each.relation == "parent" and each.user), None)
    for root in trees.parents:
        waiting = [child for child in trees.children[root] if child.startswith("namespace:")]
        while waiting:
            node = waiting.pop()
            if node in trees.children:
                continue
            if left <= 0:
                trees.unread.add(node)
                continue
            await read(node)
            waiting += [child for child in trees.children[node] if child.startswith("namespace:") and child not in trees.children]
    trees.unread -= trees.children.keys()
    return trees


class GhostEnding:
    """One ghost door request's ending of the objects it judged ghosts, against one judgement of every object read.

    A ghost is what an ending an outage stopped left behind: an object no registry or index names, holding grants. Its
    ending is the one a door gives an object it removes (:func:`end_removed_subtree`): what the catalog keeps under its
    uuid first (``object_endings.end_what_it_keeps``: its row, with its protection and its labels, its maintenance policy,
    a table's data contract and history fence, its records on the control root), then its grants, which are what finds
    it again if the ending stops. Each ending is idempotent, so a re-issue of the removal that left the ghost, ending the
    same uuid at the same time, deletes what this one has not and finds nothing of what it has. A ghost namespace is
    ended with every ghost its ``child`` edges name, depth first, and kept while one of them stands (a table whose row
    stands, a namespace an index records), with the reason: a repair never ends what stands by inference. A namespace is
    ended only while the request's claim still holds its row, and the row decides it: its ending begins by deleting the
    row where the claim holds it (``object_endings.end_judged_namespace``), and its edge on a standing parent is cut
    holding the claimed row locked, so a claim the catalog's timer withdrew, after which a door may have moved the
    namespace, ends nothing and leaves the rest of the plan to a later request. The request also stops acting once
    ``grant_reconcile.Judgement.still_held`` is past, a margin short of that withdrawal.

    Args:
        context: The request's authorization context.
        database: The catalog's database.
        trees: What :func:`read_ghost_trees` read of the namespaces asked for.
        judgement: Why each object read keeps its grants, ``None`` for a ghost, judged once the trees were read and held
            for as long as its claims (``grant_reconcile.judging``).
        limit: How many objects the request may end, those beneath a namespace asked for included.
    """

    def __init__(self, context: AuthzContext, database: Database, *, trees: GhostTrees, judgement: Judgement, limit: int) -> None:
        self._context = context
        self._database = database
        self._trees = trees
        self._judgement = judgement
        self._left = limit
        #: Each object ended, with how many tuples its ending deleted, its reach's cut included.
        self.revoked: dict[str, int] = {}
        #: Every object the request left for the next one: past its limit, beneath a namespace its read left unread, above
        #: one of those, or past the time its claims hold.
        self.deferred: set[str] = set()
        #: Why each ghost the request was asked for is kept: it names an object that stands.
        self.kept: dict[str, str] = {}
        self._planned: dict[str, list[tuple[str, frozenset[str]]]] = {}
        self._verdicts: dict[str, str | _Waits | None] = {}

    async def end(self, asked: Sequence[str]) -> None:
        """End each object of ``asked`` judged a ghost, with what it names, within the limit: first planned whole, with
        no write, then ended as planned. 0 tuples when FGA is off; a 503 when it is on with no client wired.

        An object asked for that the plan ends whole has its own ``child`` edge on a parent that stands cut first
        (``fga_writes.cut_reach``), since while it stands a rung anywhere beneath lends sight of that parent; its edge on a
        parent judged a ghost too stays, since it lends sight of nothing standing and is what the parent's ending finds it
        by. One the plan does not end whole keeps its edge, and the endings beneath it are the next request's to finish.
        """
        ghosts = [obj for obj in asked if self._judgement.refusals.get(obj, "it was not judged") is None]
        if (client := wired(self._context.settings, self._context.client)) is None:
            self.revoked |= dict.fromkeys(ghosts, 0)
            return
        for obj in ghosts:
            self._planned[obj] = []
            self._plan(obj, frozenset(), into=self._planned[obj])
        for obj in ghosts:
            match self._verdicts[obj]:
                case str() as why:
                    self.kept[obj] = why
                case _Waits():
                    self.deferred.add(obj)
                case None:
                    pass
        for obj in ghosts:
            await self._end_planned(client, obj)

    def _plan(self, node: str, above: frozenset[str], *, into: list[tuple[str, frozenset[str]]]) -> str | _Waits | None:
        """Plan the ending of ``node`` and what it names beneath, children first, onto ``into``: ``None`` where it ends,
        why where it is kept, or :class:`_Waits` where it is left for a later request."""
        if node in self._verdicts:
            return self._verdicts[node]
        if node in self._trees.unread:
            self._verdicts[node] = _Waits()
            self.deferred.add(node)
            return self._verdicts[node]
        kept: dict[str, str] = {}
        waiting = False
        for child in self._trees.children.get(node, []):
            if child in above or child == node:
                continue
            why = self._judgement.refusals.get(child, "it was not judged")
            if why is None:
                why = self._plan(child, above | {node}, into=into)
            if isinstance(why, _Waits):
                waiting = True
            elif why is not None:
                kept[child] = why
        if kept:
            child, why = min(kept.items())
            more = f"; {len(kept) - 1} more beneath it are kept too" if len(kept) > 1 else ""
            self._verdicts[node] = f"it still names {child}, which is kept: {why}{more}"
        elif waiting or self._left <= 0:
            self._verdicts[node] = _Waits()
        else:
            self._left -= 1
            into.append((node, above))
            self._verdicts[node] = None
        if isinstance(self._verdicts[node], _Waits):
            self.deferred.add(node)
        return self._verdicts[node]

    async def _end_planned(self, client: OpenFgaClient, obj: str) -> None:
        """End what the plan of ``obj`` holds, in its order, stopping where the request's claims no longer hold."""
        planned = self._planned[obj]
        whole = self._verdicts[obj] is None
        cut: int | None = 0
        if whole and obj in self._trees.parents and self._judgement.still_held():
            cut = await self._cut_reach(client, obj)
        for at, (node, above) in enumerate(planned):
            kind, _, uuid = node.partition(":")
            if cut is None or not self._judgement.still_held() or (kind == "namespace" and not await self._ended_under_claim(uuid)):
                self.deferred |= {each for each, _ in planned[at:]}
                if whole:
                    self.deferred.add(obj)
                return
            if kind == "table":
                await object_endings.end_what_it_keeps(self._context.settings, self._database, "table", uuid=uuid)
            removed = await fga_writes.revoke_object_tuples(client, node, actor=caller_subject(self._context.token), origin="drift_repair", ending=above)  # noqa: TID251
            self.revoked[node] = len(removed) + ((cut or 0) if node == obj else 0)

    async def _cut_reach(self, client: OpenFgaClient, obj: str) -> int | None:
        """Cut the namespace ``obj``'s ``child`` edge on its parent, keeping its edge on a parent judged a ghost too: the
        tuples cut, or ``None`` where the request's claim no longer holds its row. Only a namespace asked for has a parent
        read (:func:`read_ghost_trees`). The cut is made holding its claimed row locked, so no withdrawal and no door
        moves the namespace while its edge goes."""
        parent = self._trees.parents[obj]
        dead_parent = parent is not None and parent.startswith("namespace:") and self._judgement.refusals.get(parent, "") is None
        ending = {parent} if dead_parent and parent is not None else set()
        actor = caller_subject(self._context.token)
        async with self._database.writing() as session:
            if not await namespace_judgements.hold_claimed(session, obj.partition(":")[2], by=self._judgement.by):
                return None
            return len(await fga_writes.cut_reach(client, obj, actor=actor, origin="drift_repair", ending=ending))  # noqa: TID251

    async def _ended_under_claim(self, uuid: str) -> bool:
        """End what the catalog keeps for the ghost namespace ``uuid`` while the request's claim still holds its row:
        whether it did. The row is the arbiter, so a claim the catalog's timer withdrew ends nothing, and the namespace,
        what the plan names after it and the grants of all of them wait for a later request."""
        return await object_endings.end_judged_namespace(self._context.settings, self._database, uuid=uuid, by=self._judgement.by)


class _Waits(BaseModel):
    """A plan's verdict on an object it leaves for a later request."""


async def write_registry_edges(
    context: AuthzContext,
    edges: list[fga_writes.ClientTuple],
) -> None:
    """Write ``edges``, structural tuples a registry record justifies, under the ``registry_rebuild`` origin ([[LH-061]]):
    no person granted them, they were reconstructed from the record. A no-op when FGA is off; a 503 when it is on
    with no client wired."""
    if (client := wired(context.settings, context.client)) is None or not edges:
        return
    actor = caller_subject(context.token)
    await fga_writes.write_tuples(client, edges, actor=actor, origin="registry_rebuild")  # noqa: TID251


async def revoke_expired_object(
    context: AuthzContext,
    obj: str,
) -> list[fga_writes.ClientTuple]:
    """Delete every tuple on ``obj``, a trashed object whose deadline has passed, and return what the server removed.

    The origin is ``trash_expired`` (ADR 0146): nobody revoked them and nothing was destroyed, the grace period ended
    and the bytes wait for the purge. The tuples come back so the door can tell each person who lost one. Empty when
    FGA is off; a 503 when it is on with no client wired. An outage part-way raises :class:`fga_writes.RevokeInterruptedError` naming what went.
    """
    if (client := wired(context.settings, context.client)) is None:
        return []
    actor = caller_subject(context.token)
    removed = await fga_writes.revoke_object_tuples(client, obj, actor=actor, origin="trash_expired")  # noqa: TID251
    if removed:
        log.info("fga_tuples_revoked", extra={"object": obj, "removed": len(removed)})
    return removed


async def end_removed_subtree(
    context: AuthzContext,
    *,
    database: Database,
    root_uuid: str | None,
    removed: Sequence[GovernedObject],
) -> AsyncGenerator[int]:
    """End what the namespace ``root_uuid`` and ``removed``, which a lifecycle delete removed, still hold, children first.

    Each object's records go, keyed by its uuid (its records on the control root, and its rows in the catalog's
    database, its protection's among them), then its grants. Yields each
    object's revoked count as its revoke lands, so a door reporting what it revoked counts every object revoked before a
    failure. Run ONLY ONCE EVERY OBJECT IN THE SUBTREE IS GONE ([[LH-495]]): a grant revoked before its object is
    removed strands the object, alive and with nobody left who may read, drop or recover it through a door.

    THE GRANTS GO LAST, BECAUSE THEY ARE WHAT FINDS AN OBJECT AGAIN. Every object created under a namespace leaves a
    ``child`` edge on it (``fga_model.hierarchy_edge_tuples``), and only that object's own revoke removes the edge. A
    re-issue lists only what still stands, so an edge still standing is what names an object a failure stopped before
    its end, and this walk ends it then. The edge names the object by its uuid ([[LH-524]]), which is the key its
    records are kept under, so an object found only by its edge loses its records as well as its grants. Each edge is
    followed before the object holding it is revoked, and beneath a container the walk is ending an object's own edge goes
    after its rungs (``fga_writes.revoke_object_tuples``, ``ending``).

    THE ROOT'S EDGE ON ITS PARENT GOES FIRST, before anything else is ended: while it stands, a rung held anywhere in the
    removed subtree lends sight of the parent, which stands. Every caller runs the walk once the root is removed and names
    it by its uuid (``root_uuid``), never by that edge, so cutting it first strands nothing, and a walk an outage stops
    anywhere after the cut leaves tuples that lend no sight of anything standing; what they hold is a re-issue's to end
    where one finds the root (a warehouse delete's, by the root's ``parent`` edge on the warehouse, :func:`orphaned_children`)
    and the drift repair's otherwise. ``removed`` (the catalog's own listing) covers an object created
    before the edges existed; with FGA off nothing names an object once it is gone, and only the listed ones are ended.
    Every ending is idempotent, so an object's row is deleted without asking whether one exists: an object a forced
    attempt left unfinished may be re-issued without ``force``. A root whose uuid nothing records any more
    (``root_uuid`` is ``None``) has its children ended from ``removed`` alone.

    AN OBJECT IN THE TRASH KEEPS ITS RECORDS AND GRANTS. A recoverable drop keeps them for its undrop (#75), and a
    trashed table is undropped into its namespace once that namespace is created again, so they go only when its
    trash record does: at the trash purge, or with its warehouse (``catalog.services.warehouses.trash_owned_by``).

    So does a table a destroying drop removed, ``removed`` or found by its edge: its bytes are the purge's to delete, its
    row is what names them, with the base record that names its data directories, and its grants are what let whoever
    dropped it follow that deletion. They go at its release, which tells each person who loses access, and its records
    at its end.
    """
    listed = [item.fga_object() for item in removed]
    seen: set[str] = await trashed_among(database, listed) if listed else set()
    roots = [fga_ids.namespace_object(root_uuid)] if root_uuid is not None else []
    # The containers this walk ends, each a dead object's: an object beneath one keeps its `child` edge on it until its
    # rungs are gone, since that edge is what a re-issue finds it by. The root's edge on a parent no walk ends is cut
    # before anything else.
    ending = {*listed, *roots}
    if roots and (client := wired(context.settings, context.client)) is not None:
        yield len(await fga_writes.cut_reach(client, roots[0], actor=caller_subject(context.token), origin="lifecycle_delete", ending=ending))  # noqa: TID251

    async def end_children(obj: str) -> AsyncIterator[int]:
        # The objects a namespace's `child` edges name, each ended before the namespace holding the edge. Read from the
        # trash only where an edge names an object the listing did not: a `child` edge names its object by uuid, as
        # the trash does.
        if (reading := wired(context.settings, context.client)) is None or not obj.startswith("namespace:"):
            return
        named = [held.user for held in await fga_reads.read_object_tuples(reading, obj) if held.relation == "child" and held.user and held.user not in seen]
        kept = await trashed_among(database, named) if named else set()
        for child in named:
            if child not in seen and child not in kept:
                async for count in end(child):
                    yield count

    async def end(obj: str) -> AsyncIterator[int]:
        seen.add(obj)
        ending.add(obj)
        async for count in end_children(obj):
            yield count
        kind, _, uuid = obj.partition(":")
        match kind:
            case "table" | "namespace":
                await object_endings.end_what_it_keeps(context.settings, database, kind, uuid=uuid)
            case _:
                # A view a namespace's `child` edge names (the model admits one, and no door makes one) is kept nothing
                # under its uuid: its grants are all it holds.
                pass
        yield await revoke_removed_object(context, obj, ending=ending)

    children_first = sorted(removed, key=lambda item: (item.kind == "namespace", -len(item.segments)))
    for obj in [*(item.fga_object() for item in children_first), *roots]:
        if obj not in seen:
            async for count in end(obj):
                yield count


async def orphaned_children(context: AuthzContext, database: Database, container: str, *, ended: set[str]) -> list[str]:
    """The uuids of the namespaces whose ``parent`` edge names ``container`` that ``ended`` does not, outside the trash.

    A lifecycle delete re-issued after a failure finds a namespace an earlier attempt removed by nothing but that edge:
    no listing names it and its uuid is recorded nowhere else ([[LH-524]]). The ``parent`` edge is the last tuple a
    revoke deletes (``fga_writes.revoke_object_tuples``), so a namespace whose ending stopped with any tuple left is
    found by it, though the walk cut its ``child`` edge on the container first (:func:`end_removed_subtree`). Read by the
    edge's user, the container, every page of it.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer a page.
    """
    if (client := wired(context.settings, context.client)) is None:
        return []
    named = [
        held.object for held in await fga_reads.read_subject_tuples(client, container, "namespace") if held.relation == "parent" and held.object not in ended
    ]
    in_trash = await trashed_among(database, named) if named else set()
    return sorted(child.removeprefix("namespace:") for child in named if child not in in_trash)
