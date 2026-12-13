"""The tables a caller may see, found by name, uuid, place and label across every warehouse.

The catalog's own table rows are the candidates (`catalog.services.table_search`), read a page's worth at a time in the
order of their names, and each is judged on the uuid its grants are held by, as the table listing judges its names
(`visible_pages.judged_rows`, ``can_get_metadata``): a page fills from the matches the caller may see, and a match it may
not see is neither answered nor counted in the answer.
"""

from collections.abc import Sequence
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel

from catalog.api.authz import decisions, visible_pages
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep
from catalog.api.pagination import ListLimit, listing_token, read_listing_token
from catalog.services import table_search
from catalog.services.table_search import FoundTable, SearchKey, TableSearch
from lakehouse.governed import fga_ids


management_router = APIRouter(prefix="/management/v1/tables", tags=["table-search"])


class FoundTableAnswer(BaseModel):
    """A table the search found: its name (``<warehouse>$<namespace>$<table>``) and the uuid its grants are held by."""

    name: str
    uuid: UUID


class TableSearchListing(BaseModel):
    """A page of the tables found, in the order of their names, and the token that resumes after it (absent at the end)."""

    tables: list[FoundTableAnswer]
    page_token: str | None = None


@management_router.get("", response_model_exclude_none=True)
async def search_tables(  # noqa: PLR0913 — the four filters a search takes beside its page
    *,
    context: AuthzContextDep,
    database: DatabaseDep,
    limit: ListLimit,
    q: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=table_search.MAX_QUERY_LENGTH,
            description=(
                "Text a table's name holds, whatever its case (`orders` finds `acme$sales$Orders`), or a table's uuid, "
                f"which finds that table. At most {table_search.MAX_QUERY_LENGTH} characters."
            ),
        ),
    ] = None,
    warehouse: Annotated[str | None, Query(min_length=1, description="Only tables in this warehouse.")] = None,
    namespace: Annotated[str | None, Query(min_length=1, description="Only tables beneath this namespace, named in full (`acme$sales`).")] = None,
    label: Annotated[str | None, Query(min_length=1, description="Only tables carrying a label of this name.")] = None,
    page_token: str | None = None,
) -> TableSearchListing:
    """The tables the caller may see that every filter given matches, a page at a time; none given lists every one.

    Each table is judged on ``can_get_metadata`` on its own uuid, the rung the table listing (`GET /v1/table`) asks, so
    the answer names only tables the caller could describe, and a page fills from those. The page token is opaque and
    resumes after the last table served; one this door did not give is refused 400.
    """
    after = read_listing_token(page_token, SearchKey)
    wanted = TableSearch(text=q, warehouse=warehouse, namespace=namespace, label=label)
    # No name holds a NUL, and Postgres text cannot carry one.
    if any("\x00" in given for given in (q, warehouse, namespace, label) if given is not None):
        return TableSearchListing(tables=[])

    async def fetch(cursor: SearchKey | None, size: int) -> list[tuple[SearchKey, FoundTable]]:
        async with database.reading() as session:
            return [(found.key, found) for found in await table_search.search_page(session, wanted, after=cursor, limit=size)]

    async def judged_on(found: Sequence[FoundTable]) -> list[str | None]:
        return [fga_ids.table_object(str(table.uuid)) for table in found]

    page, last = await visible_pages.judged_rows(
        decisions.authorization(context),
        relation=visible_pages.LISTING_RELATION,
        fetch=fetch,
        objects_of=judged_on,
        after=after,
        limit=limit,
    )
    return TableSearchListing(tables=[FoundTableAnswer(name=table.name, uuid=table.uuid) for table in page], page_token=listing_token(last))
