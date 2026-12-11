"""What maintenance's drift reconciler reads of the estate's grants and asks the catalog to repair, judged on the
catalog's own registries and indexes ([[LH-061]], [[XC-084]]).

Maintenance holds no OpenFGA credential. OpenFGA has no per-tuple access control, so a client that may write one tuple
may write any, and one able to grant itself an owner or estate rung could lift a hold through the catalog's own doors.
The catalog therefore reads the store's grant census for maintenance's drift report, and makes the two repairs that
report drives: it revokes the grants of an object no registry names (a ghost), and writes a warehouse's tenancy edge,
which the warehouse's registry record justifies. Each candidate maintenance names is judged again here, on reads that
refuse rather than skip what they cannot read: a revoke justified by an absence is justified only by a complete read.

A REVOKE OF A LIVE OBJECT'S GRANTS IS THE WORST THING THIS MODULE CAN DO, so every object is judged on readings that
precede its grants in the door that brings it into being and outlast them in the doors that end it: a project's or
warehouse's row, a table's row, and for a namespace a claim on its row, then its create's filing and the indexes
(:func:`namespace_refusals`). A reading that cannot be had refuses the revoke.
"""

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from functools import partial
from typing import Final

from fastapi.concurrency import run_in_threadpool
from lance_namespace import InternalError, ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, ValidationError

from catalog.core.config import Settings
from catalog.services import events_owed, manifest_reclaim, namespace_judgements, projects
from catalog.services.announcement_intents import Filed, NamespaceCreated
from catalog.services.events_owed import FiledEvent
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.governed.settings import FgaSettings
from lakehouse.lancekit.lance_session import fresh_session
from lakehouse.records import namespace_index, table_rows, warehouse_records
from lakehouse.records.table_rows import TableRow
from lakehouse.records.warehouse_records import WarehouseRecord


log = logging.getLogger(__name__)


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


class Judgement(BaseModel):
    """Why each object judged keeps its grants, ``None`` for a ghost; the request ``by`` whose claims hold the namespaces
    judged, which a namespace's ending must find still holding its row (``object_endings.end_judged_namespace``); and
    until when (``time.monotonic``) the request acts at all, a margin short of the catalog's timer's withdrawal."""

    model_config = ConfigDict(frozen=True)

    refusals: dict[str, str | None]
    by: str
    until: float

    def still_held(self) -> bool:
        """Whether the request may still act: its claims were taken less than ``namespace_judgements.HELD`` ago."""
        return time.monotonic() < self.until


#: Why an object whose id is not a uuid in the spelling the catalog mints is kept.
UNMINTED: Final = "its id is not a uuid as the catalog spells the ones it mints (lower-case, hyphenated), so it names no object the catalog governs and this door ends nothing of it"
#: Why a namespace judged on evidence read after the request's claims stopped holding is kept.
OUTLIVED: Final = "the judgement outlived its claim on the namespace's row; the next request judges it again"


def minted_uuid(obj: str) -> str | None:
    """The uuid ``obj``, a ``table:`` or ``namespace:`` object, is keyed by, or ``None`` where its id is not the
    canonical spelling of a uuid (``str(UUID(id)) == id``), the only one the catalog mints and every row and record is
    keyed by. Every lookup of a judged object goes through this one key, so no reading or ending can be handed another
    spelling of a uuid and answer, or end, the object the canonical one names."""
    key = obj.partition(":")[2]
    try:
        canonical = str(uuid.UUID(key))
    except ValueError:
        return None
    return key if canonical == key else None


@asynccontextmanager
async def judging(database: Database, settings: Settings, objects: Sequence[str]) -> AsyncGenerator[Judgement]:
    """Judge why each of ``objects``' grants are not a ghost's (``None`` for one no registry or index names) and hold the
    judgement for the block: a table by its row (:func:`row_refusal`), a namespace as :func:`namespace_refusals` judges it
    under a claim on its row, a project or warehouse by its row. A table or namespace whose id is not a uuid as the
    catalog spells it is kept (:data:`UNMINTED`): every row is keyed by the canonical spelling, so another spelling reads
    as no row while its canonical form may name a live object. The claims are withdrawn when the block ends, the rows of
    the namespaces it ended having gone with them; one a stopped request leaves is the catalog's timer's to withdraw. A
    request naming no namespace claims nothing, and its block ends with no withdrawal.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    by = uuid.uuid7().hex
    # Set before the claims are asked for: a claim may land before the judgement fails, and is withdrawn all the same.
    claimed = False
    try:
        platform = platform_objects(settings)
        governed = [obj for obj in objects if obj.partition(":")[0] in ("table", "namespace") and obj not in platform]
        refusals: dict[str, str | None] = {obj: UNMINTED for obj in governed if minted_uuid(obj) is None}
        minted = {obj: key for obj in governed if (key := minted_uuid(obj)) is not None}
        namespaces = {obj: key for obj, key in minted.items() if obj.startswith("namespace:")}
        until = time.monotonic() + namespace_judgements.HELD.total_seconds()
        if namespaces:
            claimed = True
            judged, until = await namespace_refusals(database, settings, namespaces, by=by)
            refusals |= judged
        tables = {obj: key for obj, key in minted.items() if obj.startswith("table:")}
        if tables:
            async with database.reading() as session:
                held = await table_rows.of_uuids(session, list(tables.values()))
            refusals |= {obj: row_refusal(row) if (row := held.get(key)) is not None else None for obj, key in tables.items()}
        for obj in objects:
            if obj not in refusals:
                refusals[obj] = await _ghost_refusal(database, obj, platform=platform)
        yield Judgement(refusals=refusals, by=by, until=until)
    finally:
        if claimed:
            await _withdrawn(database, by=by)


#: The withdrawals running on past a request the server cancelled, held so none is collected before it ends.
_WITHDRAWING: set[asyncio.Task[set[str]]] = set()


async def _withdrawn(database: Database, *, by: str) -> None:
    """Withdraw the request ``by``'s claims, as a task of its own the request's cancellation does not reach: a server
    shutting down cancels the doors it is serving (``lakehouse.service_app.deadline``), and a withdrawal cut short would
    leave the namespaces' drops and labels answering 409 until the catalog's timer withdraws the claims past the lease.
    A withdrawal the database fails is tried once more, which is safe whatever the first one applied: it withdraws only
    what ``by`` still holds."""

    async def once() -> set[str]:
        async with database.writing() as session:
            return await namespace_judgements.withdraw(session, by=by)

    async def withdraw() -> set[str]:
        try:
            return await once()
        except (ServiceUnavailableError, InternalError) as exc:
            log.warning("namespace_judgement_withdrawal_retried", extra={"by": by, "error": f"{type(exc).__name__}: {exc}"[:300]})
            return await once()

    withdrawal = asyncio.create_task(withdraw())
    _WITHDRAWING.add(withdrawal)
    withdrawal.add_done_callback(_WITHDRAWING.discard)
    withdrawal.add_done_callback(partial(_said_if_failed, by=by))
    await asyncio.shield(withdrawal)


def _said_if_failed(withdrawal: asyncio.Task[set[str]], *, by: str) -> None:
    """Log a withdrawal that failed or was cancelled (a loop closing under it), which no caller may be left awaiting: its
    claims are then the catalog's timer's to withdraw past the lease."""
    if withdrawal.cancelled():
        log.warning("namespace_judgement_withdrawal_cancelled", extra={"by": by})
        return
    if (exc := withdrawal.exception()) is None:
        return
    log.error("namespace_judgement_not_withdrawn", extra={"by": by, "error": f"{type(exc).__name__}: {exc}"[:300]})


async def _ghost_refusal(database: Database, obj: str, *, platform: frozenset[str]) -> str | None:
    kind, _, key = obj.partition(":")
    if obj in platform:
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
        case _:
            return f"no drift report finds a ghost {kind!r}, so none is judged here"


async def namespace_refusals(database: Database, settings: Settings, objects: Mapping[str, str], *, by: str) -> tuple[dict[str, str | None], float]:
    """Why each ``namespace:<uuid>`` of ``objects`` (each keyed by its uuid, as :func:`minted_uuid` spells it) keeps its
    grants, or ``None`` for a namespace that is gone, judged under the request ``by``'s claim on each one's row; and until
    when (``time.monotonic``) the request may act on a ghost: :data:`namespace_judgements.HELD` from the moment the claim
    committed, on the database's clock. Evidence finished being read past that is not acted on: every namespace it would
    have judged gone is kept (:data:`OUTLIVED`).

    In order, each step taken only once the one before it has committed or been read:

    1. The claim (``namespace_judgements.claim``), one transaction for every namespace, in uuid order. A row in the trash
       keeps the grants for its undrop, and a row owing a step keeps them for its request or the catalog's timer: the
       claim lands on neither. While it stands no door takes a namespace's index row away and puts it back, so the reads
       below are not raced by one.
    2. Its create's filing, one query for every namespace: a filing on it standing ``intended`` is a create its door, or
       the catalog's relay, is still settling, which may yet write the namespace the grants are for. A create files before
       it writes its first grant and settles the filing once the index records the namespace
       (``catalog.api.v1.endpoints.namespaces``), so a create is kept from its first grant to the index read below. A
       filing that cannot be read keeps the grants too.
    3. The index at every root the catalog serves (:mod:`lakehouse.records.namespace_index`), read whole on a fresh
       evidence session: one recording it means it stands, and a root that cannot be read or a namespace recording no uuid
       refuses every revoke.

    A namespace none of them keeps was removed for good, and what is left on its uuid is an ending an outage cut short:
    the drop's revoke takes the ``child`` edge first (``fga_writes.revoke_object_tuples``), so it lends nothing, and a
    retry of the drop by name is refused, since the name is gone. Its ending is still conditional on the claim holding
    its row (``object_endings.end_judged_namespace``), so the deadline is a margin, and the row is the arbiter.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    async with database.writing() as session:
        claimed = await namespace_judgements.claim(session, list(objects.values()), by=by)
    until = time.monotonic() + claimed.held_for.total_seconds()
    refusals: dict[str, str | None] = {obj: claimed.kept[key] for obj, key in objects.items() if key in claimed.kept}
    unsettled = [obj for obj in objects if obj not in refusals]
    async with database.reading() as session:
        filed = await events_owed.filed_on_each(session, unsettled)
    refusals |= {obj: why for obj in unsettled if (why := _create_filed(filed.get(obj, []))) is not None}
    unsettled = [obj for obj in unsettled if obj not in refusals]
    if not unsettled:
        return refusals, until
    roots = await manifest_reclaim.roots(database, settings)
    try:
        recorded = await run_in_threadpool(partial(namespace_index.recorded_namespaces, roots, settings.storage_options(), session=fresh_session()))
    except (OSError, ValueError, RuntimeError) as exc:
        unread = f"the namespaces the indexes record could not be read whole, so none is known gone: {type(exc).__name__}: {exc}"
        return refusals | dict.fromkeys(unsettled, unread), until
    if recorded.unidentified:
        unidentified = f"the indexes record namespaces carrying no uuid ({', '.join(recorded.unidentified)}), so none is known gone"
        return refusals | dict.fromkeys(unsettled, unidentified), until
    outlived = time.monotonic() >= until
    for obj in unsettled:
        name = recorded.by_uuid.get(objects[obj])
        refusals[obj] = f"the namespace stands as {name!r}" if name is not None else OUTLIVED if outlived else None
    return refusals, until


def _create_filed(filings: Sequence[FiledEvent]) -> str | None:
    """Why ``filings``, those standing on one object, keep its grants: a create filed one and has not settled it, or one
    cannot be read."""
    for row in filings:
        try:
            filed = Filed.model_validate(row.evidence)
        except ValidationError:
            return f"a filing on it ({row.filing}) cannot be read, so whether it is a create still settling is unknown"
        if isinstance(filed.evidence, NamespaceCreated):
            return f"its create's filing ({row.filing}) is not settled: its door, or the catalog's relay, may yet write the namespace"
    return None


def tenancy_edge(record: WarehouseRecord | None, warehouse_id: str) -> fga_writes.ClientTuple | str:
    """The warehouse's tenancy pointer as its record names it, or why the record justifies none.

    Relation ``project``, as the catalog seeds it at the warehouse's creation: the model's warehouse type declares
    ``project: [project]`` and no ``parent``, so the structural edge a warehouse holds is this one.
    """
    if record is None:
        return f"no warehouse {warehouse_id!r} stands"
    return fga_writes.ClientTuple(user=fga_ids.project_object(record.project), relation="project", object=fga_ids.warehouse_object(warehouse_id))
