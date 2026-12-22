"""The endpoints that find a principal by name, and give the names behind principal keys.

A search text, a key and a name are personal data that offboarding erases, so none of them may reach a log, a trace or
the audit trail. That is why both endpoints are a POST with a body: a query string is logged and traced.
"""

import asyncio
import uuid
from collections.abc import Collection, Sequence
from typing import Final, Literal

from fastapi import APIRouter
from lance_namespace import InvalidInputError, ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, Field

from catalog.api.authz import door_gates
from catalog.api.authz.context import AuthzContextDep
from catalog.api.authz.decisions import Authorization, authorization, check_recording_outage
from catalog.api.dependencies import DatabaseDep
from catalog.api.pagination import MAX_LIST_LIMIT, listing_token, page_limit, read_listing_token
from catalog.schemas import MOST_SELF_VIEW_QUESTIONS
from catalog.services import principal_profiles, roles
from catalog.services.principal_profiles import ProfileKey, ShownProfile
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_reads
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.governed.fga_reads import CheckQuestion
from lakehouse.governed.settings import FgaSettings


management_router = APIRouter(prefix="/management/v1/principals", tags=["principals"])


class PrincipalProfile(BaseModel):
    """A principal a search found: the key a grant names it by, and the name and email its own token last gave.

    A machine has no name, and neither has a person whose token gave none or who has been offboarded.
    """

    principal: str
    display_name: str | None = None
    email: str | None = None
    #: Taken from the principal's identity provider, never from a claim.
    kind: Literal["person", "machine"]


class PrincipalSearchPage(BaseModel):
    """A page of the principals found, an exact match of the key first, and the token for the next page if there is one."""

    principals: list[PrincipalProfile]
    page_token: str | None = None


class PrincipalSearch(BaseModel):
    """A search of the principals by part of a key, a name or an email."""

    model_config = ConfigDict(extra="forbid")

    search: str = Field(
        min_length=1,
        max_length=principal_profiles.MAX_SEARCH_LENGTH,
        description=(
            "Part of a principal's key, display name or email, in any case. A principal whose key it matches exactly "
            f"comes first. At most {principal_profiles.MAX_SEARCH_LENGTH} characters."
        ),
    )
    limit: int | None = Field(default=None, ge=1, description=f"The most principals to answer, {MAX_LIST_LIMIT} at most and by default.")
    page_token: str | None = Field(default=None, description="The previous page's `page_token`, to continue after it.")


@management_router.post("/search", response_model_exclude_none=True)
async def search_principals(*, context: AuthzContextDep, database: DatabaseDep, body: PrincipalSearch) -> PrincipalSearchPage:
    """Find principals to grant to, by part of their key, name or email, a page at a time.

    Open to a caller who may grant on at least one object. A principal is found only once it has called
    `GET /management/v1/me`, which records the name and email in its own token. A text with a NUL character and a
    `page_token` this endpoint did not give are refused with 400.
    """
    await door_gates.require_may_grant_somewhere(context)
    search, limit = body.search, page_limit(body.limit)
    if "\x00" in search:
        raise InvalidInputError("search holds a NUL, which no principal's key, name or email holds")
    after = read_listing_token(body.page_token, ProfileKey)
    async with database.reading() as session:
        # One more than the page, to tell whether another page follows.
        found = await principal_profiles.search_page(session, search, after=after, limit=limit + 1)
    page, more = found[:limit], len(found) > limit
    audit(
        AuditAction.PRINCIPAL_SEARCH,
        AuditOutcome.SUCCESS,
        subject=caller_subject(context.token),
        resource="principal_profiles",
        search_length=len(search),
        served=len(page),
    )
    return PrincipalSearchPage(
        principals=[PrincipalProfile(principal=p.principal, display_name=p.display_name, email=p.email, kind=p.kind) for p in page],
        page_token=listing_token(page[-1].key) if more else None,
    )


#: The most keys one names request may hold.
MOST_NAMES_ASKED: Final = 100
#: The most membership checks one names request makes, the keys times the caller's projects.
MOST_MEMBERSHIP_CHECKS: Final = MOST_SELF_VIEW_QUESTIONS


class PrincipalNamesRequest(BaseModel):
    """The principal keys to name, spelled as a grant, a commit or an event spells them."""

    model_config = ConfigDict(extra="forbid")

    keys: list[str] = Field(
        max_length=MOST_NAMES_ASKED,
        description=f"Principal keys (`<idp-id>~<subject>`), at most {MOST_NAMES_ASKED}; each is answered, in the order asked.",
    )


class PrincipalName(BaseModel):
    """One key's name and email, both null when there is none or the caller may not see it."""

    key: str
    display_name: str | None
    email: str | None


class PrincipalNames(BaseModel):
    """An answer for each key, in the order asked.

    `complete` is false when the caller's projects could not all be found and checked, so a name it may see can be missing.
    With fewer keys, more projects are checked.
    """

    names: list[PrincipalName]
    complete: bool


class _Visible(BaseModel):
    """The principals a caller may see among those asked, and whether every project that could show one was checked."""

    model_config = ConfigDict(frozen=True)

    principals: frozenset[str]
    complete: bool


#: How many principals' role assignments are read from OpenFGA at once.
_READS_AT_ONCE: Final = 20


async def _roles_held(authz: Authorization, principals: Sequence[str]) -> dict[str, set[uuid.UUID]]:
    """The roles each principal is directly in or owns."""
    held: dict[str, set[uuid.UUID]] = {}
    for start in range(0, len(principals), _READS_AT_ONCE):
        wave = principals[start : start + _READS_AT_ONCE]
        read = await asyncio.gather(*(fga_reads.read_subject_tuples(authz.client, fga_ids.user_object(principal), "role") for principal in wave))
        for principal, tuples in zip(wave, read, strict=True):
            held[principal] = {role for t in tuples if t.relation in (roles.ASSIGNEE, roles.OWNER) and (role := _role_id(t.object)) is not None}
    return held


def _role_id(obj: str) -> uuid.UUID | None:
    """The uuid in `role:<uuid>`, `None` for any other object."""
    try:
        return uuid.UUID(obj.removeprefix("role:")) if obj.startswith("role:") else None
    except ValueError:
        return None


async def _key_visible_in_projects(
    authz: Authorization, database: Database, settings: FgaSettings, *, others: Sequence[str], judged: Sequence[str]
) -> _Visible:
    """The principals of `judged` whose key the caller can already read in some project.

    That is an assignee or owner of a role in a project where the caller holds `can_list_roles`, and a member of a project
    where it holds `can_read_assignments`.

    Everything but the membership checks is asked for all of `others`, and the bound on projects is computed from
    `others`, so neither the status nor `complete` tells the caller which keys have a profile.

    Args:
        authz: The caller's authorization.
        database: Holds which project each role belongs to.
        settings: Holds the deadline OpenFGA runs its listings with.
        others: Every distinct key asked except the caller's own.
        judged: Those of `others` that have a name or email to show.

    Raises:
        ServiceUnavailableError: OpenFGA or the catalog's database did not answer.
    """
    try:
        deadline = settings.fga_list_deadline_seconds
        listing = await fga_reads.list_objects(authz.client, user=authz.subject, relation="can_list_roles", object_type="project", deadline_seconds=deadline)
        reading = await fga_reads.list_objects(
            authz.client, user=authz.subject, relation="can_read_assignments", object_type="project", deadline_seconds=deadline
        )
        if not (listing.objects or reading.objects):
            # This depends on the caller alone, so stopping early tells nothing about the keys asked.
            return _Visible(principals=frozenset(), complete=not (listing.truncated or reading.truncated))
        held = await _roles_held(authz, others)
        projects = sorted(reading.objects)
        asked = projects[: max(1, MOST_MEMBERSHIP_CHECKS // len(others))]
        pairs = [(principal, project) for principal in judged for project in asked]
        questions = {
            str(i): CheckQuestion(fga_user=fga_ids.user_object(principal), relation="member", obj=project) for i, (principal, project) in enumerate(pairs)
        }
        answers = await fga_reads.check_each(authz.client, questions)
    except ServiceUnavailableError:
        audit(AuditAction.AUTHZ, AuditOutcome.FAILURE, relation="can_list_roles", subject=authz.subject, resource="project", reason="authz_unavailable")
        raise
    async with database.reading() as session:
        role_projects = await roles.projects_of(session, set().union(*held.values()))
    listed = set(listing.objects)
    assignees = {
        principal
        for principal in judged
        if any(fga_ids.project_object(project) in listed for role in held[principal] if (project := role_projects.get(role)) is not None)
    }
    members = {principal for i, (principal, _) in enumerate(pairs) if answers[str(i)]}
    return _Visible(principals=frozenset(assignees | members), complete=len(asked) == len(projects) and not (listing.truncated or reading.truncated))


async def _visible(authz: Authorization | None, database: Database, settings: FgaSettings, *, keys: Sequence[str], with_profile: Collection[str]) -> _Visible:
    """The principals among `keys` whose name the caller may be shown.

    The caller itself always, everybody for the estate admin or with authorization off, and otherwise those whose key it
    can already read in a project. A key without a profile costs the same reads, so an outage cannot tell it from a hidden
    one.
    """
    if authz is None:
        return _Visible(principals=frozenset(keys), complete=True)
    others = sorted({key for key in keys if key != authz.subject})
    if not others:
        return _Visible(principals=frozenset(keys), complete=True)
    root = settings.fga_root_object
    if await check_recording_outage(authz.client, user=authz.subject, relation="can_administer_authz", obj=root):
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation="can_administer_authz", subject=authz.subject, resource=root)
        return _Visible(principals=frozenset(keys), complete=True)
    seen = await _key_visible_in_projects(authz, database, settings, others=others, judged=[key for key in others if key in with_profile])
    return _Visible(principals=seen.principals | ({authz.subject} & set(keys)), complete=seen.complete)


@management_router.post("/names")
async def get_principal_names(*, context: AuthzContextDep, database: DatabaseDep, body: PrincipalNamesRequest) -> PrincipalNames:
    """The name and email behind each principal key, where the caller may already see that key.

    A caller may see itself, the assignees and owners of roles in a project where it holds `can_list_roles`, and the members
    of a project where it holds `can_read_assignments`. An estate admin may see everybody.

    A key the caller may not see is answered like an unknown one, with no name and no email. A machine has neither, and a
    person has them only after calling `GET /management/v1/me`. A malformed key is refused with 400.
    """
    authz = authorization(context)
    for key in body.keys:
        fga_ids.user_object(key)
    async with database.reading() as session:
        profiles = await principal_profiles.shown_profiles(session, body.keys)
    visible = await _visible(authz, database, context.settings, keys=body.keys, with_profile=profiles.keys())
    shown: dict[str, ShownProfile] = {key: profile for key, profile in profiles.items() if key in visible.principals}
    names = [
        PrincipalName(key=key, display_name=shown[key].display_name, email=shown[key].email)
        if key in shown
        else PrincipalName(key=key, display_name=None, email=None)
        for key in body.keys
    ]
    audit(
        AuditAction.PRINCIPAL_NAMES,
        AuditOutcome.SUCCESS,
        subject=caller_subject(context.token),
        resource="principal_profiles",
        asked=len(body.keys),
        named=sum(1 for key in body.keys if key in shown),
    )
    return PrincipalNames(names=names, complete=visible.complete)
