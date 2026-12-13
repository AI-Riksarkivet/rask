"""``POST /management/v1/principals/search``: the principals a granter may name, found by the name, email or key their own token
gave their profile (`catalog.services.principal_profiles`).

A grant names a principal by its key (``dex~<upstream id>``), which a granter cannot guess, so the grant doors are
usable only with a directory. The directory is answered to whoever may grant somewhere
(`door_gates.require_may_grant_somewhere`) and to nobody else, and each answer is audited as a read of identities
(``principal_search``), naming how long the text searched was and how many principals were served, never the text,
which may be a name or an email that outlives the offboarding that erased it.

A profile holds only what each principal's own verified token said at ``/management/v1/me``; nothing a caller sends
writes one, so this door reads and writes nothing it was told.
"""

from typing import Literal

from fastapi import APIRouter
from lance_namespace import InvalidInputError
from pydantic import BaseModel, ConfigDict, Field

from catalog.api.authz import door_gates
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep
from catalog.api.pagination import MAX_LIST_LIMIT, listing_token, page_limit, read_listing_token
from catalog.services import principal_profiles
from catalog.services.principal_profiles import ProfileKey
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject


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
