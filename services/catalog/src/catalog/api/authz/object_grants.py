"""Writes and revokes the OpenFGA tuples of an object as it is created, renamed and removed.

An object never exists without its grants: a create writes them before the object, and a removal revokes them after it.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Collection, Coroutine, Sequence
from functools import partial
from itertools import batched
from typing import Any, Literal

import anyio.from_thread
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ConcurrentModificationError, InvalidInputError, LanceNamespace, ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, Field

from catalog.api.authz.context import AuthzContext
from catalog.api.authz.decisions import Authorization, authorization, wired
from catalog.api.authz.objects import GovernedObject, namespace_parent, owned_object, parent_object_of, staying_among, trashed_among
from catalog.api.authz.rungs import moves_namespace
from catalog.api.dependencies import Resolver, app_wire
from catalog.api.security import Caller
from catalog.core.config import Settings
from catalog.core.identifiers import parse_identifier
from catalog.services import namespace_fences, namespace_judgements, object_endings, object_uuids
from catalog.services.grant_reconcile import Judgement
from catalog.services.tables import creation, rename
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.door_caller import caller_subject
from lakehouse.governed.machine_identity import ServicePrincipal
from lakehouse.governed.settings import FgaSettings
from lakehouse.governed.subjects import is_person_subject
from lakehouse.problems.ns_errors import PartiallyAppliedError
from lakehouse.records.trash import TrashRecord


__all__ = [
    "GhostEnding",
    "GhostTrees",
    "GrantsBeforeWrite",
    "ParentChangedError",
    "complete_namespace_arrival",
    "end_removed_subtree",
    "end_rename_at",
    "name_namespace_child",
    "namespaces_above",
    "orphaned_children",
    "parent_edge_mover",
    "project_admin_for",
    "read_ghost_trees",
    "require_no_drop_above",
    "require_parent_as_authorized",
    "require_undrop_admitted",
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
    """The subject to make admin of a new project: the person creating it, or the person a machine names.

    A machine never administers a project, and a project has no parent to inherit an admin from, so the machine must name
    one. `None` when the caller is not authenticated.

    Raises:
        InvalidInputError: A person named an admin, or a machine named none or something other than a person.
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
    """Make `admin` the admin of a new project, recorded as written by `actor`. May be called again.

    Returns False when nothing was written, because OpenFGA is off or there is no admin or actor.
    """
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
    """Make the caller owner of the table `uuid` and link it to its parent.

    Call it only for a table this request creates. On a table it merely found, it would hand another caller's table to
    this one. Does nothing when OpenFGA is off or the caller is not authenticated.

    Raises:
        ServiceUnavailableError: OpenFGA is on but not connected, or did not answer.
    """
    if context.token is None or (client := wired(context.settings, context.client)) is None:
        return
    # Security: a machine never owns what it creates, or it would keep drop and grant rights on every table it ever wrote.
    # The project's admin owns the table through its parent. The type tells a machine, because a subject's name proves
    # nothing.
    await fga_writes.grant_on_create(  # noqa: TID251
        client,
        owner=None if isinstance(context.token, ServicePrincipal) else context.token.subject,
        obj=owned_object(resource, uuid),
        actor=context.token.subject,
        origin="create",
        parent_object=await parent_object_of(resolver, context.settings, resource, segments=segments),
    )


async def seed_before_write(context: AuthzContext, *, resolver: Resolver, segments: list[str], uuid: str) -> None:
    """Write the grants of a table that is about to be written, and take them back if that fails.

    When the process dies before the table is written, the drift repair revokes them where it is switched on.
    """
    try:
        await seed_ownership(context, resolver=resolver, resource="table", segments=segments, uuid=uuid)
    except Exception:
        await take_back_seed(context, segments=segments, uuid=uuid, reason="grant_failed")
        raise


async def seed_namespace_before_write(context: AuthzContext, *, resolver: Resolver, segments: list[str], uuid: str) -> None:
    """Write the grants of a namespace that is about to be written, and take them back if that fails.

    A namespace without them would be invisible to its creator and to the project's admin, while its name stayed taken. A
    machine becomes no owner. The `child` edge waits for `name_namespace_child`: it gives sight of the parent, so it must
    not exist for a namespace that was never written.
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


async def name_namespace_child(context: AuthzContext, *, resolver: Resolver, segments: list[str], uuid: str) -> bool:
    """Write the `child` edge of a namespace that now exists, the last step of its create.

    An outage of OpenFGA is logged and not raised, since the namespace works without the edge. Until it is written, somebody
    with a grant only beneath the namespace does not see what is above it.

    Returns:
        Whether nothing is left to write. On `False` the caller leaves its filing to the relay, which writes the edge.
    """
    if context.token is None or (client := wired(context.settings, context.client)) is None:
        return True
    try:
        await complete_namespace_arrival(client, context.settings, resolver=resolver, segments=segments, uuid=uuid, actor=context.token.subject)
    except ServiceUnavailableError as exc:
        obj = fga_ids.namespace_object(uuid)
        log.error("namespace_arrival_not_settled", extra={"object": obj, "object_name": fga_ids.canonical_object_id(segments), "error": str(exc)})
        return False
    return True


async def complete_namespace_arrival(client: OpenFgaClient, settings: FgaSettings, *, resolver: Resolver, segments: list[str], uuid: str, actor: str) -> None:
    """Write the `child` edge of an existing namespace, as `actor`. May be called again.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    parent = await namespace_parent(resolver, settings, segments)
    await fga_writes.name_child(client, obj=fga_ids.namespace_object(uuid), parent=parent, actor=actor, origin="create")  # noqa: TID251


async def take_back_created(settings: Settings, client: OpenFgaClient | None, *, obj: str, actor: str) -> None:
    """Revoke every tuple a create left on a project or warehouse that no row holds.

    Raises:
        ServiceUnavailableError: OpenFGA is on but not connected, or did not answer. Tuples may be left.
    """
    if (authz := wired(settings, client)) is not None:
        await fga_writes.revoke_object_tuples(authz, obj, actor=actor, origin="create")  # noqa: TID251


async def take_back_seed(
    context: AuthzContext,
    *,
    segments: list[str],
    uuid: str,
    reason: str,
    resource: Literal["table", "namespace"] = "table",
) -> None:
    """Revoke the grants written for an object that was then not created.

    A failure is logged and not raised. What is left names a uuid no other object gets, and the drift repair revokes it where
    it is switched on.
    """
    try:
        await revoke_ownership(context, obj=owned_object(resource, uuid), origin="create")
    except Exception as exc:  # noqa: BLE001 — the caller is told the create's own failure
        log.warning("seed_not_taken_back", extra={"object": fga_ids.canonical_object_id(segments), "uuid": uuid, "reason": reason, "error": str(exc)[:300]})


async def take_back_unless_namespace_stands(ns: LanceNamespace, context: AuthzContext, *, segments: list[str], uuid: str, reason: str) -> None:
    """Take back the grants of the namespace `uuid` unless it exists at `segments`.

    A create that failed may still have landed, when only the store's answer was lost. The grants also stay when the store
    does not answer now.
    """
    try:
        standing = await run_in_threadpool(object_uuids.resolve_namespace_uuid, ns, segments)
    except Exception as exc:  # noqa: BLE001 — without an answer the namespace may exist
        log.warning("namespace_standing_unread", extra={"namespace": fga_ids.canonical_object_id(segments), "uuid": uuid, "error": str(exc)[:300]})
        return
    if standing != uuid:
        await take_back_seed(context, segments=segments, uuid=uuid, reason=reason, resource="namespace")


class ParentChangedError(ConcurrentModificationError):
    """The object's parent namespace is not the one the request was authorized on, or the undropped object came from.

    A class of its own because an `ExistOk` create takes other conflicts as a lost race and keeps the table it finds. That
    table would be in a namespace the caller was not authorized on.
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
    """Undo a create whose parent was refused or could not be read. The caller then raises its own error.

    Raises:
        PartiallyAppliedError: The undo failed, so the object and its grants still exist. `remedy` tells the caller what to
            do, because a retry would find the name taken.
    """
    if await undo_then_take_back(context, segments=segments, uuid=uuid, undo=undo, reason="parent_unconfirmed", resource=resource):
        return
    name = fga_ids.canonical_object_id(segments)
    raise PartiallyAppliedError(
        f"the {resource} {name} was recorded, its parent namespace could not be confirmed as the one authorized, and it could not be removed",
        extensions={resource: name, "recorded": True, "remedy": remedy},
    )


async def require_parent_as_authorized(ns: LanceNamespace, *, resolver: Resolver, resource: str, segments: list[str]) -> None:
    """Refuse an object recorded in a namespace that is being dropped, or in another than its request was authorized on.

    The request is authorized on the parent's uuid and the backend records by name, so a namespace dropped and created
    again in between would receive an object its caller was never authorized for. Call it after the object is recorded: a
    drop that begins later finds the object and is refused, so the answer stays true.

    Raises:
        ParentChangedError: The parent's name holds another namespace or none. The caller undoes the object.
        ConcurrentModificationError: Something above the object is being dropped. The caller undoes the object.
        ServiceUnavailableError: The store or the database did not answer.
    """
    # The fence is asked for first. A drop that ends between the two reads takes its fence along, and the second read then
    # finds its namespace gone; in the other order both reads would pass.
    await require_no_drop_above(resolver, resource=resource, segments=segments)
    parent = segments[:-1]
    if len(parent) < 2:
        return
    try:
        authorized = await resolver.namespace_uuid(parent)
    except object_uuids.UnidentifiedObjectError:
        # Only the delete of its warehouse drops a namespace with no uuid, and that is asked for above.
        return
    standing = await run_in_threadpool(object_uuids.resolve_namespace_uuid, ns, parent)
    if standing is None or standing != authorized:
        log.warning(
            "create_refused_parent_changed",
            extra={"object": fga_ids.canonical_object_id(segments), "resource": resource, "authorized": authorized, "standing": standing},
        )
        raise ParentChangedError(
            f"namespace {fga_ids.canonical_object_id(parent)} was dropped or replaced while {resource} {fga_ids.canonical_object_id(segments)} "
            "was being recorded in it; retry"
        )


async def require_no_drop_above(resolver: Resolver, *, resource: str, segments: list[str], left_owed: bool = False) -> None:
    """Refuse an object recorded beneath a namespace that is being dropped, or in a warehouse that is being deleted.

    Call it after the object is recorded. Both commit their mark before they look at what they hold, so an object that
    finds no mark here is one they will find. The caller must then read the object's parent again, since a drop that is
    over leaves no mark. `left_owed` is for an object the catalog settles after its request stopped, and is
    `namespace_fences.require_no_drop`'s.

    Raises:
        ConcurrentModificationError: Something above the object is being dropped. The caller undoes the object.
        ServiceUnavailableError: The database did not answer.
    """
    above = await namespaces_above(resolver, segments)
    database = app_wire(resolver.request, "database", Database)
    warehouse = None if segments[0] == resolver.settings.estate_warehouse else segments[0]
    await namespace_fences.require_no_drop(database, above, warehouse=warehouse, resource=resource, segments=segments, left_owed=left_owed)


async def namespaces_above(resolver: Resolver, segments: list[str]) -> list[str]:
    """The uuids of the namespaces above an object, without one that is gone or records no uuid."""
    above: list[str] = []
    for depth in range(2, len(segments)):
        try:
            uuid = await resolver.namespace_uuid(segments[:depth])
        except object_uuids.UnidentifiedObjectError:
            continue
        if uuid is not None:
            above.append(uuid)
    return above


async def require_undrop_admitted(ns: LanceNamespace, resolver: Resolver, record: TrashRecord) -> None:
    """Refuse an undrop into another namespace than the object was dropped from, or beneath one being dropped.

    Call it after everything the undrop restores is recorded, with the topmost object's record.

    Raises:
        ConcurrentModificationError: A namespace above the object is being dropped or was replaced. The caller undoes the
            undrop.
        ServiceUnavailableError: The store or the database did not answer.
    """
    segments = parse_identifier(record.id)
    await require_no_drop_above(resolver, resource=record.kind, segments=segments)
    parent = segments[:-1]
    if len(parent) < 2:
        return
    # The drop recorded no namespace when it could not read it.
    dropped_from = record.namespace_uuid or await resolver.namespace_uuid(parent)
    standing = await run_in_threadpool(object_uuids.resolve_namespace_uuid, ns, parent)
    if standing is None or standing != dropped_from:
        raise ParentChangedError(
            f"namespace {fga_ids.canonical_object_id(parent)} is not the one {record.kind} {record.id} was dropped from: it was dropped or replaced"
        )


async def undo_then_take_back(
    context: AuthzContext,
    *,
    segments: list[str],
    uuid: str,
    undo: Callable[[], Awaitable[None]],
    reason: str,
    resource: Literal["table", "namespace"] = "table",
) -> bool:
    """Undo a created object, then take its grants back. False when the undo failed, which is logged.

    An object that could not be undone keeps its grants, so that somebody can still reach it.
    """
    name = fga_ids.canonical_object_id(segments)
    try:
        await undo()
    except Exception as undo_exc:  # noqa: BLE001 — the caller is told the create's own failure
        log.error("create_compensation_failed", extra={"object": name, "resource": resource, "reason": reason, "error": str(undo_exc)[:300]})
        return False
    log.warning("create_compensated", extra={"object": name, "resource": resource, "reason": reason})
    await take_back_seed(context, segments=segments, uuid=uuid, reason=reason, resource=resource)
    return True


class GrantsBeforeWrite:
    """The hooks that write a new table's grants while `creation.declare_table` runs, and take them back.

    An instance is the `before_register` hook and `parent_as_authorized` the `after_register` one. Both must run on a worker
    thread of the request, because they call back into its event loop.
    """

    def __init__(self, context: AuthzContext, *, resolver: Resolver, segments: list[str]) -> None:
        self._context = context
        self._resolver = resolver
        self._segments = segments
        #: The table the grants were written for, `None` until they are.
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
        """Refuse the recorded table if its parent changed or something above it is being dropped."""
        anyio.from_thread.run(partial(require_parent_as_authorized, ns, resolver=self._resolver, resource="table", segments=self._segments))

    async def take_back(self, *, reason: str) -> None:
        """Take back the grants written, if any. Call it after the table is undone."""
        if self.uuid is not None:
            await take_back_seed(self._context, segments=self._segments, uuid=self.uuid, reason=reason)

    async def take_back_unless_kept(self, kept: str | None) -> None:
        """Take back the grants unless `kept`, the uuid of the table the request answers with, is the one they are for."""
        if self.uuid != kept:
            await self.take_back(reason="not_kept")

    async def take_back_unless_standing(self, ns: LanceNamespace) -> None:
        """Take back the grants after a failed create, unless the table still exists or may exist."""
        if self._location is None or await run_in_threadpool(creation.stands_at, ns, self._segments, self._location):
            return
        await self.take_back(reason="not_written")


async def _parents_of(client: OpenFgaClient, obj: str) -> list[str]:
    """The objects that the `parent` edges of `obj` name, sorted. An object at rest has one."""
    return sorted(held.user for held in await fga_reads.read_object_tuples(client, obj) if held.relation == "parent")


async def end_rename_at(client: OpenFgaClient, *, obj: str, to: str, away: str, actor: str) -> None:
    """Make the `parent` edge of `obj` name `to` and not `away`, where its rename between the two has ended.

    An edge that names neither was moved by another writer. That is logged and left as it is. The `child` edges are the
    caller's to change.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer, or an earlier move that it had not answered landed only now. The
            object may inherit from `away`, so its row must keep the rename for the catalog to settle.
    """
    if await fga_writes.move_parent(client, obj=obj, source=away, destination=to, actor=actor, origin="rename"):  # noqa: TID251
        return
    parents = await _parents_of(client, obj)
    if to in parents and away in parents and await fga_writes.leave_parent(client, obj=obj, parent=away, actor=actor, origin="rename"):  # noqa: TID251
        return
    if away in parents:
        raise ServiceUnavailableError(f"{obj} still inherits from {away}: another change of what it inherits from landed meanwhile")
    if to not in parents:
        log.error("rename_parent_edge_not_restored", extra={"object": obj, "to": to, "away": away, "parents": parents})


async def _leave_source(authz: Authorization, *, obj: str, source: str, destination: str) -> None:
    """Move the `parent` edge of `obj` from `source` to `destination`, before its name moves.

    The edge moves in one write, so the table never inherits from both namespaces or from neither. Its `child` edge on
    `source` goes too, and none is written on `destination` until the table has its name there: removing a namespace ends
    every object its `child` edges name, which would end a live table that is between two names.

    Raises:
        ConcurrentModificationError: The edge did not name `source`, and no earlier unfinished rename explains it.
            Nothing was moved.
        ServiceUnavailableError: OpenFGA did not answer. The edges may have moved, so call `_return_to_source`.
    """
    if not await fga_writes.move_parent(authz.client, obj=obj, source=source, destination=destination, actor=authz.subject, origin="rename"):  # noqa: TID251
        await _settle_an_unmoved_edge(authz, obj=obj, source=source, destination=destination)
    await fga_writes.unname_child(authz.client, obj=obj, parent=source, actor=authz.subject, origin="rename")  # noqa: TID251


async def _settle_an_unmoved_edge(authz: Authorization, *, obj: str, source: str, destination: str) -> None:
    """Decide what to do when the `parent` edge of `obj` did not move from `source` to `destination`.

    If it already names `destination`, an earlier rename moved it and stopped, so it stays. If it names both, the edge to
    `source` is removed, which admits nobody that the move would not. Anything else refuses the rename.

    Raises:
        ConcurrentModificationError: The edge names something else, or another write changed it meanwhile.
        ServiceUnavailableError: OpenFGA did not answer.
    """
    parents = await _parents_of(authz.client, obj)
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
    """Write the `child` edge on `destination` once the table has its name there.

    Call it while the table's row still owes the rename, so that no other rename, drop or cascade has moved the table on.
    An outage of OpenFGA is logged and not raised, since the rename is done and works without the edge.
    """
    try:
        await fga_writes.name_child(authz.client, obj=obj, parent=destination, actor=authz.subject, origin="rename")  # noqa: TID251
    except ServiceUnavailableError as exc:
        log.error("rename_arrival_not_settled", extra={"object": obj, "parent": destination, "error": str(exc)})


async def _return_to_source(authz: Authorization, *, obj: str, source: str, destination: str) -> None:
    """Undo `_leave_source`, whether or not its move committed.

    Raises:
        ServiceUnavailableError: The table may still inherit from `destination` while its name is in `source`, so its row
            must keep the rename for the catalog to withdraw.
    """
    await end_rename_at(authz.client, obj=obj, to=source, away=destination, actor=authz.subject)
    await fga_writes.name_child(authz.client, obj=obj, parent=source, actor=authz.subject, origin="rename")  # noqa: TID251


async def parent_edge_mover(context: AuthzContext, *, resolver: Resolver, obj: str, source: list[str], destination: list[str]) -> rename.Reparent | None:
    """The steps that move a table's `parent` edge along with its rename from `source` to `destination`.

    `None` when the table stays in its namespace or OpenFGA is off. `rename_table` runs the steps from a worker thread
    while the table's row owes the rename, so that no other rename can move the edge. They run on the event loop of this
    call, so call it from the request's loop and never run a step there, which would deadlock.

    Raises:
        NamespaceNotFoundError: One of the namespaces is gone.
        ServiceUnavailableError: OpenFGA is on but not connected.
        UnauthenticatedError: OpenFGA is on and the caller is not authenticated.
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
    """Delete every tuple on `obj`, whoever it was granted to. Does nothing when OpenFGA is off.

    Call it after the object is gone. Tuples that an outage leaves behind reach nothing, because no later object gets the
    same uuid, and the drift repair revokes them where it is switched on. `origin` is the reason the audit log gives:
    `lifecycle_delete` for a removed object, `create` for a failed create.

    Raises:
        ServiceUnavailableError: OpenFGA is on but not connected, or did not answer.
    """
    if (client := wired(context.settings, context.client)) is None:
        return
    actor = caller_subject(context.token)
    removed = await fga_writes.revoke_object_tuples(client, obj, actor=actor, origin=origin)  # noqa: TID251
    if removed:
        log.info("fga_tuples_revoked", extra={"object": obj, "removed": len(removed)})


async def revoke_removed_object(context: AuthzContext, obj: str, *, ending: Collection[str] = ()) -> int:
    """Delete every tuple on `obj`, which a cascade removed, and return how many. 0 when OpenFGA is off.

    `ending` names the containers that the same cascade is removing.

    Raises:
        ServiceUnavailableError: OpenFGA is on but not connected.
        RevokeInterruptedError: OpenFGA stopped answering part way. It names what was revoked.
    """
    if (client := wired(context.settings, context.client)) is None:
        return 0
    actor = caller_subject(context.token)
    removed = await fga_writes.revoke_object_tuples(client, obj, actor=actor, origin="lifecycle_delete", ending=ending)  # noqa: TID251
    if removed:
        log.info("fga_tuples_revoked", extra={"object": obj, "removed": len(removed)})
    return len(removed)


class GhostTrees(BaseModel):
    """The edges read beneath the namespaces a drift repair was asked to end.

    `parents` holds the parent of each namespace asked for, `children` the objects each namespace read names by its `child`
    edges, and `unread` the namespaces past the read limit.
    """

    parents: dict[str, str | None] = Field(default_factory=dict)
    children: dict[str, list[str]] = Field(default_factory=dict)
    unread: set[str] = Field(default_factory=set)

    def named(self) -> list[str]:
        """Every object the edges name, each once."""
        found = [*self.children, *(child for named in self.children.values() for child in named), *self.parents.values(), *sorted(self.unread)]
        return list(dict.fromkeys(each for each in found if each is not None))


async def read_ghost_trees(context: AuthzContext, roots: Sequence[str], *, limit: int) -> GhostTrees:
    """Read the parent of each of `roots`, and the `child` edges of every namespace at or beneath them.

    At most `limit` namespaces are read, each once: the roots first, then what they name. The rest go in `unread`, and a
    later request must finish them. Empty when OpenFGA is off.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer a read.
    """
    trees = GhostTrees()
    if (client := wired(context.settings, context.client)) is None:
        return trees
    left = limit

    async def read(node: str) -> list[fga_reads.StoredTuple]:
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
    """Ends the ghosts one drift repair request was asked for: objects that hold grants and no longer exist.

    An object's records go first and its grants last, because the grants are how a later request finds it again. Ending an
    object twice is safe.

    A ghost namespace is ended after the ghosts its `child` edges name, and kept while one of those still exists. It is
    ended only while the request's claim holds its row. Once the claim has expired another request may have moved the
    namespace, so the rest is left for a later request.
    """

    def __init__(self, context: AuthzContext, database: Database, *, trees: GhostTrees, judgement: Judgement, limit: int) -> None:
        self._context = context
        self._database = database
        self._trees = trees
        self._judgement = judgement
        self._left = limit
        #: How many tuples were deleted for each object ended.
        self.revoked: dict[str, int] = {}
        #: The objects left for a later request, because of the limit, an unread namespace or an expired claim.
        self.deferred: set[str] = set()
        #: Why each ghost asked for was kept.
        self.kept: dict[str, str] = {}
        self._planned: dict[str, list[tuple[str, frozenset[str]]]] = {}
        self._verdicts: dict[str, str | _Waits | None] = {}

    async def end(self, asked: Sequence[str]) -> None:
        """End each ghost in `asked` with what it names, up to the limit. Everything is planned before the first write.

        The results are in `revoked`, `deferred` and `kept`.

        Raises:
            ServiceUnavailableError: OpenFGA is on but not connected, or did not answer.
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
        """Add `node` and what it names to `into`, children first.

        Returns `None` when it will be ended, the reason when it is kept, or `_Waits` when a later request must end it.
        """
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
        """End what was planned for `obj`, in order, and stop when a claim no longer holds."""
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
                await object_endings.end_what_it_keeps(self._database, "table", uuid=uuid)
            removed = await fga_writes.revoke_object_tuples(client, node, actor=caller_subject(self._context.token), origin="drift_repair", ending=above)  # noqa: TID251
            self.revoked[node] = len(removed) + ((cut or 0) if node == obj else 0)

    async def _cut_reach(self, client: OpenFgaClient, obj: str) -> int | None:
        """Delete the `child` edge on the parent of `obj`, through which a grant beneath `obj` gives sight of the parent.

        The edge stays on a parent that is a ghost too, because that parent's ending finds `obj` by it. The row is locked
        meanwhile, so that nothing moves the namespace. Returns how many tuples went, or `None` when the claim is lost.
        """
        parent = self._trees.parents[obj]
        dead_parent = parent is not None and parent.startswith("namespace:") and self._judgement.refusals.get(parent, "") is None
        ending = {parent} if dead_parent else set()
        actor = caller_subject(self._context.token)
        async with self._database.writing() as session:
            if not await namespace_judgements.hold_claimed(session, obj.partition(":")[2], by=self._judgement.by):
                return None
            return len(await fga_writes.cut_reach(client, obj, actor=actor, origin="drift_repair", ending=ending))

    async def _ended_under_claim(self, uuid: str) -> bool:
        """End the records of a ghost namespace. False, and nothing is ended, when the claim no longer holds its row."""
        return await object_endings.end_judged_namespace(self._database, uuid=uuid, by=self._judgement.by)


class _Waits(BaseModel):
    """The verdict on an object that is left for a later request."""


async def write_registry_edges(
    context: AuthzContext,
    edges: list[fga_writes.ClientTuple],
) -> None:
    """Write structural tuples rebuilt from a registry record. Does nothing when OpenFGA is off.

    Raises:
        ServiceUnavailableError: OpenFGA is on but not connected, or did not answer. Some of the tuples may be written;
            the same call again writes the rest.
    """
    if (client := wired(context.settings, context.client)) is None:
        return
    actor = caller_subject(context.token)
    for batch in batched(edges, fga_writes.TUPLES_PER_WRITE, strict=False):
        await fga_writes.write_tuples(client, list(batch), actor=actor, origin="registry_rebuild")  # noqa: TID251


async def revoke_expired_object(
    context: AuthzContext,
    obj: str,
) -> list[fga_writes.ClientTuple]:
    """Delete every tuple on a trashed object whose deadline has passed, and return them. Empty when OpenFGA is off.

    Raises:
        ServiceUnavailableError: OpenFGA is on but not connected.
        RevokeInterruptedError: OpenFGA stopped answering part way. It names what was revoked.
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
    """End the records and then the grants of a removed namespace and of what was removed with it, children first.

    Call it only when the namespace and everything in `removed` are gone: a grant revoked earlier would leave an object
    that nobody can read, drop or recover. May be called again after a failure. Yields how many tuples each object lost,
    as they go.

    A `child` edge may name a table that nobody removed: one being created, or one between its two names in a rename. So a
    table that only an edge names is ended when it has no row or its row owes its `deregister`, and is otherwise left as
    it is.

    The order matters:

    - The root's `child` edge on its parent goes first. Through it, any grant left beneath gives sight of the parent.
    - An object's grants go after its records, and its `child` edge after its other grants. After a failure that edge is
      all that names the object, and the next call finds it by it.

    An object in the trash, or a destroyed table whose files are not deleted yet, keeps its records and grants until its
    purge. `root_uuid` is `None` when nothing records it any more, and then only `removed` is ended.
    """
    listed = [item.fga_object() for item in removed]
    seen: set[str] = await trashed_among(database, listed) if listed else set()
    roots = [fga_ids.namespace_object(root_uuid)] if root_uuid is not None else []
    ending = {*listed, *roots}
    if roots and (client := wired(context.settings, context.client)) is not None:
        yield len(await fga_writes.cut_reach(client, roots[0], actor=caller_subject(context.token), origin="lifecycle_delete", ending=ending))

    async def end_children(obj: str) -> AsyncIterator[int]:
        if (reading := wired(context.settings, context.client)) is None or not obj.startswith("namespace:"):
            return
        named = [held.user for held in await fga_reads.read_object_tuples(reading, obj) if held.relation == "child" and held.user and held.user not in seen]
        kept = await staying_among(database, named) if named else set()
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
                await object_endings.end_what_it_keeps(database, kind, uuid=uuid)
            case _:
                # The model also admits a view, for which the catalog keeps no records.
                pass
        yield await revoke_removed_object(context, obj, ending=ending)

    children_first = sorted(removed, key=lambda item: (item.kind == "namespace", -len(item.segments)))
    for obj in [*(item.fga_object() for item in children_first), *roots]:
        if obj not in seen:
            async for count in end(obj):
                yield count


async def orphaned_children(context: AuthzContext, database: Database, container: str, *, ended: set[str]) -> list[str]:
    """The uuids of the namespaces whose `parent` edge names `container`, except those in `ended` or in the trash.

    A delete sent again after a failure finds what the first try left only by this edge, the last tuple a revoke deletes.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    if (client := wired(context.settings, context.client)) is None:
        return []
    named = [
        held.object for held in await fga_reads.read_subject_tuples(client, container, "namespace") if held.relation == "parent" and held.object not in ended
    ]
    in_trash = await trashed_among(database, named) if named else set()
    return sorted(child.removeprefix("namespace:") for child in named if child not in in_trash)


async def namespaces_beneath(context: AuthzContext, database: Database, container: str) -> list[str]:
    """The uuids of the namespaces at any depth beneath `container` that are not in the trash, as their `parent` edges say.

    None with authorization off, when no edge is kept.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    found: set[str] = set()
    waiting = [container]
    while waiting:
        children = await orphaned_children(context, database, waiting.pop(), ended={fga_ids.namespace_object(uuid) for uuid in found})
        found.update(children)
        waiting.extend(fga_ids.namespace_object(uuid) for uuid in children)
    return sorted(found)
