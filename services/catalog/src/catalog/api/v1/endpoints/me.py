"""``GET /management/v1/me`` — the signed-in caller's self-describe: verified identity claims + effective standing.

The console shell needs one cheap call to render *who am I and what am I* — the verified subject, the
display claims, whether the caller is an estate admin, and which tenants they belong to (and at what
role). Everything here is DERIVED from the verified token + OpenFGA; nothing is caller-supplied, and the
response never discloses anything about *other* principals (unlike ``/management/v1/projects``, which names
each tenant's admins and so answers a caller their own tenants, and every tenant only to an estate observer —
this route needs no FGA gate because its data scope is the caller themself).

**Authenticated-only, no authorization gate.** Any VERIFIED token gets a 200; anonymous is 401 (there is
no self to describe). ``/management/v1/me`` matches no resource prefix in ``route_guard.authorize``, so the router-wide
gate contributes only its 401/503 pre-path checks when FGA is on — the 401 floor is enforced here
explicitly so it also holds with FGA off.

**Display-only FGA lookups, degrading — never a 5xx.** ``estate_admin`` is ``can_administer_estate`` on the
fixed root object (``settings.fga_root_object``): the estate owner's standing, which no door asks, so the shell can
decide whether to offer the estate-admin areas, each of whose doors asks a verb of its own. ``can_create_project`` is
that verb on the same object, the one ``POST /management/v1/projects`` asks, so the shell offers the create to exactly
the callers the door admits.
``projects`` comes from the #51 ``fga_reads.list_objects`` wrapper on the ``project`` type — ``can_administer``
first, then ``member`` (the model folds admins into members, so the admin-first pass wins the dedupe).
All lookups share one 2s wall-clock budget and each degrades on its own outage/expiry: an OpenFGA
brownout costs display fidelity, never the whole self-describe, and the answer names each lookup that did not answer
(``unanswered``), so the shell says "could not be read" rather than showing an empty state. None of them are audited — the #41 trail
records authorization *decisions* (allow/deny gates), and these gate nothing (the ``/management/v1/projects``
``_admins_for`` precedent). FGA off → ``estate_admin=true``, ``projects=[]`` (dev parity: every
``require_*`` gate is a no-op there, so the caller genuinely can do everything).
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

# ONE wall-clock budget for all the display-only FGA lookups (estate check + the two project lists,
# sequential). Same rationale as /management/v1/projects' _ADMINS_TIMEOUT_SECONDS: a caller gives the whole request
# a few seconds, and the wrapper's default bounded-retry ladder alone can exceed it — so each call runs a single
# attempt (retry=fga_resilience.ONE_ATTEMPT) under the shared deadline and degrades on expiry.
_LOOKUP_BUDGET_SECONDS = 2.0


def _claim(token: Caller, name: str) -> str | None:
    """A non-empty string display claim off a person's verified token (``extra='allow'`` keeps them), else ``None``.

    A service account's token carries no display claim, so it describes itself by its principal alone.
    """
    if not isinstance(token, PersonPrincipal):
        return None
    value = getattr(token.claims, name, None)
    return value if isinstance(value, str) and value else None


async def _estate_standing(client: OpenFgaClient, settings: FgaSettings, sub: str, *, relation: str, deadline: float) -> bool | None:
    """Whether the caller holds ``relation`` on the fixed root object; ``None`` when OpenFGA cannot say.

    Display-only (gates nothing here), so it is not audited, and an OpenFGA outage or budget expiry is answered ``None``,
    which the caller reads as ``False`` and names among ``unanswered`` — fail-safe: a broken authz layer must never paint
    admin surfaces onto the shell (each door behind them still fails closed on its own).
    """
    try:
        async with asyncio.timeout_at(deadline):
            return await fga_reads.check(client, user=sub, relation=relation, obj=settings.fga_root_object, retry=fga_resilience.ONE_ATTEMPT)
    except ServiceUnavailableError, TimeoutError:
        log.warning("me_estate_standing_unavailable", extra={"relation": relation})
        return None


async def _project_ids(client: OpenFgaClient, sub: str, relation: str, *, deadline: float) -> list[str] | None:
    """The project ids the caller holds ``relation`` on, via ``fga_reads.list_objects`` (#51) — sorted; ``None`` when
    OpenFGA cannot say.

    Answered PER RELATION, never 5xxing the endpoint: a missing member list still leaves the admin list serving, and vice
    versa.
    """
    try:
        async with asyncio.timeout_at(deadline):
            objects = (await fga_reads.list_objects(client, user=sub, relation=relation, object_type="project", retry=fga_resilience.ONE_ATTEMPT)).objects
    except ServiceUnavailableError, TimeoutError:
        log.warning("me_projects_unavailable", extra={"relation": relation})
        return None
    return sorted(o.removeprefix("project:") for o in objects)


async def _record_sighting(database: Database, token: Caller) -> None:
    """Write the caller's profile from its own verified token (`principal_profiles.record_sighting`), at most once a
    sighting interval. Never raises: a profile not written leaves the directory as it was, which the next sign-in after
    the outage writes, and the caller's self-describe answers all the same."""
    try:
        # Bounded: an offboarding of the caller holds the profile's lock until it commits.
        async with database.writing() as session, row_locks.waiting_at_most(session, what="the caller's profile"):
            await principal_profiles.record_sighting(session, principal_profiles.seen_in(token))
    except (LanceNamespaceError, SQLAlchemyError, OSError) as exc:
        # The class alone: the failure's text may carry the statement's bound parameters, the caller's name and email.
        log.warning("principal_profile_not_written", extra={"error_type": type(exc).__name__})


@management_router.get("")
async def get_me(context: AuthzContextDep, database: DatabaseDep) -> MeResponse:
    """Describe the signed-in caller: verified claims, estate standing, and tenant memberships.

    Any verified token → 200; anonymous → 401. FGA off → ``estate_admin=true``, ``can_create_project=true`` + ``projects=[]`` (dev
    parity). With FGA on, the lookups are display-only and DEGRADE per relation on an OpenFGA
    outage/brownout — this endpoint never 5xxes over authz-lookup health, and names each lookup that did not answer in
    ``unanswered``.

    It is the one door that writes the caller's profile, from its own verified token, which a granter finds it by
    (`POST /management/v1/principals/search`); a profile not written never fails the self-describe."""
    # Authn floor: with FGA on the router-wide authorize already 401'd an anonymous call; with FGA off it
    # is a no-op, so the contract's 401 is enforced here — there is no self to describe without a token.
    if context.token is None:
        raise UnauthenticatedError("authentication required")
    await _record_sighting(database, context.token)
    name, email = _claim(context.token, "name"), _claim(context.token, "email")
    if (client := decisions.wired(context.settings, context.client)) is None:
        # Dev parity (FGA off): every require_* gate is a no-op, so the caller effectively holds full
        # standing — say so honestly rather than painting a locked-down shell over an open catalog.
        return MeResponse(sub=context.token.subject, name=name, email=email, estate_admin=True, can_create_project=True, projects=[])
    # One shared deadline across the four sequential lookups — admin BEFORE member, so the stronger
    # role wins the dedupe below and a budget expiry costs the weaker list first.
    deadline = asyncio.get_running_loop().time() + _LOOKUP_BUDGET_SECONDS
    estate_admin = await _estate_standing(client, context.settings, context.token.subject, relation="can_administer_estate", deadline=deadline)
    can_create_project = await _estate_standing(client, context.settings, context.token.subject, relation="can_create_project", deadline=deadline)
    admin_ids = await _project_ids(client, context.token.subject, "can_administer", deadline=deadline)
    member_ids = await _project_ids(client, context.token.subject, "member", deadline=deadline)
    looked_up: dict[MeLookup, object] = {
        "estate_admin": estate_admin,
        "can_create_project": can_create_project,
        "admin_projects": admin_ids,
        "member_projects": member_ids,
    }
    # The model folds admins into members (`member: ... or admin`), so every admin project also shows up
    # in the member list — keep the admin row, drop the duplicate.
    projects = [MeProject(project=p, role="admin") for p in admin_ids or []]
    admin_set = set(admin_ids or [])
    projects += [MeProject(project=p, role="member") for p in member_ids or [] if p not in admin_set]
    return MeResponse(
        sub=context.token.subject,
        name=name,
        email=email,
        estate_admin=bool(estate_admin),
        can_create_project=bool(can_create_project),
        projects=projects,
        unanswered=[lookup for lookup, answer in looked_up.items() if answer is None],
    )
