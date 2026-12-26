"""Writes and deletes OpenFGA tuples, and writes one audit row for each.

Every write of tuples goes through this module, so that none is without its audit row. A new caller has to be allowed
under `banned-api` in `pyproject.toml`.
"""

import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from http import HTTPStatus
from typing import Any, Final, Literal, Protocol, cast

from lance_namespace import ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import (
    ClientTuple,
    ClientWriteRequest,
    ClientWriteRequestOnDuplicateWrites,
    ConflictOptions,
)
from openfga_sdk.exceptions import ApiException
from openfga_sdk.models.error_code import ErrorCode
from openfga_sdk.models.relationship_condition import RelationshipCondition

from lakehouse.governed import fga_reads
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.fga_ids import user_object
from lakehouse.governed.fga_model import (
    CHILD_EDGE_PARENT_TYPES,
    container_relation,
    hierarchy_edge_tuples,  # noqa: TID251 — the writes seed and move the edges
)
from lakehouse.governed.fga_resilience import DEFAULT_RETRY, FAIL_CLOSED, RetryPolicy, guarded, retrying


log = logging.getLogger(__name__)

#: OpenFGA's default `maxTuplesPerWrite`, which counts writes and deletes together.
TUPLES_PER_WRITE: Final = 100

#: Why a tuple was written or deleted. It is in the audit row, so that an auditor can tell a person's decision from a
#: grant that came with a create, a repair or a deletion.
TupleOrigin = Literal[
    "admin_api",
    "grant_api",
    "create",
    "project_create",
    "warehouse_create",
    # The grants that the release declares on warehouses that already exist.
    "warehouse_grant_backfill",
    # A lost tuple, written again from the catalog's own records. Nobody granted it.
    "registry_rebuild",
    # The delete of a tuple on an object that no longer exists.
    "drift_repair",
    # A lost link between a table or namespace and its container, written again. Nobody granted it.
    "link_repair",
    # The parent of a table that was renamed into another namespace.
    "rename",
    # Git declares the grant, or has stopped declaring it.
    "declaration",
    # The grace period of a dropped object has ended. Its bytes may still be there.
    "trash_expired",
    # The principal was removed from the estate.
    "principal_delete",
    # A grant that failed after its tuple had been written.
    "grant_taken_back",
    # A change of the authorization model (`lakehouse.governed.auth.tuple_migrations`).
    "tuple_migration",
    "lifecycle_delete",
]


def _audit_tuples(action: AuditAction, tuples: list[ClientTuple], actor: str, *, origin: TupleOrigin, **extra: str) -> None:
    """Write an audit row for each tuple that OpenFGA confirmed. A row about anything else must say so in `extra`."""
    for t in tuples:
        audit(action, AuditOutcome.SUCCESS, subject=actor, resource=t.object, grantee=t.user, relation=t.relation, origin=origin, **extra)


async def write_tuples(
    client: OpenFgaClient,
    tuples: list[ClientTuple],
    *,
    actor: str,
    origin: TupleOrigin,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> None:
    """Write tuples, all or none. One that is already there is no error, and is audited like the others.

    A tuple that is there under another condition, such as an end time, is replaced. OpenFGA cannot do that in one
    write, so the old one is deleted first. If the second step fails, the subject has no grant until the call is
    repeated. Two calls that replace the same tuple at once can also leave none.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer, after retries.
        InvalidInputError: A tuple stores the time that a check has to supply, or a condition that OpenFGA cannot read.
    """
    fga_reads.reject_stored_clock(tuples)

    async def _write() -> None:
        # The SDK reads a `ConflictOptions` here, which its annotation leaves out.
        conflict = {"conflict": ConflictOptions(on_duplicate_writes=ClientWriteRequestOnDuplicateWrites.IGNORE)}
        with fga_reads.conditions_judged(tuples):
            await client.write(ClientWriteRequest(writes=tuples), options=cast("dict[str, Any]", conflict))

    async def _do_write() -> None:
        try:
            await _write()
        except ApiException as exc:
            # A 409 can also be a conflict with another transaction. Then there is nothing to replace, and it is retried.
            if exc.status != HTTPStatus.CONFLICT or not (replaced := await _held_under_another_condition(client, tuples)):
                raise
            await delete_tuples(client, replaced, actor=actor, origin=origin, retry=retry)
            await _write()

    await guarded(
        client,
        _do_write,
        event="openfga_write_unavailable",
        retry=retry,
    )
    _audit_tuples(AuditAction.ACCESS_TUPLE_WRITE, tuples, actor, origin=origin)


async def _held_under_another_condition(client: OpenFgaClient, tuples: list[ClientTuple]) -> list[ClientTuple]:
    """The stored tuples that differ from the ones asked for only in their condition."""
    held: list[ClientTuple] = []
    for asked in tuples:
        found, _ = await fga_reads.read_tuples(client, user=asked.user, relation=asked.relation, obj=asked.object, page_size=1)
        held.extend(standing for standing in found if _condition(standing) != _condition(asked))
    return held


async def is_stored(client: OpenFgaClient, tup: ClientTuple) -> bool:
    """Whether OpenFGA holds the tuple under the same condition, so that writing it would change nothing.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    found, _ = await fga_reads.read_tuples(client, user=tup.user, relation=tup.relation, obj=tup.object, page_size=1)
    return any(_condition(standing) == _condition(tup) for standing in found)


def _condition(tup: ClientTuple) -> tuple[str, dict[str, Any]] | None:
    """The name and context of a tuple's condition, if it has one."""
    return None if tup.condition is None else (tup.condition.name, dict(tup.condition.context or {}))


async def grant_on_create(
    client: OpenFgaClient,
    *,
    owner: str | None,
    obj: str,
    actor: str,
    origin: TupleOrigin,
    parent_object: str | None = None,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> None:
    """Write the owner of a new object and its place in the hierarchy, in one write that can be repeated.

    Args:
        client: The OpenFGA client.
        owner: The principal who becomes the owner. Pass `None` for a service, which would otherwise keep the right to
            drop and share everything it creates. The object's parents still give it owners.
        obj: The object in OpenFGA, which for a table or a namespace has its uuid.
        actor: The principal for the audit.
        origin: The reason for the audit.
        parent_object: The object it is in. A top-level namespace is in its warehouse.
        retry: When to retry a write.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    tuples = [ClientTuple(user=user_object(owner), relation="owner", object=obj)] if owner is not None else []
    if parent_object:
        tuples.extend(hierarchy_edge_tuples(child_object=obj, parent_object=parent_object))
    if not tuples:
        return
    await write_tuples(
        client,
        tuples,
        actor=actor,
        origin=origin,
        retry=retry,
    )


async def grant_before_arrival(client: OpenFgaClient, *, owner: str | None, obj: str, actor: str, origin: TupleOrigin, parent_object: str) -> None:
    """Write the owner and the `parent` edge of a namespace that is about to be created.

    Write its `child` edge with `name_child` once the namespace exists. That edge lets whoever has a grant on the child
    see the parent, so for a create that failed it would let its caller see the parent for good.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    forward, _ = _link_by_direction(obj, parent_object)
    owned = [ClientTuple(user=user_object(owner), relation="owner", object=obj)] if owner is not None else []
    await write_tuples(client, [*owned, forward], actor=actor, origin=origin)


def _delete_reported_absent(exc: ApiException) -> bool:
    """Whether OpenFGA refused a delete because the tuple was not there.

    It says the same about a relation that the model does not have. `on_missing_deletes=IGNORE` would hide the
    difference from a real delete, which the audit needs.
    """
    return bool(exc.status == 400 and exc.code == ErrorCode.WRITE_FAILED_DUE_TO_INVALID_INPUT)


class TupleStore(Protocol):
    """The signature that `write_tuples` and `delete_tuples` share."""

    async def __call__(self, client: OpenFgaClient, tuples: list[ClientTuple], /, *, actor: str, origin: TupleOrigin) -> object: ...


class RevokeInterruptedError(ServiceUnavailableError):
    """OpenFGA stopped answering before all tuples were deleted."""

    #: The tuples that were deleted before that. Count them in any report of what was revoked.
    removed: list[ClientTuple]

    def __init__(self, *, removed: list[ClientTuple]) -> None:
        super().__init__("authorization service unavailable")
        self.removed = removed


async def delete_tuples(
    client: OpenFgaClient,
    tuples: Sequence[ClientTuple],
    *,
    actor: str,
    origin: TupleOrigin,
    retry: RetryPolicy = DEFAULT_RETRY,
) -> list[ClientTuple]:
    """Delete tuples in the order given, and return the ones that were there.

    Each is a write of its own, because one missing tuple would make OpenFGA refuse a whole batch. What was deleted
    before a failure stays deleted and is audited.

    Raises:
        RevokeInterruptedError: OpenFGA did not answer, after retries. It has the tuples deleted until then.
    """
    if not tuples:
        return []

    @retrying(retry)
    async def _delete_one(t: ClientTuple) -> None:
        await client.write(ClientWriteRequest(deletes=[t]))

    removed: list[ClientTuple] = []
    absent: list[ClientTuple] = []
    try:
        for t in tuples:
            if await _delete_unless_absent(_delete_one, t, removed=removed):
                removed.append(t)
            else:
                absent.append(t)
    finally:
        # In `finally`, so that the tuples deleted before a failure are audited too. A tuple that was not there has its
        # own reason: with a misspelled relation, the grant that was meant still exists.
        _audit_tuples(AuditAction.ACCESS_TUPLE_DELETE, removed, actor, origin=origin)
        _audit_tuples(AuditAction.ACCESS_TUPLE_DELETE, absent, actor, origin=origin, reason="tuple_absent")
    return removed


async def _delete_unless_absent(delete_one: Callable[[ClientTuple], Awaitable[None]], t: ClientTuple, *, removed: list[ClientTuple]) -> bool:
    """Delete one tuple. False where it was not there."""
    try:
        await delete_one(t)
    except FAIL_CLOSED as exc:
        if isinstance(exc, ApiException) and _delete_reported_absent(exc):
            log.debug("openfga_delete_absent_skipped")
            return False
        log.exception("openfga_delete_unavailable")
        raise RevokeInterruptedError(removed=list(removed)) from exc
    return True


async def revoke_undeclared(
    client: OpenFgaClient,
    declared: Collection[ClientTuple],
    *,
    obj: str,
    relation: str,
    own: Collection[str],
    actor: str,
    origin: TupleOrigin,
) -> list[ClientTuple]:
    """Delete the grants of the release's own accounts that the release no longer declares, and return them.

    Grants to any other principal were made through the API and stay.

    Args:
        client: The OpenFGA client.
        declared: The tuples that the release declares on the object.
        obj: The object.
        relation: The only relation that is looked at.
        own: The release's own accounts, as OpenFGA users.
        actor: The principal for the audit.
        origin: The reason for the audit.
    """
    kept = {(t.user, t.relation) for t in declared}
    held = await fga_reads.read_all_tuples(client, obj=obj, relation=relation)
    stale = [found for found in held if found.user in own and (found.user, found.relation) not in kept]
    return await delete_tuples(client, stale, actor=actor, origin=origin)


async def commit_unless_changed(
    client: OpenFgaClient,
    *,
    deletes: list[ClientTuple],
    writes: list[ClientTuple],
    actor: str,
    origin: TupleOrigin,
) -> bool:
    """Delete and write tuples in one step, only if every delete is there and every write is not.

    False means that another writer came first and nothing was changed: read the tuples again. It is never retried here,
    because a retry of a write whose answer was lost would be refused as if another writer had come first.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer, and the change may or may not have been made.
    """
    fga_reads.reject_stored_clock(writes)
    try:
        await client.write(ClientWriteRequest(writes=writes or None, deletes=deletes or None))
    except FAIL_CLOSED as exc:
        if isinstance(exc, ApiException) and (_delete_reported_absent(exc) or exc.status == HTTPStatus.CONFLICT):
            return False
        log.exception("openfga_write_unavailable")
        raise ServiceUnavailableError("authorization service unavailable") from exc
    _audit_tuples(AuditAction.ACCESS_TUPLE_DELETE, deletes, actor, origin=origin)
    _audit_tuples(AuditAction.ACCESS_TUPLE_WRITE, writes, actor, origin=origin)
    return True


def _link_by_direction(obj: str, parent: str) -> tuple[ClientTuple, list[ClientTuple]]:
    """The `parent` edge between two objects, and the `child` edge if the parent's type has one."""
    forward, *inverse = hierarchy_edge_tuples(child_object=obj, parent_object=parent)
    return forward, inverse


async def move_parent(client: OpenFgaClient, *, obj: str, source: str, destination: str, actor: str, origin: TupleOrigin) -> bool:
    """Replace an object's `parent` edge in one step, so that it never inherits from both parents or from none.

    False means that the edges were not as expected and nothing was changed.

    The `child` edges are the caller's to change: `unname_child` after this, and `name_child` once the object has
    arrived. Removing a parent also ends every object that its `child` edges name.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer, and the move may or may not have been made.
    """
    left, _ = _link_by_direction(obj, source)
    entered, _ = _link_by_direction(obj, destination)
    return await commit_unless_changed(client, deletes=[left], writes=[entered], actor=actor, origin=origin)


async def leave_parent(client: OpenFgaClient, *, obj: str, parent: str, actor: str, origin: TupleOrigin) -> bool:
    """Delete one `parent` edge of an object that has two. False where the edge was not there.

    The `child` edge is the caller's to delete (`unname_child`).

    Raises:
        ServiceUnavailableError: OpenFGA did not answer, and the edge may or may not have been deleted.
    """
    left, _ = _link_by_direction(obj, parent)
    return await commit_unless_changed(client, deletes=[left], writes=[], actor=actor, origin=origin)


async def name_child(client: OpenFgaClient, *, obj: str, parent: str, actor: str, origin: TupleOrigin) -> None:
    """Write the `child` edge, if the parent's type has one. It can be repeated.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    _, inverse = _link_by_direction(obj, parent)
    if inverse:
        await write_tuples(client, inverse, actor=actor, origin=origin)


async def restore_link(client: OpenFgaClient, *, obj: str, parent: str, actor: str, origin: TupleOrigin) -> list[ClientTuple]:
    """Write whichever of the two tuples that link `obj` to `parent` is missing, and return those written.

    It does not look at other parents. A caller must make sure that `obj` has none, or it would have two.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer, after retries.
    """
    missing = [edge for edge in hierarchy_edge_tuples(child_object=obj, parent_object=parent) if not await is_stored(client, edge)]
    if missing:
        await write_tuples(client, missing, actor=actor, origin=origin)
    return missing


async def unname_child(client: OpenFgaClient, *, obj: str, parent: str, actor: str, origin: TupleOrigin) -> None:
    """Delete the `child` edge, if there is one. It can be repeated.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    _, inverse = _link_by_direction(obj, parent)
    await delete_tuples(client, inverse, actor=actor, origin=origin)


async def revoke_object_tuples(
    client: OpenFgaClient,
    obj: str,
    *,
    actor: str,
    origin: TupleOrigin,
    retry: RetryPolicy = DEFAULT_RETRY,
    ending: Collection[str] = (),
) -> list[ClientTuple]:
    """Delete every tuple on an object, and its `child` edge on its parent. Return the ones that were there.

    The caller names the principals who lost access from what is returned. Objects beneath this one keep their tuples.

    The order matters where a failure stops the call. The `child` edge goes first, because through it any grant left on
    the object still shows the parent to its holder. The object's edge to its parent goes last, because a retry finds the
    `child` edge by it. Where the parent is itself being removed, the `child` edge goes after the grants, because the removal of the
    parent finds the object again by that edge.

    Args:
        client: The OpenFGA client.
        obj: The object that was removed.
        actor: The principal for the audit.
        origin: The reason for the audit.
        retry: When to retry a read or a delete.
        ending: The containers that are being removed together with the object.

    Raises:
        RevokeInterruptedError: OpenFGA stopped answering. It has the tuples deleted until then.
    """
    tuples = await fga_reads.read_object_tuples(client, obj, retry=retry)
    if not tuples:
        return []
    containing = container_relation(obj)
    parents = [t for t in tuples if t.relation == containing]
    parent, reach = _reach_of(obj, parents)
    rungs = [t for t in tuples if t.relation != containing]
    return await delete_tuples(
        client,
        [*rungs, *reach, *parents] if parent in ending else [*reach, *rungs, *parents],
        actor=actor,
        origin=origin,
        retry=retry,
    )


async def cut_reach(
    client: OpenFgaClient,
    obj: str,
    *,
    actor: str,
    origin: TupleOrigin,
    ending: Collection[str] = (),
    retry: RetryPolicy = DEFAULT_RETRY,
) -> list[ClientTuple]:
    """Delete an object's `child` edge on its parent, unless the parent is in `ending`, and return what was deleted.

    Do this first when removing an object with everything beneath it. No grant left in there then shows the parent to its
    holder, however far the rest gets.

    Raises:
        RevokeInterruptedError: OpenFGA did not answer, and the edge may still be there.
    """
    containing = container_relation(obj)
    parent, reach = _reach_of(obj, [t for t in await fga_reads.read_object_tuples(client, obj, retry=retry) if t.relation == containing])
    if parent in ending:
        return []
    return await delete_tuples(client, reach, actor=actor, origin=origin, retry=retry)


def _reach_of(obj: str, parents: Sequence[ClientTuple]) -> tuple[str | None, list[ClientTuple]]:
    """The object's parent, and the `child` edge on it if its type has one. A read of the object does not return that edge."""
    parent = next((t.user for t in parents if t.user), None)
    return parent, [ClientTuple(user=obj, relation="child", object=parent)] if parent and parent.split(":", 1)[0] in CHILD_EDGE_PARENT_TYPES else []


__all__ = [
    "TUPLES_PER_WRITE",
    "ClientTuple",
    "RelationshipCondition",
    "RevokeInterruptedError",
    "TupleOrigin",
    "TupleStore",
    "commit_unless_changed",
    "cut_reach",
    "delete_tuples",
    "grant_before_arrival",
    "grant_on_create",
    "is_stored",
    "leave_parent",
    "move_parent",
    "name_child",
    "restore_link",
    "revoke_object_tuples",
    "revoke_undeclared",
    "unname_child",
    "write_tuples",
]
