"""The search over every warehouse's tables, answering only those the caller may see."""

from typing import Annotated, Final
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel

from catalog.api import table_pages
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep, ResolverDep
from catalog.api.pagination import ListingTokensDep, ListLimit
from catalog.services import table_search
from catalog.services.table_search import SearchKey, TableSearch


management_router = APIRouter(prefix="/management/v1/tables", tags=["table-search"])

#: What this listing's page tokens are sealed for.
_LISTING: Final = "tables-found"


class FoundTableAnswer(BaseModel):
    """A table the search found: its full name (`<warehouse>$<namespace>$<table>`), its uuid, and whether it is protected."""

    name: str
    uuid: UUID
    #: Whether deletion protection is set on the table itself. One on its namespace or warehouse is not counted.
    protected: bool


class TableSearchListing(BaseModel):
    """A page of the tables found, in the order of their names; `page_token` is absent on the last page."""

    tables: list[FoundTableAnswer]
    page_token: str | None = None


@management_router.get("", response_model_exclude_none=True)
async def search_tables(
    *,
    context: AuthzContextDep,
    database: DatabaseDep,
    resolver: ResolverDep,
    tokens: ListingTokensDep,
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
    """Search the tables of every warehouse, a page at a time.

    A table is answered when it matches every filter given and the caller holds `can_get_metadata` on it. With no
    filter, every such table is listed. A page may be short, or empty, while more tables follow: read on while the answer
    has a `page_token`. A page token this search did not give is refused with 400.
    """
    after = tokens.read(_LISTING, page_token, SearchKey)
    # No name holds a NUL, and Postgres refuses text that does.
    if any("\x00" in given for given in (q, warehouse, namespace, label) if given is not None):
        return TableSearchListing(tables=[])
    wanted = TableSearch(text=q, warehouse=warehouse, namespace=namespace, label=label)
    page, last = await table_pages.visible_tables(context, database, resolver, wanted=wanted, after=after, limit=limit)
    tables = [FoundTableAnswer(name=table.name, uuid=table.uuid, protected=table.protected) for table in page]
    return TableSearchListing(tables=tables, page_token=tokens.seal(_LISTING, last))
