"""The grants every warehouse carries: its project edge and the maintenance rung of the release's own accounts."""

from openfga_sdk import OpenFgaClient

from catalog.api.authz.context import AuthzContext
from catalog.api.authz.decisions import wired
from catalog.core.config import CatalogAuthzSettings, CatalogLineageSettings, Settings
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.governed.machine_identity import ServicePrincipal


__all__ = [
    "cascade_tuples",
    "converge_warehouse_grants",
    "maintainer_tuples",
    "own_users",
    "seed_warehouse",
]


async def seed_warehouse(
    context: AuthzContext,
    *,
    warehouse_id: str,
    project: str,
) -> None:
    """Write a new warehouse's grants: `cascade_tuples`, and `owner` for a creator who is a person.

    Does nothing where authorization is off or nobody is signed in. May be repeated. `fga_writes.grant_on_create` cannot
    write these: a warehouse's parent relation is `project`, and OpenFGA refuses its `parent` edge on one.

    Raises:
        ServiceUnavailableError: Authorization is on and unwired, or OpenFGA did not answer.
    """
    if context.token is None or (client := wired(context.settings, context.client)) is None:
        return
    obj = fga_ids.warehouse_object(warehouse_id)
    # A machine that creates a warehouse holds nothing on it: the project's admins own it through the project edge.
    owner = (
        []
        if isinstance(context.token, ServicePrincipal)
        else [fga_writes.ClientTuple(user=fga_ids.user_object(context.token.subject), relation="owner", object=obj)]
    )
    await fga_writes.write_tuples(  # noqa: TID251
        client,
        [*owner, *cascade_tuples(context.settings, warehouse_id=warehouse_id, project=project)],
        actor=context.token.subject,
        origin="warehouse_create",
    )


def cascade_tuples(settings: CatalogAuthzSettings, *, warehouse_id: str, project: str) -> list[fga_writes.ClientTuple]:
    """A warehouse's project edge and its maintenance grants, which every namespace and table in it inherits.

    The creator's `owner` is left out, because the backfill writes these too and would make its caller an owner of every
    warehouse.
    """
    obj = fga_ids.warehouse_object(warehouse_id)
    return [
        fga_writes.ClientTuple(user=fga_ids.project_object(project), relation="project", object=obj),
        # No wider rung: maintenance rewrites how a table is stored and must not be able to drop it or change its rows.
        *maintainer_tuples(settings, obj),
    ]


def maintainer_tuples(settings: CatalogAuthzSettings, obj: str) -> list[fga_writes.ClientTuple]:
    """The maintenance rung of each of `LANCE_FGA_MAINTAINERS` on the warehouse `obj`."""
    return [fga_writes.ClientTuple(user=fga_ids.user_object(subject), relation="maintenance", object=obj) for subject in settings.fga_maintainers]


def own_users(settings: CatalogLineageSettings) -> set[str]:
    """The release's own accounts (`LANCE_OWN_ACCOUNTS`) as the users a tuple names."""
    return {fga_ids.user_object(account) for account in settings.own_accounts}


async def converge_warehouse_grants(
    client: OpenFgaClient | None,
    settings: Settings,
    *,
    warehouse_id: str,
    project: str,
    actor: str,
) -> int:
    """Bring an existing warehouse's grants up to the current `LANCE_FGA_MAINTAINERS`. May be repeated.

    Writes `cascade_tuples`, and takes the maintenance rung back from each of the release's own accounts that is no longer
    a maintainer.

    Returns:
        The number of tuples asserted, held already or not, plus those revoked. Zero where authorization is off.

    Raises:
        ServiceUnavailableError: Authorization is on and unwired, or OpenFGA did not answer.
    """
    if (client := wired(settings, client)) is None:
        return 0
    tuples = cascade_tuples(settings, warehouse_id=warehouse_id, project=project)
    await fga_writes.write_tuples(client, tuples, actor=actor, origin="warehouse_grant_backfill")  # noqa: TID251
    own = own_users(settings)
    revoked = await fga_writes.revoke_undeclared(  # noqa: TID251 — the converge's revoking site
        client, tuples, obj=fga_ids.warehouse_object(warehouse_id), relation="maintenance", own=own, actor=actor, origin="warehouse_grant_backfill"
    )
    return len(tuples) + len(revoked)
