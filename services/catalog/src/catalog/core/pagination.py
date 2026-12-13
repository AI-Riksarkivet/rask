"""Keyset pagination over the catalog's own name listings.

It is a CATALOG module rather than a library one: the cursor is "the last name of the previous
page", which is only stateless and stable because these listings are `sorted(set(...))` name lists.
That is a property of this service's listings, not of pagination in general: an offset strategy has no such
precondition.
"""

__all__ = ["paginate", "refuse_nul"]


def paginate(names: list[str], page_token: str | None, limit: int | None) -> tuple[list[str], str | None]:
    """Keyset pagination over an already-sorted, deduped name list.

    The cursor is the last name of the previous page — stateless, and stable across calls because
    the merged listing is ``sorted(set(...))``. A ``None`` next-token means the listing is complete;
    the native call is always made unpaginated, so no upstream cursor can ride through by accident.
    """
    if page_token:
        names = [name for name in names if name > page_token]
    if limit is None or limit >= len(names):
        return names, None
    page = names[:limit]
    return page, (page[-1] if page else None)


def refuse_nul(value: str) -> str:
    """``value``, a listing key's text, refused when it holds a NUL: no name holds one and Postgres text cannot carry one,
    so a page token carrying one was not given by a listing.

    Raises:
        ValueError: ``value`` holds a NUL.
    """
    if "\x00" in value:
        raise ValueError("a listing key holds no NUL")
    return value
