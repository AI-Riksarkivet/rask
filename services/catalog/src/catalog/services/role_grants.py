"""Ends a role in OpenFGA and in the catalog's database.

The order matters. The tuples that name the role, its owners and its assignees go first, then its row, and its `project` tuple last. A
failure can therefore leave a grant missing but never one too many. Until the row is gone the `project` tuple still decides
who may delete the role, so the delete can be repeated. A `project` tuple left after the row grants nothing.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from lance_namespace import ServiceUnavailableError

from catalog.services import project_admins, roles, subject_tuples
from lakehouse.governed import fga_reads, fga_writes


if TYPE_CHECKING:
    from openfga_sdk.client import OpenFgaClient
    from sqlmodel.ext.asyncio.session import AsyncSession

    from catalog.schemas import RoleRecord
    from catalog.services.events_owed import OwedEvent
    from lakehouse.database import Database


log = logging.getLogger(__name__)


async def _on(client: OpenFgaClient, obj: str) -> list[fga_writes.ClientTuple]:
    return [fga_writes.ClientTuple(user=t.user, relation=t.relation, object=obj) for t in await fga_reads.read_object_tuples(client, obj) if t.object == obj]


async def end_role(
    client: OpenFgaClient | None,
    role: RoleRecord,
    *,
    database: Database,
    actor: str,
    permit: project_admins.Permit | None = None,
    owe: Callable[[AsyncSession], Awaitable[OwedEvent | None]] | None = None,
) -> tuple[list[fga_writes.ClientTuple], OwedEvent | None]:
    """Delete the role's row and every tuple that names it or is on it.

    Args:
        client: The OpenFGA client, or `None` where authorization is off and only the row is deleted.
        role: The role to end.
        database: The catalog's database.
        actor: Who ends it, for the audit trail.
        permit: Called with the projects whose `admin` reaches the role, since they lose those administrators. It is called
            before anything is revoked and again before each removal.
        owe: Records the event to announce, in the transaction that deletes the row.

    Returns:
        The tuples removed, and what `owe` recorded.

    Raises:
        ConcurrentModificationError: A project would be left with nobody to administer it.
        ServiceUnavailableError: OpenFGA or the database did not answer. What was revoked stays revoked.
        CommitOutcomeUnknownError: The row may be deleted. Its `project` tuple is kept, since the role may still stand.
    """
    if client is None:
        async with database.writing() as session:
            await roles.end_role(session, role.id)
            owed = await owe(session) if owe is not None else None
        return [], owed
    subject, obj = roles.assignees_of(role.id), roles.role_object(role.id)
    naming = await subject_tuples.tuples_naming(client, subject)
    await subject_tuples.refuse_stranding(client, subject, naming, who=f"role {role.name!r}", permit=permit)
    removed = await subject_tuples.revoke_naming(client, subject, naming, actor=actor, origin="lifecycle_delete", permit=permit)
    if owners := [t for t in await _on(client, obj) if t.relation == roles.OWNER]:
        removed.extend(await fga_writes.delete_tuples(client, owners, actor=actor, origin="lifecycle_delete"))  # noqa: TID251
    # Read once no owner is left, since an owner may have put someone in the role until then.
    on_it = await _on(client, obj)
    if assigned := [t for t in on_it if t.relation != "project"]:
        removed.extend(await project_admins.withdraw(client, assigned, actor=actor, origin="lifecycle_delete", permit=permit))
    async with database.writing() as session:
        await roles.end_role(session, role.id)
        owed = await owe(session) if owe is not None else None
    if edge := [t for t in on_it if t.relation == "project"]:
        try:
            removed.extend(await fga_writes.delete_tuples(client, edge, actor=actor, origin="lifecycle_delete"))  # noqa: TID251
        except ServiceUnavailableError:
            log.exception("role_edge_not_removed", extra={"role": obj})
    return removed, owed
