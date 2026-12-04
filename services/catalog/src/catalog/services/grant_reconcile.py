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

from catalog.core.config import Settings
from catalog.services import projects
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.governed.settings import FgaSettings
from lakehouse.records import table_rows, warehouse_records
from lakehouse.records.table_rows import TableRow
from lakehouse.records.warehouse_records import WarehouseRecord


def platform_objects(settings: FgaSettings) -> frozenset[str]:
    """The objects a deployment keeps for itself, which no registry names and no drift report reads as a ghost: the
    estate root and the estate's own warehouse, whose namespaces hang off it."""
    return frozenset({settings.fga_root_object, settings.fga_default_warehouse_object})


def row_refusal(row: TableRow) -> str:
    """Why the grants of the table ``row`` holds the location for are not a ghost's: a table's row stands from the door that
    brings it into being until the table ends, so the row keeps its grants whatever state it is in. A door grants a table
    it brings into being once the row records its uuid and before the backend records its name ([[LH-588]]); a door cut
    there leaves the step owed on the row, which the catalog's timer completes or undoes, the grants with it."""
    if row.owed_step is not None:
        return f"a request owes the table's {row.owed_step} on its row: its door, or the catalog's timer, is completing it"
    if row.dropped:
        return "a trash record keeps the table for its undrop"
    return "the table's row holds its location"


async def ghost_refusal(database: Database, settings: Settings, obj: str) -> str | None:
    """Why ``obj``'s grants are not a ghost's, or ``None`` when no registry names the object: a table by its row
    (:func:`row_refusal`).

    Raises:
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
            async with database.reading() as session:
                held = (await table_rows.of_uuids(session, [key])).get(key)
            return row_refusal(held) if held is not None else None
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
