"""What maintenance's drift reconciler reads of the estate's grants and asks the catalog to repair, judged on the
catalog's own registries ([[LH-061]], [[XC-084]]).

Maintenance holds no OpenFGA credential. OpenFGA has no per-tuple access control, so a client that may write one tuple
may write any, and one able to grant itself an owner or estate rung could lift a hold through the catalog's own doors.
The catalog therefore reads the store's grant census for maintenance's drift report, and makes the two repairs that
report drives: it revokes the grants of an object no registry names (a ghost), and writes a warehouse's tenancy edge,
which the warehouse's registry record justifies. Each candidate maintenance names is judged again here, on reads that
refuse rather than skip what they cannot read: a revoke justified by an absence is justified only by a complete read.

Every function is BLOCKING IO; callers threadpool it.
"""

from collections.abc import Callable
from datetime import datetime

from fastapi.concurrency import run_in_threadpool

from catalog.core.config import CatalogStore, Settings
from catalog.services import projects, table_claims
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.governed.settings import FgaSettings
from lakehouse.records import location_claims, trash, warehouse_records
from lakehouse.records.warehouse_records import WarehouseRecord


def platform_objects(settings: FgaSettings) -> frozenset[str]:
    """The objects a deployment keeps for itself, which no registry names and no drift report reads as a ghost: the
    estate root and the estate's own warehouse, whose namespaces hang off it."""
    return frozenset({settings.fga_root_object, settings.fga_default_warehouse_object})


def held_table_claims(settings: CatalogStore) -> dict[str, location_claims.LocationClaim]:
    """Every held location claim recording a table's uuid, by the table's object (``table:<uuid>``): a live table's, a dropped one's the trash keeps
    a claim for, or one a door took for a table it is writing or died writing.

    Raises:
        ValueError: A claim record cannot be read, which may be a live table's.
        StorageError: The store refused the listing, or did not answer it.
    """
    claims = location_claims.every_claim(table_claims.claim_store(settings))
    return {fga_ids.table_object(claim.uuid): claim for claim in claims if claim.released_at is None and claim.uuid}


def claim_refusal(claim: location_claims.LocationClaim, *, now: datetime, stands: Callable[[], bool]) -> str | None:
    """Why the grants of the table ``claim`` records are not a ghost's, or ``None`` when the claim keeps no table.

    A door grants a table it brings into being once its location's claim records the uuid and before the backend
    records the table ([[LH-588]]), so a claim whose table does not stand is either a door's at work, within the claim's
    lease (the bound every take of the location already waits out), or a door's that died, whose grants grant nothing
    and go. ``now`` is the store's clock; ``stands`` asks whether the table stands at the location, or the trash keeps it
    there, and raises when it cannot tell.
    """
    if claim.within_lease(now):
        return "a location claim records the table, taken within its lease: its door may still be writing it"
    if claim.fenced_against(None, now):
        return "a request is acting on the table its location claim records"
    if stands():
        return "a held location claim records the table, which stands there or which the trash keeps"
    return None


async def ghost_refusal(database: Database, settings: Settings, obj: str) -> str | None:
    """Why ``obj``'s grants are not a ghost's, or ``None`` when no registry names the object; a table a held location
    claim records is judged by :func:`claim_refusal` first.

    Raises:
        ValueError: A trash record cannot be read, which may be the object's.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    kind, _, key = obj.partition(":")
    if obj in platform_objects(settings):
        return "the deployment keeps the object for itself"
    match kind:
        case "project":
            async with database.reading() as session:
                stands = await projects.get_project(session, key) is not None
            return f"the project {key!r} stands" if stands else None
        case "warehouse":
            async with database.reading() as session:
                stands = await warehouse_records.get_warehouse(session, key) is not None
            return f"the warehouse {key!r} stands" if stands else None
        case "table":
            kept = await run_in_threadpool(trash.keeps, settings.registry_root, settings.storage_options(), key)
            return "a trash record keeps the table for its undrop" if kept else None
        case _:
            return f"no drift report finds a ghost {kind!r}, so none is judged here"


def tenancy_edge(record: WarehouseRecord | None, warehouse_id: str) -> fga_writes.ClientTuple | str:
    """The warehouse's tenancy pointer as its record names it, or why the record justifies none.

    Relation ``project``, as the catalog seeds it at the warehouse's creation: the model's warehouse type declares
    ``project: [project]`` and no ``parent``, so the structural edge a warehouse holds is this one.
    """
    if record is None:
        return f"no warehouse {warehouse_id!r} stands"
    return fga_writes.ClientTuple(user=fga_ids.project_object(record.project), relation="project", object=fga_ids.warehouse_object(warehouse_id))
