"""How many tables and namespaces a warehouse holds, in all and beneath each namespace directly in it or in a namespace.

The tables are counted from the catalog's own table rows in one statement (`catalog.services.table_search.count_beneath`),
and the namespaces from the warehouse root's index, where a namespace is a row and nothing else
(`lakehouse.records.namespace_index`): one read of it. A count is not judged object by object, so it counts what the
caller may not see; the door is gated at the warehouse's describer rung, and it names only the namespaces the caller may
describe.
"""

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
    """What stands beneath a warehouse, or beneath one of its namespaces where one is named, at any depth.

    Each count includes the tables and namespaces the caller may not see; ``children`` names only the namespaces directly
    in the place counted that the caller may describe, so their counts need not add up to the place's.
    """

    warehouse: str
    namespace: str | None = None
    tables: int
    namespaces: int
    children: list[NamespaceCount]


@management_router.get("/{warehouse_id}/statistics", response_model_exclude_none=True)
async def warehouse_statistics(
    *,
    warehouse_id: str,
    context: AuthzContextDep,
    database: DatabaseDep,
    namespace: Annotated[
        str | None,
        Query(min_length=1, description="Count beneath this namespace of the warehouse, named in full (`acme$sales`), rather than beneath the warehouse."),
    ] = None,
) -> WarehouseStatistics:
    """Every table and namespace standing beneath the warehouse, or beneath ``namespace`` in it, and the same counts for
    each namespace directly there that the caller may describe.

    **The counts include tables and namespaces the caller may not see**: they are read from the catalog's rows and the
    warehouse's index, not judged one by one. So the door asks ``can_get_metadata`` on the warehouse, and, where a
    namespace is named, on that namespace too, a namespace the caller may not describe answered as one that is not there.
    A table stands from the door that makes it until its drop; one in the trash is not counted.

    Raises:
        PermissionDeniedError: The caller may not describe the warehouse.
        NamespaceNotFoundError: No such warehouse, or no such namespace in it the caller may describe.
        InvalidInputError: ``namespace`` does not lie in the warehouse.
        ServiceUnavailableError: The catalog's database or the warehouse's store did not answer.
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
    beneath = sorted(name for name in named if name.startswith(f"{place}{CATALOG_DELIMITER}"))
    children = [name for name in beneath if CATALOG_DELIMITER not in name[len(place) + 1 :]]
    shown = await _describable(authz, {child: named[child] for child in children})
    return WarehouseStatistics(
        warehouse=warehouse_id,
        namespace=namespace,
        tables=tables.total,
        namespaces=len(beneath),
        children=[
            NamespaceCount(
                namespace=child,
                tables=tables.by_child.get(child[len(place) + 1 :], 0),
                namespaces=sum(1 for name in beneath if name.startswith(f"{child}{CATALOG_DELIMITER}")),
            )
            for child in children
            if child in shown
        ],
    )


def _names(recorded: RecordedNamespaces) -> dict[str, str | None]:
    """Each namespace the index records, by name, with the uuid it carries (``None`` for one carrying none)."""
    return {**dict.fromkeys(recorded.unidentified), **{name: uuid for uuid, name in recorded.by_uuid.items()}}


async def _describes(authz: decisions.Authorization | None, place: str, named: dict[str, str | None]) -> bool:
    """Whether the index records the namespace ``place`` and the caller may describe it, the decision audited."""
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
    """Those of ``namespaces`` the caller may describe, in one round trip; every one with authorization off. One carrying
    no uuid holds no grant, so it is describable by no one ([[LH-534]])."""
    if authz is None:
        return set(namespaces)
    objects = {name: fga_ids.namespace_object(uuid) for name, uuid in namespaces.items() if uuid is not None}
    allowed = await authz.batch_check(visible_pages.LISTING_RELATION, sorted(set(objects.values()))) if objects else {}
    return {name for name, obj in objects.items() if allowed.get(obj, False)}
