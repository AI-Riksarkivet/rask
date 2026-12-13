"""``POST /management/v1/principals/search``: the principals a granter may name, found by the name, email or key their own token
gave their profile (`catalog.services.principal_profiles`).

A grant names a principal by its key (``dex~<upstream id>``), which a granter cannot guess, so the grant doors are
usable only with a directory. The directory is answered to whoever may grant somewhere
(`door_gates.require_may_grant_somewhere`) and to nobody else, and each answer is audited as a read of identities
(``principal_search``), naming how long the text searched was and how many principals were served, never the text,
which may be a name or an email that outlives the offboarding that erased it.

A profile holds only what each principal's own verified token said at ``/management/v1/me``; nothing a caller sends
writes one, so this door reads and writes nothing it was told.

``POST /management/v1/principals/names`` serves the names behind keys the caller already holds (a grant's holder, a
commit's author, an event's actor), each only where the caller can already see that key: the person themself, the
estate admin, a role's assignee to a caller who lists the project's roles, and a member to a caller who lists its
members. Every key asked is answered, hidden or unknown alike with no name, so the
answer never tells a hidden principal from one with no profile.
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


management_router = APIRouter(prefix="/management/v1/principals", tags=["principals"])


class PrincipalProfile(BaseModel):
    """A principal a search found: its key, which a grant names, and what its own token last said of it."""

    principal: str
    #: The name its token gave, ``None`` for a machine, a token that gave none, or a principal offboarded since.
    display_name: str | None = None
    email: str | None = None
    #: Derived from the principal's identity provider, never from a claim.
    kind: Literal["person", "machine"]


class PrincipalSearchPage(BaseModel):
    """A page of the principals found, the one whose key the search spelled exactly first, and the token that resumes
    after it (absent at the end)."""

    principals: list[PrincipalProfile]
    page_token: str | None = None


class PrincipalSearch(BaseModel):
    """A search of the principals: the text a key, a name or an email holds, and the page asked for."""

    model_config = ConfigDict(extra="forbid")

    search: str = Field(
        min_length=1,
        max_length=principal_profiles.MAX_SEARCH_LENGTH,
        description=(
            "Text a principal's key, display name or email holds, whatever its case; a principal whose key it spells "
            f"exactly is answered first. At most {principal_profiles.MAX_SEARCH_LENGTH} characters."
        ),
    )
    limit: int | None = Field(default=None, ge=1, description=f"At most this many principals; absent or above {MAX_LIST_LIMIT}, {MAX_LIST_LIMIT}.")
    page_token: str | None = Field(default=None, description="Continue after the last principal of the page that answered it.")


# A POST with the text in its body, not a GET with it in the query: the text is a name or an email, and a query string is
# written to the server's access log and onto the request's trace span (`url.query`), where it outlives the offboarding
# that erases the profile it named. A body reaches neither.
@management_router.post("/search", response_model_exclude_none=True)
async def search_principals(*, context: AuthzContextDep, database: DatabaseDep, body: PrincipalSearch) -> PrincipalSearchPage:
    """The principals whose key, name or email holds the text searched, a page at a time, to a caller who may grant somewhere.

    Each name and email is what that principal's own verified token said when it last opened the console; a principal
    that never did is found by nothing here. The page token is opaque; one this door did not give is refused 400.

    Raises:
        InvalidInputError: The text searched holds a NUL, which no profile holds, or ``page_token`` is no token this door gave.
        PermissionDeniedError: The caller may grant nowhere.
    """
    await door_gates.require_may_grant_somewhere(context)
    search, limit = body.search, page_limit(body.limit)
    if "\x00" in search:
        raise InvalidInputError("search holds a NUL, which no principal's key, name or email holds")
    after = read_listing_token(body.page_token, ProfileKey)
    async with database.reading() as session:
        # One past the page, so its last row says whether another page follows.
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


#: The most keys one names request asks about: a page of grants, commits or events, as a batch names at most 100 tables
#: (`rungs.MOST_TABLES_IN_A_BATCH`).
MOST_NAMES_ASKED: Final = 100
#: The most membership checks one names request makes, the asked keys times the caller's projects: what one BatchCheck
#: wave of OpenFGA answers, as a batch self-view asks at most (`schemas.MOST_SELF_VIEW_QUESTIONS`).
MOST_MEMBERSHIP_CHECKS: Final = MOST_SELF_VIEW_QUESTIONS


class PrincipalNamesRequest(BaseModel):
    """The principal keys whose names are asked, as a grant, a commit or an event names them."""

    model_config = ConfigDict(extra="forbid")

    keys: list[str] = Field(
        max_length=MOST_NAMES_ASKED,
        description=f"Principal keys (`<idp-id>~<subject>`), at most {MOST_NAMES_ASKED}; each is answered, in the order asked.",
    )


class PrincipalName(BaseModel):
    """One key's answer: the name and email its own token gave, or none, for a principal the caller may not see as for one
    with no profile."""

    key: str
    display_name: str | None
    email: str | None


class PrincipalNames(BaseModel):
    """The answer to each key asked, in the order asked, and whether every project the caller shares with a principal was
    asked about (false when the caller's projects were cut to the bound, so a member may be answered with no name)."""

    names: list[PrincipalName]
    complete: bool


class _Visible(BaseModel):
    """The principals a caller may see among those asked, and whether every project that could show one was asked."""

    model_config = ConfigDict(frozen=True)

    principals: frozenset[str]
    complete: bool


#: How many principals' role assignments are read from OpenFGA at once: a page's 100 keys in five waves.
_READS_AT_ONCE: Final = 20


async def _roles_held(authz: Authorization, principals: Sequence[str]) -> dict[str, set[uuid.UUID]]:
    """The roles each of ``principals`` is directly an assignee of, as a role's assignees door lists it: one Read of the
    principal's direct tuples on roles, :data:`_READS_AT_ONCE` principals at a time."""
    held: dict[str, set[uuid.UUID]] = {}
    for start in range(0, len(principals), _READS_AT_ONCE):
        wave = principals[start : start + _READS_AT_ONCE]
        read = await asyncio.gather(*(fga_reads.read_subject_tuples(authz.client, fga_ids.user_object(principal), "role") for principal in wave))
        for principal, tuples in zip(wave, read, strict=True):
            held[principal] = {role for t in tuples if t.relation == roles.ASSIGNEE and (role := _role_id(t.object)) is not None}
    return held


def _role_id(obj: str) -> uuid.UUID | None:
    """The uuid ``role:<uuid>`` names, ``None`` for any other object."""
    try:
        return uuid.UUID(obj.removeprefix("role:")) if obj.startswith("role:") else None
    except ValueError:
        return None


async def _key_visible_in_projects(authz: Authorization, database: Database, *, others: Sequence[str], judged: Sequence[str]) -> _Visible:
    """The principals of ``judged`` whose key the caller can already read in a project: an assignee of a role of a project
    where the caller holds ``can_list_roles`` (a member or a security admin, who lists the roles and their assignees),
    or a member, directly or through a role, of a project where it holds ``can_read_assignments`` (a security admin, who
    lists the project's members and grants).

    ``others`` is every distinct key asked but the caller's own, and ``judged`` those of them holding something to show.
    Two ListObjects of the caller's projects and one Read of each of ``others``' role assignments run whatever ``judged``
    holds, and the cut is drawn from ``others``, so neither the status nor ``complete`` tells a key with a profile from
    one without; only the BatchCheck of ``member`` is limited to ``judged``. Its checks are bounded at
    :data:`MOST_MEMBERSHIP_CHECKS`: past it only the caller's first such projects, in id order, are asked, and the answer
    says it is not complete. A cut answers a member with no name, the side that discloses nothing, where a refusal would
    leave a security admin of many projects with no names at all; the console asks again with fewer keys. A ListObjects
    the server cut short is read the same way.

    Raises:
        ServiceUnavailableError: OpenFGA or the catalog's database did not answer, OpenFGA's recorded on the trail first.
    """
    try:
        listing = await fga_reads.list_objects(authz.client, user=authz.subject, relation="can_list_roles", object_type="project")
        reading = await fga_reads.list_objects(authz.client, user=authz.subject, relation="can_read_assignments", object_type="project")
        if not (listing.objects or reading.objects):
            # A caller listing no project's roles or members can see no key here, whoever is asked. Whether to stop is
            # read off the caller alone, never off a key asked, so stopping tells nothing about any principal, and it
            # spares a signed-in outsider's request up to 100 Reads.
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


async def _visible(authz: Authorization | None, database: Database, keys: Sequence[str], *, with_profile: Collection[str], root: str) -> _Visible:
    """The principals of ``keys`` whose name the caller may be shown: those whose key it can already see (owner,
    2026-12-13: "Name where key is visible"). Every one with authorization off, as every gate allows there; else the
    caller itself, every one for the estate admin (``can_administer_authz`` on the root, the verb the search gate reads),
    and otherwise those :func:`_key_visible_in_projects` finds.

    The same questions are asked of OpenFGA for any key but the caller's own, whether or not it has a profile, so an
    outage answers a hidden key and an unknown one alike; only the membership checks of a key with nothing to show
    (``with_profile`` names those with something) are left out."""
    if authz is None:
        return _Visible(principals=frozenset(keys), complete=True)
    others = sorted({key for key in keys if key != authz.subject})
    if not others:
        return _Visible(principals=frozenset(keys), complete=True)
    if await check_recording_outage(authz.client, user=authz.subject, relation="can_administer_authz", obj=root):
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation="can_administer_authz", subject=authz.subject, resource=root)
        return _Visible(principals=frozenset(keys), complete=True)
    seen = await _key_visible_in_projects(authz, database, others=others, judged=[key for key in others if key in with_profile])
    return _Visible(principals=seen.principals | ({authz.subject} & set(keys)), complete=seen.complete)


# A POST with the keys in its body, as the search: a key names a person, and a query string is written to the server's
# access log and onto the request's trace span (`url.query`).
@management_router.post("/names")
async def name_principals(*, context: AuthzContextDep, database: DatabaseDep, body: PrincipalNamesRequest) -> PrincipalNames:
    """The name and email behind each key asked, to a caller who can already see that key, and none to anyone else.

    The rule is the owner's (2026-12-13, "Name where key is visible"): a name is shown only where its key already is. A
    caller sees the name of: itself; anyone, when it is the estate admin (``can_administer_authz`` on the root); an
    assignee of a role of a project where it holds ``can_list_roles``, since a member lists the project's roles and
    their assignees; and a member, directly or through a role, of a project where it holds ``can_read_assignments``,
    since a security admin lists the project's members. A plain member is not shown a direct co-member's name: the
    members listing is a security admin's, so the member never sees that key.

    A key the caller may not see, a key with no profile, a machine's key (a machine's token gives no name; the console
    names a service account from its key) and a departed principal's key are each answered with no name and no email,
    so nothing here tells a hidden principal from an unknown one, and no key is refused for being either.

    The names are only those each principal's own verified token gave at ``/management/v1/me``. A principal granted
    access and never signed in has none: a grant carries no claim any token verified, so the door that grants writes no
    profile, and a name a granter typed would be one nobody vouched for.

    Each answer is audited as a read of identities (``principal_names``) with how many keys were asked and how many were
    answered with a name or an email, never a name or an email.

    Raises:
        InvalidInputError: A key is not a principal key (`<idp-id>~<subject>`), as a grant door refuses it.
        ServiceUnavailableError: OpenFGA did not answer, or authorization is on and not wired.
        UnauthenticatedError: Authorization is on and nobody is signed in.
    """
    authz = authorization(context)
    for key in body.keys:
        fga_ids.user_object(key)
    async with database.reading() as session:
        profiles = await principal_profiles.shown_profiles(session, body.keys)
    visible = await _visible(authz, database, body.keys, with_profile=profiles.keys(), root=context.settings.fga_root_object)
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
