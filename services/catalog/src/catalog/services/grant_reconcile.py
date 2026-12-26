"""Judges the repairs of grants that maintenance asks for, before the catalog makes them.

Maintenance finds the drift but holds no OpenFGA credential: OpenFGA has no access control per tuple, so a client that may
write one grant may write any. The catalog therefore judges each object again itself.

A ghost is an object with grants that no longer exists. Revoking the grants of a live object is the worst mistake to make
here, so an object is a ghost only when every read that could show it was complete. A read that fails keeps its grants.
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
from lakehouse.governed.fga_model import hierarchy_edge_tuples  # noqa: TID251 — a warehouse's link to its project
from lakehouse.governed.settings import FgaSettings
from lakehouse.lancekit.lance_session import fresh_session
from lakehouse.problems.ns_errors import TransactionRolledBackError
from lakehouse.records import namespace_index, table_rows, warehouse_records
from lakehouse.records.table_rows import TableRow
from lakehouse.records.warehouse_records import WarehouseRecord


log = logging.getLogger(__name__)


def platform_objects(settings: FgaSettings) -> frozenset[str]:
    """The objects that exist in no registry and are still no ghosts: the estate root and the estate's own warehouse."""
    return frozenset({settings.fga_root_object, settings.fga_default_warehouse_object})


def row_refusal(row: TableRow) -> str:
    """Why the table of `row` keeps its grants.

    A row in any state keeps them. A create writes the grants before the table's name is recorded, and when it stops there
    the catalog's timer completes or undoes it from the row.
    """
    if row.owed_step is not None:
        return f"a request owes the table's {row.owed_step} on its row: its door, or the catalog's timer, is completing it"
    if row.dropped:
        return "a trash record keeps the table for its undrop"
    return "the table's row holds its location"


class Judgement(BaseModel):
    """What one request may repair."""

    model_config = ConfigDict(frozen=True)

    #: Why each object keeps its grants, or `None` for a ghost.
    refusals: dict[str, str | None]
    #: The request, which holds the claims on the namespaces it judged. Ending one requires that the claim still stands.
    by: str
    #: When the request must stop acting, a time of `monotonic`.
    until: float

    def still_held(self) -> bool:
        """Whether the request may still act on its judgement."""
        return time.monotonic() < self.until


#: Why an object is kept whose id is not a uuid as the catalog spells it.
UNMINTED: Final = (
    "its id is not a uuid as the catalog spells the ones it mints (lower-case, hyphenated), so it names no object the catalog governs "
    "and this door ends nothing of it"
)
#: Why a namespace is kept when reading its evidence took longer than the claim holds.
OUTLIVED: Final = "the judgement outlived its claim on the namespace's row; the next request judges it again"


def minted_uuid(obj: str) -> str | None:
    """The uuid of a `table:` or `namespace:` object, or `None` when its id is not in the canonical spelling.

    Rows are keyed by the canonical spelling. Another spelling would find no row, and look like a ghost, while the uuid it
    stands for may be a live object's.
    """
    key = obj.partition(":")[2]
    try:
        canonical = str(uuid.UUID(key))
    except ValueError:
        return None
    return key if canonical == key else None


@asynccontextmanager
async def judging(database: Database, settings: Settings, objects: Sequence[str]) -> AsyncGenerator[Judgement]:
    """Judge which of `objects` are ghosts, and hold that judgement while the block runs.

    Each namespace is claimed for the length of the block, so that no request can bring it back meanwhile. The claims of a
    request that dies are withdrawn by the catalog's timer.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    by = uuid.uuid7().hex
    # Set before the claims are asked for, since they may be taken before the judgement fails.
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
            await withdraw_claims(database, by=by)


#: Holds each withdrawal that is running, because the event loop keeps only a weak reference to a task.
_WITHDRAWING: set[asyncio.Task[set[str]]] = set()


async def withdraw_claims(database: Database, *, by: str) -> None:
    """Withdraw the claims of the request `by`, trying twice, and finish even when the request is cancelled.

    While a claim stands, drops and labels of its namespace are refused with a 409.
    """

    async def once() -> set[str]:
        async with database.writing() as session:
            return await namespace_judgements.withdraw(session, by=by)

    async def withdraw() -> set[str]:
        try:
            return await once()
        except (ServiceUnavailableError, InternalError, TransactionRolledBackError) as exc:
            log.warning("namespace_judgement_withdrawal_retried", extra={"by": by, "error": f"{type(exc).__name__}: {exc}"[:300]})
            return await once()

    withdrawal = asyncio.create_task(withdraw())
    _WITHDRAWING.add(withdrawal)
    withdrawal.add_done_callback(_WITHDRAWING.discard)
    withdrawal.add_done_callback(partial(_said_if_failed, by=by))
    await asyncio.shield(withdrawal)


def _said_if_failed(withdrawal: asyncio.Task[set[str]], *, by: str) -> None:
    """Log a withdrawal that failed or was cancelled, since the request that started it may be gone."""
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
    """Judge which namespaces are ghosts, under claims that the request `by` takes.

    The order matters. A namespace is claimed first, so that no request can remove its index entry and put it back between
    the reads. Its unsettled create is read next, and the indexes last: a create files an event before its first grant and
    settles it once the index holds the namespace, so one of the two reads always shows it.

    Args:
        database: The catalog's database.
        settings: The settings that name the roots to read.
        objects: The uuid of each `namespace:` object, by object.
        by: The request that takes the claims. The caller withdraws them.

    Returns:
        Why each object keeps its grants, `None` for a ghost, and the time of `monotonic` until which the caller may act.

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
    """Why the unsettled `filings` of one object keep its grants: one is a create, or one cannot be read."""
    for row in filings:
        try:
            filed = Filed.model_validate(row.evidence)
        except ValidationError:
            return f"a filing on it ({row.filing}) cannot be read, so whether it is a create still settling is unknown"
        if isinstance(filed.evidence, NamespaceCreated):
            return f"its create's filing ({row.filing}) is not settled: its door, or the catalog's relay, may yet write the namespace"
    return None


def tenancy_link(record: WarehouseRecord | None, warehouse_id: str) -> list[fga_writes.ClientTuple] | str:
    """The two tuples that link a warehouse to the project its record names, or why there are none."""
    if record is None:
        return f"no warehouse {warehouse_id!r} stands"
    return hierarchy_edge_tuples(child_object=fga_ids.warehouse_object(warehouse_id), parent_object=fga_ids.project_object(record.project))
