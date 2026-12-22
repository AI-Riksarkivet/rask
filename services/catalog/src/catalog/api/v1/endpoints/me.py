"""The endpoint that describes the signed-in caller to themself: identity, standing and projects.

Any verified token is answered, since it says nothing about anybody else. The authorization lookups only inform the
caller and gate nothing, so an OpenFGA outage leaves them unanswered and never fails the request.
"""

import asyncio
import logging

from fastapi import APIRouter
from lance_namespace import LanceNamespaceError, ServiceUnavailableError, UnauthenticatedError
from openfga_sdk import OpenFgaClient
from sqlalchemy.exc import SQLAlchemyError

from catalog.api.authz import decisions
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep
from catalog.api.security import Caller
from catalog.schemas import MeLookup, MeProject, MeResponse
from catalog.services import principal_profiles, row_locks
from lakehouse.database import Database
from lakehouse.governed import fga_reads, fga_resilience
from lakehouse.governed.idp_identity import PersonPrincipal
from lakehouse.governed.settings import FgaSettings


log = logging.getLogger(__name__)

management_router = APIRouter(prefix="/management/v1/me", tags=["me"])

#: The time all the OpenFGA lookups share. Each is tried once: the client's default retries alone can take longer.
_LOOKUP_BUDGET_SECONDS = 2.0


def _claim(token: Caller, name: str) -> str | None:
    """A display claim of a person's token, `None` when it is absent, empty or not text. Only people have any."""
    if not isinstance(token, PersonPrincipal):
        return None
    value = getattr(token.claims, name, None)
    return value if isinstance(value, str) and value else None


async def _estate_standing(client: OpenFgaClient, settings: FgaSettings, sub: str, *, relation: str, deadline: float) -> bool | None:
    """Whether the caller holds `relation` on the estate root; `None` when OpenFGA does not answer in time."""
    try:
        async with asyncio.timeout_at(deadline):
            return await fga_reads.check(client, user=sub, relation=relation, obj=settings.fga_root_object, retry=fga_resilience.ONE_ATTEMPT)
    except ServiceUnavailableError, TimeoutError:
        log.warning("me_estate_standing_unavailable", extra={"relation": relation})
        return None


async def _project_ids(client: OpenFgaClient, settings: FgaSettings, sub: str, *, relation: str, deadline: float) -> list[str] | None:
    """The ids of the projects the caller holds `relation` on, sorted; `None` when OpenFGA does not finish in time."""
    try:
        async with asyncio.timeout_at(deadline):
            listing = await fga_reads.list_objects(
                client,
                user=sub,
                relation=relation,
                object_type="project",
                deadline_seconds=settings.fga_list_deadline_seconds,
                retry=fga_resilience.ONE_ATTEMPT,
            )
    except ServiceUnavailableError, TimeoutError:
        log.warning("me_projects_unavailable", extra={"relation": relation})
        return None
    return None if listing.timed_out else sorted(o.removeprefix("project:") for o in listing.objects)


async def _record_sighting(database: Database, token: Caller) -> None:
    """Write the caller's profile from its verified token. A failure is logged only, and the next sign-in tries again."""
    try:
        # The wait is bounded, since an offboarding of the caller holds the profile's lock until it commits.
        async with database.writing() as session, row_locks.waiting_at_most(session, what="the caller's profile"):
            await principal_profiles.record_sighting(session, principal_profiles.seen_in(token))
    except (LanceNamespaceError, SQLAlchemyError, OSError) as exc:
        # The class alone, because the text may carry the statement's parameters: the caller's name and email.
        log.warning("principal_profile_not_written", extra={"error_type": type(exc).__name__})


@management_router.get("")
async def get_me(context: AuthzContextDep, database: DatabaseDep) -> MeResponse:
    """Describe the signed-in caller: who they are, whether they administer the estate, and the projects they belong to.

    Any verified token is answered; a call without one is refused with 401. When an authorization lookup does not answer in
    time, the call still succeeds: `unanswered` names the lookup, and its field reads as false or empty. With authorization
    switched off, `estate_admin` and `can_create_project` are true and `projects` is empty.

    `catalog_version` is the version of the catalog that answers, null when it was built without one. While `read_only` is
    true, every request that writes is refused with 503.

    The call also records the caller's name and email from the token, so that others can find them with
    `POST /management/v1/principals/search`.
    """
    # With authorization off the router lets an anonymous call through.
    if context.token is None:
        raise UnauthenticatedError("authentication required")
    await _record_sighting(database, context.token)
    caller = context.token

    def described(*, estate_admin: bool, can_create_project: bool, projects: list[MeProject], unanswered: list[MeLookup]) -> MeResponse:
        return MeResponse(
            sub=caller.subject,
            name=_claim(caller, "name"),
            email=_claim(caller, "email"),
            estate_admin=estate_admin,
            can_create_project=can_create_project,
            projects=projects,
            catalog_version=context.settings.image_version or None,
            read_only=context.settings.maintenance_read_only,
            unanswered=unanswered,
        )

    if (client := decisions.wired(context.settings, context.client)) is None:
        # With authorization off no endpoint refuses anybody, so the caller can do everything.
        return described(estate_admin=True, can_create_project=True, projects=[], unanswered=[])
    # The admin list before the member list, so that running out of time costs the weaker one.
    deadline = asyncio.get_running_loop().time() + _LOOKUP_BUDGET_SECONDS
    estate_admin = await _estate_standing(client, context.settings, context.token.subject, relation="can_administer_estate", deadline=deadline)
    can_create_project = await _estate_standing(client, context.settings, context.token.subject, relation="can_create_project", deadline=deadline)
    admin_ids = await _project_ids(client, context.settings, context.token.subject, relation="can_administer", deadline=deadline)
    member_ids = await _project_ids(client, context.settings, context.token.subject, relation="member", deadline=deadline)
    looked_up: dict[MeLookup, object] = {
        "estate_admin": estate_admin,
        "can_create_project": can_create_project,
        "admin_projects": admin_ids,
        "member_projects": member_ids,
    }
    # The authorization model makes every admin a member, so an administered project is in both lists.
    projects = [MeProject(project=p, role="admin") for p in admin_ids or []]
    admin_set = set(admin_ids or [])
    projects += [MeProject(project=p, role="member") for p in member_ids or [] if p not in admin_set]
    return described(
        estate_admin=bool(estate_admin),
        can_create_project=bool(can_create_project),
        projects=projects,
        unanswered=[lookup for lookup, answer in looked_up.items() if answer is None],
    )
