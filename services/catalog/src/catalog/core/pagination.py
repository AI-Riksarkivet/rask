"""Paging over the catalog's sorted name listings, where the page token is the last name of the previous page."""

__all__ = ["paginate", "refuse_nul"]


def paginate(names: list[str], page_token: str | None, limit: int | None) -> tuple[list[str], str | None]:
    """One page of `names`, which must be sorted and hold no duplicates, and the next page's token.

    The token is `None` when the listing is complete.
    """
    if page_token:
        names = [name for name in names if name > page_token]
    if limit is None or limit >= len(names):
        return names, None
    page = names[:limit]
    return page, (page[-1] if page else None)


def refuse_nul(value: str) -> str:
    """`value`, unless it holds a NUL, which no listing key does and Postgres text cannot carry.

    Raises:
        ValueError: `value` holds a NUL.
    """
    if "\x00" in value:
        raise ValueError("a listing key holds no NUL")
    return value
