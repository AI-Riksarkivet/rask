"""Finds and revokes every direct grant to one principal or role.

Nothing here may leave a project with no administrator, whether the subject is one itself or is part of a chain of roles
through which the project reaches its administrators.
"""

from collections.abc import Sequence
from functools import lru_cache
from typing import TYPE_CHECKING

from lance_namespace import ConcurrentModificationError

from catalog.services import project_admins
from lakehouse.governed import fga_model, fga_reads, fga_writes


if TYPE_CHECKING:
    from openfga_sdk.client import OpenFgaClient


def _holds_directly(type_definition: dict[str, object], user_type: str, relation: str | None) -> bool:
    metadata = type_definition.get("metadata") or {}
    relations = (metadata.get("relations") if isinstance(metadata, dict) else None) or {}
    return any(
        t.get("type") == user_type and t.get("relation") == relation and not t.get("wildcard")
        for meta in relations.values()
        for t in meta.get("directly_related_user_types") or []
    )


@lru_cache
def types_holding(user_type: str, relation: str | None) -> tuple[str, ...]:
    """The object types that can be granted directly to `user_type`, or to `user_type#relation`. Wildcards do not count."""
    return tuple(sorted(td["type"] for td in fga_model.load_model()["type_definitions"] if _holds_directly(td, user_type, relation)))


async def tuples_naming(client: OpenFgaClient, user: str) -> list[fga_reads.StoredTuple]:
    """Every direct tuple that names `user`, written `user:<key>` or `<type>:<id>#<relation>`."""
    # OpenFGA reads a user's tuples only within one object type.
    subject, _, relation = user.partition("#")
    found: list[fga_reads.StoredTuple] = []
    for fga_type in types_holding(subject.split(":", 1)[0], relation or None):
        found.extend(await fga_reads.read_subject_tuples(client, user, fga_type))
    return found


def _decides_who_administers(t: fga_writes.ClientTuple) -> bool:
    return project_admins.is_admin(t) or project_admins.is_assignment(t)


async def refuse_stranding(
    client: OpenFgaClient, user: str, naming: Sequence[fga_writes.ClientTuple], *, who: str, permit: project_admins.Permit | None = None
) -> None:
    """Refuse to end `user` where a project would be left with no administrator.

    Args:
        client: The OpenFGA client.
        user: The subject that is ending.
        naming: What `tuples_naming` answered for `user`.
        who: How the message names the subject.
        permit: Called first, with the `admin` of each project `user` helps to administer. It raises to refuse the caller.

    Raises:
        ConcurrentModificationError: A project would have no administrator. Nothing was revoked.
    """
    deciding = [t for t in naming if _decides_who_administers(t)]
    scope = await project_admins.administrations(client, deciding)
    if permit is not None:
        await permit(project_admins.touched(scope, deciding))
    gone = frozenset((user, t.object) for t in deciding)
    if stranded := sorted(project for project, administration in scope.items() if not administration.survives(gone)):
        raise ConcurrentModificationError(f"{who} is the last administrator {', '.join(stranded)} reaches — grant another admin first; nothing was revoked")


async def revoke_naming(
    client: OpenFgaClient,
    user: str,
    naming: Sequence[fga_writes.ClientTuple],
    *,
    actor: str,
    origin: fga_writes.TupleOrigin,
    permit: project_admins.Permit | None = None,
) -> list[fga_writes.ClientTuple]:
    """Revoke every tuple in `naming`, and return those removed.

    Project admins and role assignments go through `project_admins.withdraw`, which also holds against a concurrent
    change of a project's administrators, and which calls `permit`.
    """
    arbitrated = [fga_writes.ClientTuple(user=user, relation=t.relation, object=t.object) for t in naming if _decides_who_administers(t)]
    rest = [fga_writes.ClientTuple(user=t.user, relation=t.relation, object=t.object) for t in naming if not _decides_who_administers(t)]
    removed = await project_admins.withdraw(client, arbitrated, actor=actor, origin=origin, permit=permit)
    if rest:
        removed.extend(await fga_writes.delete_tuples(client, rest, actor=actor, origin=origin))  # noqa: TID251
    return removed
