"""A spec listing's page size, read off its query, the keyset pagination of a table's versions, and the opaque token a
registry's listing resumes from.

The page size is a door's concern (FastAPI's `Query` and `Depends`), so it stays with the doors. The name keyset every
listing pages by, the doors' and the services' alike, is `catalog.core.pagination`.
"""

import base64
import binascii
from typing import Annotated, Final

from fastapi import Depends, Query
from lance_namespace import InvalidInputError
from pydantic import ValidationError

from catalog.services.registries import ListingKey


#: The most rows one page of a spec listing answers, and the page a listing answers a caller who names no `limit`. The
#: spec's `PageLimit` names no maximum and a server that cannot return every item in one response hands back a
#: `page_token` (`lance_docs/ns_catalog/spec.yaml` PageToken), so a larger or absent `limit` is answered this many rows
#: and a token: the cap costs a caller a second call, never a refusal, and no listing grows with the estate.
MAX_LIST_LIMIT: Final = 1000


def page_limit(limit: int | None) -> int:
    """A spec listing's page size: ``limit`` clamped to `MAX_LIST_LIMIT`, or `MAX_LIST_LIMIT` when it names none.

    `PageLimit` is "an inclusive upper bound of the number of results", so zero asks for an empty page, and the keyset
    cursor names the last row a page served: a page serving none has no token to continue from but the caller's own, and
    on a first request an absent token reads as the end of the listing. So zero and below are refused 400 (code 13). A
    door whose `limit` rides in its spec body (`ListTableIndicesRequest`) reads it through this, as `ListLimit` reads the
    query's.
    """
    if limit is None:
        return MAX_LIST_LIMIT
    if limit < 1:
        raise InvalidInputError(f"limit must be at least 1, got {limit}")
    return min(limit, MAX_LIST_LIMIT)


async def list_limit(
    limit: Annotated[
        int | None,
        Query(
            ge=1,
            description=(
                f"An inclusive upper bound of the number of results. An absent limit, or one above {MAX_LIST_LIMIT}, is "
                f"answered at most {MAX_LIST_LIMIT} results and a page_token that continues the listing. Zero and below "
                "are refused 400."
            ),
        ),
    ] = None,
) -> int:
    """A spec listing's query `limit`, read through `page_limit`."""
    return page_limit(limit)


#: A spec listing's page size from its query `limit` (`list_limit`): always a bound, so no page answers the whole listing.
ListLimit = Annotated[int, Depends(list_limit)]


def paginate_versions(versions: list[int], page_token: str | None, limit: int | None, *, descending: bool) -> tuple[list[int], str | None]:
    """Keyset pagination over a table's version numbers, in the order they are SERVED.

    Its sibling, `catalog.core.pagination.paginate`, keys on a name; a version list keys on an integer and its order is the caller's
    (`descending` is a spec query parameter on `ListTableVersions`). Sharing one function would have to
    choose a comparison for both, so this is a sibling rather than a generalisation — and the cursor
    still means the same thing: the last row served, resumed strictly after.

    THE COMPARISON FOLLOWS THE ORDER, which is the half a name cursor never has to think about. Serving
    newest-first and then filtering ``version > cursor`` would hand back the rows already served, so the
    predicate flips with ``descending``.

    ``page_token`` is a string on the wire (the spec's field) and a version number in meaning; a token
    that is not one is the caller's error and is refused by the door rather than silently ignored, which
    is the failure this pagination exists to end.
    """
    ordered = sorted(versions, reverse=descending)
    if page_token:
        cursor = int(page_token)
        ordered = [version for version in ordered if (version < cursor if descending else version > cursor)]
    if limit is None or limit >= len(ordered):
        return ordered, None
    page = ordered[:limit]
    return page, (str(page[-1]) if page else None)


def listing_token(key: ListingKey | None) -> str | None:
    """The opaque page token a registry's listing resumes after ``key`` from, ``None`` once the listing is done.

    A client hands the token back as it was given and never reads it (`lance_docs/ns_catalog/spec.yaml` PageToken), so the
    key it carries may change without a client changing.
    """
    return None if key is None else base64.urlsafe_b64encode(key.model_dump_json().encode()).decode()


def read_listing_token(token: str | None) -> ListingKey | None:
    """The key the page token ``token`` resumes after, ``None`` for the first page.

    Raises:
        InvalidInputError: ``token`` is no token a registry's listing gave.
    """
    if not token:
        return None
    try:
        return ListingKey.model_validate_json(base64.urlsafe_b64decode(token.encode()))
    except (binascii.Error, ValueError, ValidationError) as exc:
        raise InvalidInputError(f"page_token {token!r} is no token this listing gave") from exc
