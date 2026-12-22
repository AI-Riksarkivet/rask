"""The endpoint that counts the tables and namespaces of a warehouse.

A count is not judged object by object, so it includes what the caller may not see. A namespace is named only to a caller
that may describe it.
"""

from collections import Counter
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool
from lance_namespace import InvalidInputError, NamespaceNotFoundError, PermissionDeniedError
from pydantic import BaseModel

from catalog.api.authz import decisions, door_gates, visible_pages
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep
from catalog.core.config import shared_lance_session
from catalog.core.not_found import WarehouseNotFoundError
from catalog.services import table_search
from lakehouse.governed import fga_ids
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.problems.outage import store_refusal
from lakehouse.records import namespace_index, warehouse_records
from lakehouse.records.namespace_index import RecordedNamespaces


management_router = APIRouter(prefix="/management/v1/warehouses", tags=["warehouse-statistics"])


class NamespaceCount(BaseModel):
    """A namespace directly in the place counted, and the tables and namespaces beneath it at any depth."""

    namespace: str
    tables: int
    namespaces: int


class WarehouseStatistics(BaseModel):
    """What lies beneath a warehouse or one of its namespaces, at any depth.

    Each count includes the tables and namespaces the caller may not see. `children` names only those the caller may
    describe, so their counts need not add up to the total.
    """

    warehouse: str
    namespace: str | None = None
    tables: int
    namespaces: int
    children: list[NamespaceCount]


@management_router.get("/{warehouse_id}/statistics", response_model_exclude_none=True)
async def get_warehouse_statistics(
    *,
    warehouse_id: str,
    context: AuthzContextDep,
    database: DatabaseDep,
    namespace: Annotated[
        str | None,
        Query(min_length=1, description="Count beneath this namespace of the warehouse, named in full (`acme$sales`). Omit to count the whole warehouse."),
    ] = None,
) -> WarehouseStatistics:
    """Count the tables and namespaces beneath a warehouse, or beneath one namespace in it.

    Requires `can_get_metadata` on the warehouse, and on the namespace when one is named. The counts include tables and
    namespaces the caller may not see, but not a table in the trash. The same counts are given for each namespace directly
    there that the caller may describe.

    Refused with 403 without the permission on the warehouse, whether or not it exists; 404 when the namespace does not exist
    or the caller may not describe it; 400 when the namespace is not in the warehouse; and 503 when the counts cannot be
    read.
    """
    await door_gates.require_relation(context, relation=visible_pages.LISTING_RELATION, obj=fga_ids.warehouse_object(warehouse_id))
    settings = context.settings
    if warehouse_id == settings.estate_warehouse:
        root = settings.root
    else:
        async with database.reading() as session:
            record = await warehouse_records.get_warehouse(session, warehouse_id)
        if record is None:
            raise WarehouseNotFoundError(f"warehouse not found: {warehouse_id}")
        root = record.root_uri
    place = namespace or warehouse_id
    if place != warehouse_id and not place.startswith(f"{warehouse_id}{CATALOG_DELIMITER}"):
        raise InvalidInputError(f"namespace {place!r} does not lie in warehouse {warehouse_id!r}")
    try:
        recorded = await run_in_threadpool(partial(namespace_index.recorded_namespaces, [root], settings.storage_options(), session=shared_lance_session()))
    except (OSError, ValueError, RuntimeError) as exc:
        raise store_refusal(exc, reading=f"the namespaces of warehouse {warehouse_id}", so="nothing is counted") from exc
    named = _names(recorded)
    authz = decisions.authorization(context)
    if place != warehouse_id and not await _describes(authz, place, named):
        raise NamespaceNotFoundError(f"namespace not found: {place}")
    async with database.reading() as session:
        tables = await table_search.count_beneath(session, place)
    beneath = [name.removeprefix(f"{place}{CATALOG_DELIMITER}") for name in named if name.startswith(f"{place}{CATALOG_DELIMITER}")]
    under = Counter(name.partition(CATALOG_DELIMITER)[0] for name in beneath if CATALOG_DELIMITER in name)
    children = {f"{place}{CATALOG_DELIMITER}{name}": name for name in sorted(beneath) if CATALOG_DELIMITER not in name}
    shown = await _describable(authz, {child: named[child] for child in children})
    return WarehouseStatistics(
        warehouse=warehouse_id,
        namespace=namespace,
        tables=tables.total,
        namespaces=len(beneath),
        children=[
            NamespaceCount(namespace=child, tables=tables.by_child.get(name, 0), namespaces=under[name]) for child, name in children.items() if child in shown
        ],
    )


def _names(recorded: RecordedNamespaces) -> dict[str, str | None]:
    """The uuid of each recorded namespace, by name, `None` for one that carries none."""
    identified = [(name, uuid) for uuid, name in recorded.by_uuid.items()]
    return dict([*((name, None) for name in recorded.unidentified), *identified])


async def _describes(authz: decisions.Authorization | None, place: str, named: dict[str, str | None]) -> bool:
    """Whether the namespace exists and the caller may describe it; the decision is audited."""
    if place not in named:
        return False
    if authz is None:
        return True
    if (uuid := named[place]) is None:
        return False
    try:
        await authz.require(visible_pages.LISTING_RELATION, fga_ids.namespace_object(uuid), label=place)
    except PermissionDeniedError:
        return False
    return True


async def _describable(authz: decisions.Authorization | None, namespaces: dict[str, str | None]) -> set[str]:
    """The namespaces the caller may describe. One without a uuid can hold no grant, so nobody may."""
    if authz is None:
        return set(namespaces)
    objects = {name: fga_ids.namespace_object(uuid) for name, uuid in namespaces.items() if uuid is not None}
    allowed = await authz.batch_check(visible_pages.LISTING_RELATION, sorted(set(objects.values()))) if objects else {}
    return {name for name, obj in objects.items() if allowed.get(obj, False)}
