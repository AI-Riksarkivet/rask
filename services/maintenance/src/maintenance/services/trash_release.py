"""Asks the catalog to release dropped objects at their deadline: every grant on the object is revoked.

A release deletes no byte, so it needs neither a clean drift report nor the purge's opt-in. After it nobody can restore
the object, and the purge may delete its bytes.

An object that stands again is held back, since a release would strip a live object's grants: an undrop registers its
table before it clears the trash record, and a crash between the two leaves the record. A table under no root that was
read is held back too. The catalog judges each object again before it revokes anything.
"""

import logging
from functools import partial

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from lakehouse.database import Database
from lakehouse.lancekit.base_refs import location_within
from lakehouse.records import trash, warehouse_records
from lakehouse.records.trash import TrashRecord
from lakehouse.storage.options import on_s3
from lakehouse.storage.uri import split_s3_uri
from maintenance.core.config import MaintenanceCatalogDoor, MaintenanceSettings, MaintenanceStore
from maintenance.services.credentials import MaintenanceDenied, TableNotGoverned, VendUndecided, release_trash
from maintenance.services.outcomes import Failed, Refused
from maintenance.services.purge import Liveness, liveness_across, still_registered


log = logging.getLogger(__name__)

_STILL_REGISTERED = "still registered: recovered or re-registered since the drop, so its grants are a live object's"
_MANIFEST_UNREADABLE = "a manifest could not be read, so whether the object stands again cannot be told"


class ReleasedRecord(BaseModel):
    """One drop whose grants the catalog revoked."""

    kind: str
    id: str
    uuid: str
    expires_at: str
    tuples_revoked: int = 0
    #: False when the record was gone before it could be marked released. The grants are revoked either way.
    marked: bool = True


class TrashReleaseReport(BaseModel):
    """What one run released and kept."""

    #: False when the run stopped before its first record; `reason` says why.
    ran: bool = False
    reason: str | None = None
    released: list[ReleasedRecord] = Field(default_factory=list)
    #: Drops that keep their grants, by this module's judgement or the catalog's.
    refused: list[Refused] = Field(default_factory=list)
    #: Drops whose release failed. The next run asks again.
    failed: list[Failed] = Field(default_factory=list)
    #: Due drops past this run's cap, left for later runs.
    capped: int = 0

    @property
    def kept(self) -> bool:
        """Whether a record was refused or failed, and so keeps its grants."""
        return bool(self.refused or self.failed)


type _Judged = ReleasedRecord | Refused | Failed


def _report(judged: list[_Judged], *, capped: int = 0) -> TrashReleaseReport:
    return TrashReleaseReport(
        ran=True,
        released=[one for one in judged if isinstance(one, ReleasedRecord)],
        refused=[one for one in judged if isinstance(one, Refused)],
        failed=[one for one in judged if isinstance(one, Failed)],
        capped=capped,
    )


def roots_read(settings: MaintenanceStore, database: Database) -> set[str]:
    """Every root to look for live objects under, those of deactivated warehouses included. Blocking.

    Raises while the catalog's database does not answer: the live tables of a root left out would read as gone.
    """
    records = database.read_blocking(warehouse_records.standing_warehouses)
    buckets = {*settings.sweep_buckets, *(record.bucket for record in records)}
    return {f"s3://{bucket}" for bucket in buckets if bucket}


def _why_held(record: TrashRecord, *, roots: set[str], live: Liveness | None) -> str | None:
    if live is None:
        return _MANIFEST_UNREADABLE
    if still_registered(record, live):
        return _STILL_REGISTERED
    location = record.location
    if record.kind == "table" and location and not any(location_within(root, location) for root in roots):
        return f"location {location!r} is under no root this pass read, so whether its table stands again cannot be told"
    return None


async def _release_or_hold(record: TrashRecord, *, roots: set[str], live: Liveness | None, settings: MaintenanceCatalogDoor) -> _Judged:
    """Hold one record back, or ask the catalog to release it."""
    if (reason := _why_held(record, roots=roots, live=live)) is not None:
        return _held(record, reason)
    return await _asked_or_failed(record, settings)


async def _asked_or_failed(record: TrashRecord, settings: MaintenanceCatalogDoor) -> _Judged:
    """Ask the catalog to release one record. Never raises, so one record's failure does not stop the others."""
    try:
        return await _asked_of_the_catalog(record, settings)
    except Exception as exc:
        log.exception("trash_release_failed", extra={"kind": record.kind, "id": record.id})
        return Failed(kind=record.kind, id=record.id, uuid=record.uuid, error=f"{type(exc).__name__}: {exc}")


def _held(record: TrashRecord, reason: str) -> Refused:
    log.info("trash_release_held", extra={"kind": record.kind, "id": record.id, "reason": reason})
    return Refused(kind=record.kind, id=record.id, uuid=record.uuid, reason=reason)


async def _asked_of_the_catalog(record: TrashRecord, settings: MaintenanceCatalogDoor) -> ReleasedRecord | Refused:
    """Ask the catalog to release one record. One it refuses or does not decide keeps its grants."""
    kind, obj_id = record.kind, record.id
    uuid = record.uuid
    try:
        released = await run_in_threadpool(partial(release_trash, kind, uuid, settings))
    except (MaintenanceDenied, TableNotGoverned, VendUndecided) as exc:
        log.warning("trash_release_refused_by_the_catalog", extra={"kind": kind, "id": obj_id, "reason": str(exc)})
        return Refused(kind=kind, id=obj_id, uuid=uuid, reason=str(exc))
    log.warning("trash_released", extra={"kind": kind, "id": obj_id, "uuid": uuid, "tuples_revoked": released.tuples_revoked, "marked": released.stamped})
    return ReleasedRecord(kind=kind, id=obj_id, uuid=uuid, expires_at=record.expires_at, tuples_revoked=released.tuples_revoked, marked=released.stamped)


#: How many pages of due records one run reads to fill its cap when many of them are held back.
_PAGES_READ = 10


async def _due_page(database: Database, *, limit: int, after: TrashRecord | None) -> tuple[list[TrashRecord], int]:
    async with database.reading() as session:
        return await trash.due_for_release(session, limit=limit, after=after), await trash.count_due_for_release(session)


async def release_expired_trash(settings: MaintenanceSettings, *, database: Database) -> TrashReleaseReport:
    """Release the drops past their deadline that no task released. Never raises.

    The catalog is asked for at most `MAINTENANCE_TRASH_RELEASE_MAX_PER_TICK` of them, the least refused first. A record
    held back here takes none of that number.
    """
    cap = settings.trash_release_max_per_tick
    held: list[_Judged] = []
    askable: list[TrashRecord] = []
    try:
        # Everything the run shares is read here, so an outage stops it before the first record.
        storage_options = settings.storage_options()
        roots = await run_in_threadpool(roots_read, settings, database)
        page, due = await _due_page(database, limit=cap, after=None)
        live = await run_in_threadpool(liveness_across, roots, storage_options) if page else None
        for _ in range(_PAGES_READ):
            reasons = [(record, _why_held(record, roots=roots, live=live)) for record in page]
            held += [_held(record, reason) for record, reason in reasons if reason is not None]
            askable += [record for record, reason in reasons if reason is None]
            if len(askable) >= cap or len(page) < cap:
                break
            page, due = await _due_page(database, limit=cap, after=page[-1])
    except Exception as exc:  # noqa: BLE001 — an unread session, registry or estate stops the release, not the audit
        reason = f"the trash, the warehouse registry or the estate could not be read ({type(exc).__name__}: {exc})"
        log.error("trash_release_blocked", extra={"reason": reason})
        return TrashReleaseReport(reason=reason)
    taken = askable[:cap]
    capped = max(due - len(held) - len(taken), 0)
    return _report([*held, *[await _asked_or_failed(record, settings) for record in taken]], capped=capped)


async def release_record(record: TrashRecord, settings: MaintenanceSettings, *, database: Database) -> TrashReleaseReport:
    """Release one drop once it is past its deadline. Never raises.

    A record that is not due, is released already, or is held by a request's unfinished step gives an empty report. Whether
    a table stands again is read from the one root its location is in; a namespace has no such root, so all are read.
    """
    if not record.past_deadline() or record.is_released or record.owed_step is not None:
        return _report([])
    try:
        storage_options = settings.storage_options()
        own = root_of(record)
        roots = {own} if own is not None else await run_in_threadpool(roots_read, settings, database)
        live = await run_in_threadpool(liveness_across, roots, storage_options)
    except Exception as exc:  # noqa: BLE001 — an unread session, registry or estate stops the release, not the task
        reason = f"the warehouse registry or the estate could not be read ({type(exc).__name__}: {exc})"
        log.error("trash_release_blocked", extra={"reason": reason, "uuid": record.uuid})
        return TrashReleaseReport(reason=reason)
    return _report([await _release_or_hold(record, roots=roots, live=live, settings=settings)])


def root_of(record: TrashRecord) -> str | None:
    """The bucket of a table record's `s3://` location, whose `__manifest` records every table there. Else `None`."""
    location = record.location
    if record.kind != "table" or not on_s3(location):
        return None
    bucket = split_s3_uri(location)[0]
    return f"s3://{bucket}" if bucket else None
