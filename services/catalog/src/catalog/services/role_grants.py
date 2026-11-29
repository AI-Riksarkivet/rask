"""How a role is ended, in OpenFGA and in the catalog's database, by the one path both doors that end a role take
([[LH-557]]): the role delete door and the project delete door, each of which files what the ending announces before it
(``catalog.api.announcing.role_ending``, [[LH-576]]).

A role's tuples are of two kinds: those NAMING it, where ``role:<uuid>#assignee`` is the subject (a rung on an object,
another role's assignee, a project's ``admin``), and those ON it (its assignees and its ``project`` edge). Ending a role
removes both, so nothing a role was granted survives it, and a role made later under its name is another uuid.

The order keeps a failure to a grant missing, never one too many (ADR 0230 §6): the grants naming the role and its
assignees go first, then its row is deleted in a transaction of its own, and the ``project`` edge goes last. Until the
row is deleted the role is listed and its ``can_delete`` still resolves through the edge, so the door can be called
again; once it is deleted, an edge whose removal failed names an object that grants nothing, which no door reaches. A
delete whose commit outcome is unknown removes nothing after it: the role may stand, and its edge is what governs it.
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


async def end_role(
    client: OpenFgaClient | None,
    role: RoleRecord,
    *,
    database: Database,
    actor: str,
    permit: project_admins.Permit | None = None,
    owe: Callable[[AsyncSession], Awaitable[OwedEvent | None]] | None = None,
) -> tuple[list[fga_writes.ClientTuple], OwedEvent | None]:
    """End ``role``: every tuple naming it and on it, and its row; the tuples removed, and what ``owe`` wrote in the
    transaction that deletes the row (the role's end, announced with it). With ``client`` ``None`` (authorization off)
    only the row is deleted. ``permit`` is asked with the projects whose ``admin`` reaches the role, since ending it
    unmakes those administrators, before anything is revoked and again on the read each removal is judged by.

    Raises:
        ConcurrentModificationError: Ending it would leave a project nobody administers; nothing was changed.
        ServiceUnavailableError: OpenFGA or the catalog's database did not answer; what was revoked stays revoked.
        CommitOutcomeUnknownError: The row's delete may have applied; the ``project`` edge is left as it was.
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
    on_it = [fga_writes.ClientTuple(user=t.user, relation=t.relation, object=obj) for t in await fga_reads.read_object_tuples(client, obj) if t.object == obj]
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
