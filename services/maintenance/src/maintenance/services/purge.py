"""Deletes the bytes of dropped objects whose grace period has ended. No other module of this service does.

For each released trash record, in this order:

1. Delete the table's bytes, signed with a session the catalog vends for this record alone. The table's root goes first,
   its data directories after it, and `_versions/` is the last of the root.
2. Have the catalog end the record. It does so only once its own listing finds the place empty, and owes the bus the
   purge's event, which this service signed, in the transaction that ends the record.

A purge that stops part-way leaves the record, and the next one finishes it.

`check` refuses a record whose object stands again, or whose location is not one table's own place in the maintained
estate. The scan's purge also runs only when the drift report of the same scan is clean (`report_is_clean`).
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from functools import partial
from typing import Final

import pyarrow.fs as pafs
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import Database
from lakehouse.events.control_emit import ControlEmitter, NoopControlEmitter
from lakehouse.events.control_events import CatalogControlEvent, ControlAction, ControlObjectType, ControlUuids
from lakehouse.lancekit.base_refs import decoded_path, decoded_segments, location_within, names_a_location, store_of
from lakehouse.lancekit.filters import lance_filter
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.lancekit.manifest_ids import catalog_id, manifest_object_id
from lakehouse.lancekit.table_layout import VERSIONS_DIR, are_the_tables_own
from lakehouse.records import trash, warehouse_records
from lakehouse.records.base_registry import RecordedBase
from lakehouse.records.control_prefixes import CONTROL_PREFIXES
from lakehouse.records.data_directories import delete_directories, directories_to_end, directory_uri
from lakehouse.records.trash import TrashRecord
from lakehouse.storage.objectfs import fs_and_base
from lakehouse.storage.options import StorageOptions, on_s3
from lakehouse.storage.stored_objects import StoredObject, delete_objects, list_under
from lakehouse.table_paths import objects_at, spellings
from maintenance.core.config import MaintenanceCatalogDoor, MaintenanceSettings, MaintenanceStore, shared_lance_session
from maintenance.core.metrics import record_trash_purge
from maintenance.services.credentials import (
    MaintenanceDenied,
    TableNotGoverned,
    VendUndecided,
    end_trash,
    note_trash_refusal,
    reclaim_options_for,
)
from maintenance.services.naming import manifest_uuid
from maintenance.services.outcomes import Refused
from maintenance.services.reconcile import MANIFEST_DIR, NON_GATING_CATEGORIES, WALK_CATEGORIES, OrphanedTrash, ReconcileReport


log = logging.getLogger(__name__)

#: The actor of every purge event: the grace period ended, and no person asked for the delete.
ACTOR = "service:maintenance"


_STILL_REGISTERED = "still registered — recovered or re-registered since the drop, so these bytes are LIVE"
_LOCATION_LIVE = "a registered table's location contains or sits inside these bytes, so they are LIVE"
_MANIFEST_UNREADABLE = "the object manifest could not be read, so liveness cannot be re-checked — refusing to delete blind"
_PURGE_OFF = (
    "MAINTENANCE_TRASH_PURGE_ENABLED is off — reclamation is opt-in and report-only is the shipped default "
    "(an expired drop's grants are already released; turning it on deletes its bytes); set MAINTENANCE_TRASH_PURGE_DRY_RUN to see what it would reclaim first"
)


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


class PurgedRecord(BaseModel):
    """One trash record whose bytes and grants are gone."""

    kind: str
    id: str
    #: Empty for a namespace, which has no bytes of its own.
    location: str
    expires_at: str
    bytes_deleted: int = 0
    files_deleted: int = 0
    tuples_revoked: int = 0


class RefusedRecord(Refused):
    """One expired trash record the purge left as it is, and why."""

    #: How many times the record has been refused, this one included; `None` when the catalog could not note it.
    attempts: int | None = None


class PlannedRecord(BaseModel):
    """One record a dry run would have purged. Its size is unknown until the delete lists it, so it carries none."""

    kind: str
    id: str
    location: str
    expires_at: str


class TrashPurgeReport(BaseModel):
    """What one run of the purge did, planned and refused."""

    enabled: bool = False
    #: False when the run stopped before its first record; `reason` says why.
    ran: bool = False
    reason: str | None = None
    #: Released records waiting, those past the cap included. Meaningful only when `ran`.
    due: int = 0
    dry_run: bool = False
    #: Empty on a dry run, which fills `would_purge` instead.
    purged: list[PurgedRecord] = Field(default_factory=list)
    would_purge: list[PlannedRecord] = Field(default_factory=list)
    refused: list[RefusedRecord] = Field(default_factory=list)
    #: Due records past this run's cap, left for later runs.
    capped: int = 0
    #: Categories the drift report skipped. They do not block the purge, and nobody checked them.
    skipped_categories: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Selection + the gate
# --------------------------------------------------------------------------- #


def due_records(database: Database, *, limit: int) -> tuple[list[TrashRecord], int]:
    """The `limit` released records to purge first, and how many are due in all. Blocking.

    The least refused come first, then the longest due: by age alone, records refused every time would fill the cap on
    every run and nothing behind them would ever be purged.
    """

    async def read(session: AsyncSession) -> tuple[list[TrashRecord], int]:
        return await trash.due_for_purge(session, limit=limit), await trash.count_due_for_purge(session)

    return database.read_blocking(read)


#: Categories that may be unavailable without blocking the purge: they judge only grants, which change neither the bytes
#: the purge deletes nor the live tables it checks them against.
UNREAD_BY_THE_PURGE: Final = frozenset({"ghost_namespaces", "unlinked_objects", "untenanted_warehouses"})


def report_is_clean(report: ReconcileReport) -> str | None:
    """Why `report` does not clear the purge to run, or `None` when it does.

    The purge looks for live tables only under the roots the warehouse registry names. So the report must show that the
    registry, the stores and the grants agree, that every category was checked, that every source was read whole, and that
    storage was walked. Otherwise a live table under a root nobody named could lose its bytes.
    """
    if report.total:
        # Names only the categories `total` counts; the others would send an operator to work that unblocks nothing.
        drifting = sorted(name for name, count in report.counts.items() if count and name not in NON_GATING_CATEGORIES)
        return f"the drift report is NOT clean: {report.total} finding(s) across {drifting}"
    if unchecked := sorted(u.category for u in report.unavailable if u.category not in UNREAD_BY_THE_PURGE):
        return f"the drift report could not check {unchecked} — a category nobody looked at is not a clean one"
    if report.incomplete:
        return f"the drift report is INCOMPLETE ({sorted({i.source for i in report.incomplete})}) — a partial scan cannot certify the estate"
    if unwalked := sorted(s.category for s in report.skipped if s.category in WALK_CATEGORIES):
        return f"the drift report walked no storage ({unwalked} skipped): only the daily scan's report can certify the estate"
    return None


# --------------------------------------------------------------------------- #
# The maintained estate + the liveness re-check
# --------------------------------------------------------------------------- #


def maintained_roots(settings: MaintenanceStore, database: Database) -> set[str]:
    """The root URIs under which this service may delete: the configured buckets and every standing warehouse's. Blocking.

    A deactivated warehouse is left out, so nothing dropped from it is purged while it is quarantined. Raises while the
    catalog's database does not answer; do not purge on a partial set.
    """
    buckets = set(settings.sweep_buckets)
    buckets |= set(warehouse_records.maintainable_buckets(database.read_blocking(warehouse_records.standing_warehouses)))
    return {f"s3://{bucket}" for bucket in buckets if bucket}


class Liveness(BaseModel):
    """What the `__manifest` rows of the roots read say is live."""

    ids: set[str] = Field(default_factory=set)
    #: Absolute locations of the live tables.
    locations: set[str] = Field(default_factory=set)
    #: A live namespace's id to its uuid.
    namespace_uuids: dict[str, str] = Field(default_factory=dict)

    def __or__(self, other: Liveness) -> Liveness:
        return Liveness(ids=self.ids | other.ids, locations=self.locations | other.locations, namespace_uuids=self.namespace_uuids | other.namespace_uuids)

    def resolves_into(self, location: str) -> bool:
        """Whether a live table's location equals, contains or sits under `location`."""
        return any(location_within(live, location) or location_within(location, live) for live in self.locations)


def manifest_rows(root: str, storage_options: StorageOptions) -> list[dict[str, object]] | None:
    """Every row of `root`'s `__manifest`, its `object_id` as the catalog spells it, or `None` when it cannot be read.

    A root with no manifest yet gives an empty list. Never take `None` for one: it would read as "nothing is live".
    """
    return _manifest_rows(root, storage_options, where=None)


def manifest_rows_named(root: str, storage_options: StorageOptions, names: Sequence[Sequence[str]]) -> list[dict[str, object]] | None:
    """The rows of `root`'s `__manifest` for `names`, each a name's segments, or `None` when it cannot be read.

    Raises:
        ValueError: `names` is empty.
    """
    ids = [manifest_object_id(name) for name in names]
    return _manifest_rows(root, storage_options, where=lance_filter(t"object_id IN ({ids})"))


def _manifest_rows(root: str, storage_options: StorageOptions, *, where: str | None) -> list[dict[str, object]] | None:
    try:
        fs, base = fs_and_base(root, storage_options)
        if fs.get_file_info(f"{base}/{MANIFEST_DIR}/_versions").type != pafs.FileType.Directory:
            return []
        manifest_uri = f"s3://{base}/{MANIFEST_DIR}" if on_s3(root) else f"{base}/{MANIFEST_DIR}"
        dataset = open_dataset(manifest_uri, storage_options=storage_options.in_clear(), session=shared_lance_session())
        rows = dataset.to_table(columns=["object_id", "object_type", "location", "metadata"], filter=where).to_pylist()
    except Exception:
        log.warning("trash_purge_manifest_unreadable", extra={"root": root}, exc_info=True)
        return None
    return [{**row, "object_id": catalog_id(str(row["object_id"]))} if row.get("object_id") else row for row in rows]


def table_location(root: str, row: Mapping[str, object]) -> str | None:
    """A table row's absolute location, or `None` for any other row. A stored location without a scheme is under `root`."""
    stored = str(row.get("location") or "").strip()
    if row.get("object_type") != "table" or not stored:
        return None
    return stored if "://" in stored else f"{root.rstrip('/')}/{stored.strip('/')}"


def manifest_liveness(root: str, storage_options: StorageOptions) -> Liveness | None:
    """What `root`'s `__manifest` says is live, tables and namespaces, or `None` when it cannot be read.

    On `None`, refuse every record.
    """
    rows = manifest_rows(root, storage_options)
    if rows is None:
        return None
    live = Liveness()
    for row in rows:
        if row["object_id"]:
            live.ids.add(str(row["object_id"]))
        if (location := table_location(root, row)) is not None:
            live.locations.add(location)
        elif row.get("object_type") == "namespace" and row["object_id"] and (uuid := manifest_uuid(row)) is not None:
            live.namespace_uuids[str(row["object_id"])] = uuid
    return live


def liveness_across(roots: set[str], storage_options: StorageOptions) -> Liveness | None:
    """What is live under any of `roots`, or `None` when one of them cannot be read.

    A live table under any root may hold a record's bytes, so reading fewer roots would delete more. One warehouse whose
    bucket cannot be reached therefore stops every purge until it answers or its record is removed.
    """
    live = Liveness()
    for root in sorted(roots):
        found = manifest_liveness(root, storage_options)
        if found is None:
            return None
        live |= found
    return live


def _root_of(location: str, roots: set[str]) -> str | None:
    """The longest of `roots` that `location` is under, or `None`."""
    for root in sorted((r.rstrip("/") for r in roots), key=len, reverse=True):
        if location == root or location.startswith(f"{root}/"):
            return root
    return None


def still_registered(record: TrashRecord, live: Liveness) -> bool:
    """Whether the trashed object stands again, by an undrop or a register since its drop.

    A name is free once its object is dropped, so a live object of the same name may be another one. A table is therefore
    matched by its location, and a namespace by its uuid (a live row without a uuid counts as the same namespace). Only a
    table recorded without a location is matched by name.
    """
    obj_id, location = record.id, record.location
    if record.kind == "namespace":
        return obj_id in live.ids and live.namespace_uuids.get(obj_id) in (record.uuid, None)
    if not location:
        return obj_id in live.ids
    return any(decoded_path(held) == decoded_path(location) for held in live.locations)


def check(record: TrashRecord, *, roots: set[str], live: Liveness | None) -> str | None:
    """Why this record must not be purged, or `None` when it may be.

    Args:
        record: The trash record.
        roots: The roots this service may delete under.
        live: What is live under them, or `None` when that could not be read, which refuses every record.
    """
    if not record.id:
        return "the record names no object id"
    if live is None:
        return _MANIFEST_UNREADABLE
    if still_registered(record, live):
        return _STILL_REGISTERED
    location = record.location
    if record.kind == "namespace" or not location:
        # No bytes to delete, so no path to check.
        return None
    if not names_a_location(location):
        return f"location {location!r} names no single place once decoded — refusing to delete what its spelling cannot locate"
    root = _root_of(location, roots)
    if root is None:
        return f"location {location!r} is outside the maintained estate ({len(roots)} roots)"
    remainder = (decoded_segments(location) or [])[len(decoded_segments(root) or []) :]
    if not remainder:
        return f"location {location!r} IS a store root — refusing to delete a whole bucket"
    # Every segment, not only the last: `s3://bkt/__manifest/x` is a file inside the namespace index.
    if crossed := sorted(CONTROL_PREFIXES.intersection(remainder)):
        return f"location {location!r} crosses the control prefix(es) {crossed} — refusing to delete the estate's own state"
    if live.resolves_into(location):
        return _LOCATION_LIVE
    return None


# --------------------------------------------------------------------------- #
# The mutations
# --------------------------------------------------------------------------- #


#: What pylance's `dir` namespace writes where it reserves a table's location.
_RESERVATION_MARKER = ".lance-reserved"


class NotADatasetRootError(RuntimeError):
    """A registered location holds files but no Lance dataset, or a location's spelling holds files that are not the table's.

    Nothing was deleted: a recursive delete there would destroy whatever it really is.
    """


def objects_held(location: str, storage_options: StorageOptions) -> int:
    """How many objects lie at `location`, under both the key it is spelled as and the key it decodes to.

    Under the spelled key alone, a table whose name holds a space would count as empty with all its bytes in place.
    """
    return len(objects_at(location, storage_options))


def held_by(finding: OrphanedTrash, *, storage_options: StorageOptions, database: Database) -> int:
    """How many objects the trashed table still holds, at its location and in its data directories.

    The catalog counts the same places before it ends a record. A table on a data base keeps its fragments there after its
    root is empty.

    Raises:
        OSError: The store refused a listing or could not be reached.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    directories = directories_to_end(database, finding.location, uuid=finding.uuid)
    held = objects_held(finding.location, storage_options)
    return held + sum(len(list_under(directory_uri(directory), storage_options)) for directory in directories)


def _store_path(place: str) -> str:
    """`place` as the store writes the paths under it: `bucket/key` on S3, the absolute path on a local root."""
    return place.removeprefix(f"{store_of(place)}://")


def _require_the_tables_own(location: str, path: str, held: list[StoredObject], *, laid_out: bool) -> None:
    """Refuse a `path` that holds files that are not the table's (`are_the_tables_own`).

    An empty path passes, so a purge that stopped after its delete can be finished.
    """
    prefix = f"{_store_path(path).rstrip('/')}/"
    if held and not are_the_tables_own((stored.path.removeprefix(prefix) for stored in held), laid_out=laid_out):
        raise NotADatasetRootError(
            f"refusing to delete {location}: it holds {len(held)} file(s) but no {VERSIONS_DIR}/ marker, "
            f"so it is not a Lance dataset — a recursive delete here would destroy whatever it really is"
        )


def _require_only_the_marker(location: str, spelled: str, stray: list[StoredObject]) -> None:
    """Refuse when the key the location is spelled as holds anything but the reservation marker."""
    marker = f"{_store_path(spelled).rstrip('/')}/{_RESERVATION_MARKER}"
    foreign = sorted(stored.path for stored in stray if stored.path != marker)
    if foreign:
        raise NotADatasetRootError(
            f"refusing to delete {location}: as spelled it names {spelled}, which holds {len(foreign)} object(s) beside the "
            f"table's reservation marker ({', '.join(foreign[:3])}) — they are not this table's, so neither path is deleted"
        )


def _versions_last(path: str, objects: list[StoredObject]) -> list[str]:
    """The objects' store paths, `_versions/` last, so a delete that stops part-way leaves what still reads as a dataset."""
    versions = f"{_store_path(path).rstrip('/')}/{VERSIONS_DIR}/"
    return sorted((stored.path for stored in objects), key=lambda stored_path: stored_path.startswith(versions))


def delete_location(location: str, storage_options: StorageOptions, *, laid_out: bool = False) -> tuple[int, int]:
    """Delete the table's files at `location`, `_versions/` last, and return how many bytes and files went.

    Both the key the location decodes to and the key it is spelled as are judged before either is touched, so a refusal
    deletes nothing. A location already empty is a success of zero bytes. `laid_out` says the catalog chose the directory,
    as the table's row holds it.

    Objects are deleted by key. pyarrow's directory delete writes a marker object at the parent (pyarrow 25.0.0), which the
    session vended for this record may not do.

    Raises:
        NotADatasetRootError: The location holds something other than this table.
        OSError: The store refused a listing or a delete; some files may be gone.
    """
    dataset, spelled = spellings(location)
    held = list_under(dataset, storage_options)
    stray = list_under(spelled, storage_options) if spelled != dataset else []
    _require_the_tables_own(location, dataset, held, laid_out=laid_out)
    _require_only_the_marker(location, spelled, stray)
    objects = [*held, *stray]
    delete_objects(location, storage_options, _versions_last(dataset, objects))
    if store_of(location) == "file":
        _remove_emptied_directories(location, storage_options, dataset, spelled)
    return sum(stored.size for stored in objects), len(objects)


def _remove_emptied_directories(location: str, storage_options: StorageOptions, *places: str) -> None:
    """Remove the directories a local root keeps after its files are gone. An object store has none."""
    fs, _ = fs_and_base(location, storage_options)
    for place in dict.fromkeys(places):
        with suppress(FileNotFoundError):
            fs.delete_dir(place)


#: Never the drop actions: a reader would take the purge for a person's deletion.
_PURGE_ACTION: Final[frozendict[str, ControlAction]] = frozendict({"table": "table_purged", "namespace": "namespace_purged"})


async def _refuse(out: TrashPurgeReport, record: TrashRecord, *, reason: str, settings: MaintenanceCatalogDoor) -> None:
    """Report a refusal and have the catalog count it on the record, which moves the record back in the purge's order.

    When the catalog does not take the note, the refusal is still reported, with `attempts` unknown.
    """
    kind, obj_id, uuid = record.kind, record.id, record.uuid
    attempts: int | None = None
    try:
        attempts = await run_in_threadpool(partial(note_trash_refusal, kind, uuid, settings, reason=reason))
    except (MaintenanceDenied, TableNotGoverned, VendUndecided) as exc:
        log.warning("trash_refusal_not_recorded", extra={"kind": kind, "id": obj_id, "error": f"{type(exc).__name__}: {exc}"})
    out.refused.append(RefusedRecord(kind=kind, id=obj_id, uuid=uuid, reason=reason, attempts=attempts))


def refusal_log_entry(record: RefusedRecord) -> dict[str, object]:
    """One refusal as the result line logs it. A dry run notes no refusal, so its `attempts` is `None`."""
    return {"id": f"{record.kind}:{record.id}", "reason": record.reason, "attempts": record.attempts}


class _Reclaim(BaseModel):
    """What one record's delete needs beside the record: the session vended for it and the database."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    session: StorageOptions
    database: SkipValidation[Database]


async def _delete_bytes_or_refuse(out: TrashPurgeReport, record: TrashRecord, reclaim: _Reclaim, *, settings: MaintenanceCatalogDoor) -> tuple[int, int] | None:
    """Delete the record's bytes and return how many bytes and files went, or refuse the record and return `None`."""
    location, obj_id = record.location, record.id
    try:
        return await run_in_threadpool(partial(_delete_guarded, record, reclaim.session, database=reclaim.database))
    except NotADatasetRootError as exc:
        await _refuse(out, record, reason=str(exc), settings=settings)
        log.warning("trash_purge_refused_not_a_dataset", extra={"kind": record.kind, "id": obj_id, "location": location})
    except OSError as exc:
        reason = f"deleting {location!r} failed ({type(exc).__name__}: {exc}) — the record survives and the next pass retries"
        await _refuse(out, record, reason=reason, settings=settings)
        log.error("trash_purge_delete_failed", extra={"kind": record.kind, "id": obj_id, "location": location, "error": str(exc)})
    return None


async def _recovered_since_the_snapshot(
    record: TrashRecord, out: TrashPurgeReport, *, roots: set[str], recheck_live: Callable[[], Liveness | None], settings: MaintenanceCatalogDoor
) -> bool:
    """Read what is live again, just before the first delete, and refuse the record if its object now stands.

    The run's own snapshot is older than its first delete, and an undrop registers its table before it clears the trash
    record. Without this read, such a table would lose its bytes.
    """
    reason = check(record, roots=roots, live=await run_in_threadpool(recheck_live))
    if reason is None:
        return False
    await _refuse(out, record, reason=reason, settings=settings)
    log.warning("trash_purge_refused_on_recheck", extra={"kind": record.kind, "id": record.id, "reason": reason})
    return True


def _purged_uuids(record: TrashRecord) -> ControlUuids:
    """The uuids of the object and its namespace as the record kept them; the namespace's name may be another's by now."""
    namespace_uuid = record.namespace_uuid
    return ControlUuids(object_uuid=record.uuid, namespace_uuid=namespace_uuid if isinstance(namespace_uuid, str) else None)


async def _asked_of_the_catalog[T](record: TrashRecord, out: TrashPurgeReport, ask: Callable[[], T], *, asked: str) -> T | None:
    """What the catalog answers `ask`, or `None` with its refusal reported.

    The refusal is not noted on the record here: the catalog notes the ones it judged itself.
    """
    try:
        return await run_in_threadpool(ask)
    except (MaintenanceDenied, TableNotGoverned, VendUndecided) as exc:
        out.refused.append(RefusedRecord(kind=record.kind, id=record.id, uuid=record.uuid, reason=str(exc)))
        log.warning("trash_purge_refused_by_the_catalog", extra={"kind": record.kind, "id": record.id, "asked": asked, "reason": str(exc)})
        return None


async def _preview_one(record: TrashRecord, out: TrashPurgeReport, *, roots: set[str], live: Liveness | None) -> None:
    """Plan one record, or report why the purge would refuse it. It writes nothing, not even a refusal's note.

    A planned record may still be refused by the real purge: the catalog's judgement and the delete are not tried.
    """
    kind, obj_id, location = record.kind, record.id, record.location
    if (reason := check(record, roots=roots, live=live)) is not None:
        out.refused.append(RefusedRecord(kind=kind, id=obj_id, uuid=record.uuid, reason=reason))
        log.warning("trash_purge_refused", extra={"kind": kind, "id": obj_id, "reason": reason})
        return
    out.would_purge.append(PlannedRecord(kind=kind, id=obj_id, location=location, expires_at=record.expires_at))
    log.info("trash_purge_planned", extra={"kind": kind, "id": obj_id, "location": location})


class _PurgeRun(BaseModel):
    """What every record of one run shares, read before the first."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    settings: MaintenanceSettings
    #: Maintenance's own session, for reads only. A record's bytes go under the session vended for it.
    own: StorageOptions
    roots: set[str]
    #: The roots whose manifests are read again before a delete; `None` reads all of `roots`.
    read: set[str] | None = None
    #: `None` when a manifest could not be read, which refuses every record.
    live: Liveness | None
    control: ControlEmitter
    database: SkipValidation[Database]


async def _purge_or_refuse(record: TrashRecord, out: TrashPurgeReport, *, run: _PurgeRun) -> None:
    """Purge one record, reporting any failure as its refusal, so one record's failure never stops the others.

    The failure is not noted on the record: the note is another call to the catalog, which could fail too.
    """
    try:
        await _purge_one(record, out, run=run)
    except Exception as exc:
        reason = f"the purge failed ({type(exc).__name__}: {exc}) — the record survives and the next pass retries"
        out.refused.append(RefusedRecord(kind=record.kind, id=record.id, uuid=record.uuid, reason=reason))
        log.exception("trash_purge_failed", extra={"kind": record.kind, "id": record.id})


async def _purge_one(
    record: TrashRecord,
    out: TrashPurgeReport,
    *,
    run: _PurgeRun,
) -> None:
    """Delete one record's bytes, then have the catalog end the record and owe the purge's event with it.

    A refusal at any step is reported in `out` and ends the record's turn. An unexpected failure raises.
    """
    settings = run.settings
    kind, obj_id, location = record.kind, record.id, record.location
    uuid = record.uuid
    if (reason := check(record, roots=run.roots, live=run.live)) is not None:
        await _refuse(out, record, reason=reason, settings=settings)
        log.warning("trash_purge_refused", extra={"kind": kind, "id": obj_id, "reason": reason})
        return
    read = run.roots if run.read is None else run.read
    if await _recovered_since_the_snapshot(record, out, roots=run.roots, recheck_live=partial(liveness_across, read, run.own), settings=settings):
        return
    deleted = (0, 0)
    if kind == "table" and location:
        # The catalog vends no session while a registered clone still reads through the table.
        if (session := await _asked_of_the_catalog(record, out, partial(reclaim_options_for, kind, uuid, settings), asked="reclaim session")) is None:
            return
        reclaim = _Reclaim(session=session, database=run.database)
        reclaimed = await _delete_bytes_or_refuse(out, record, reclaim, settings=settings)
        if reclaimed is None:
            return
        deleted = reclaimed
    deleted_bytes, deleted_files = deleted
    event = run.control.signed(purged_event(record, bytes_deleted=deleted_bytes))
    ending = partial(end_trash, kind, uuid, settings, event=event)
    if (ended := await _asked_of_the_catalog(record, out, ending, asked="end")) is None:
        return
    revoked = ended.tuples_revoked
    out.purged.append(
        PurgedRecord(
            kind=kind,
            id=obj_id,
            location=location,
            expires_at=record.expires_at,
            bytes_deleted=deleted_bytes,
            files_deleted=deleted_files,
            tuples_revoked=revoked,
        )
    )
    log.warning(
        "trash_purged",
        extra={"kind": kind, "id": obj_id, "location": location, "bytes": deleted_bytes, "files": deleted_files, "tuples_revoked": revoked},
    )


def purged_event(record: TrashRecord, *, bytes_deleted: int) -> CatalogControlEvent:
    """The event telling that the object of `record` is gone for good, unsigned."""
    uuids = _purged_uuids(record)
    object_type: ControlObjectType = "namespace" if record.kind == "namespace" else "table"
    return CatalogControlEvent(
        action=_PURGE_ACTION[record.kind],
        object_type=object_type,
        object_id=f"{record.kind}:{record.uuid}",
        object_name=record.id,
        object_uuid=uuids.object_uuid,
        namespace_uuid=uuids.namespace_uuid,
        actor=ACTOR,
        extra={"expires_at": record.expires_at, "bytes_deleted": bytes_deleted},
    )


async def purge_expired_trash(
    settings: MaintenanceSettings,
    *,
    report: ReconcileReport,
    database: Database,
    control: ControlEmitter | None = None,
    data_roots: set[str] | None = None,
) -> TrashPurgeReport:
    """Purge the released trash records, at most `MAINTENANCE_TRASH_PURGE_MAX_PER_TICK` of them. Never raises.

    `MAINTENANCE_TRASH_PURGE_DRY_RUN` wins over an enabled purge: records are then planned and none is touched.

    Args:
        settings: The service's settings.
        report: The drift report of this same scan. An older one certifies an estate that has changed since.
        database: The catalog's database.
        control: Where each purge is announced.
        data_roots: The roots to purge under, for a test on a local root. By default the maintained ones.
    """
    control = control or NoopControlEmitter()
    dry_run = settings.trash_purge_dry_run
    out = TrashPurgeReport(
        enabled=settings.trash_purge_enabled,
        dry_run=dry_run,
        skipped_categories=[s.category for s in report.skipped],
    )

    if not (settings.trash_purge_enabled or dry_run):
        out.reason = _PURGE_OFF
        return out
    if (blocker := report_is_clean(report)) is not None:
        out.reason = blocker
        log.warning("trash_purge_blocked", extra={"reason": blocker})
        return out
    try:
        # Everything the run shares is read here, so an outage stops it before the first record.
        storage_options = settings.storage_options()
        roots = data_roots if data_roots is not None else await run_in_threadpool(maintained_roots, settings, database)
        due, due_in_all = await run_in_threadpool(partial(due_records, database, limit=settings.trash_purge_max_per_tick))
        live = await run_in_threadpool(liveness_across, roots, storage_options) if due else Liveness()
    except Exception as exc:  # noqa: BLE001 — an unread session, registry or trash listing stops the purge, not the scan
        out.reason = f"the maintained estate or the trash listing could not be read ({type(exc).__name__}: {exc}) — refusing to purge on a partial map"
        log.error("trash_purge_blocked", extra={"reason": out.reason})
        return out

    out.ran = True
    out.due = max(due_in_all, len(due))
    out.capped = out.due - len(due)

    run = _PurgeRun(settings=settings, own=storage_options, roots=roots, live=live, control=control, database=database)
    for record in due:
        if dry_run:
            await _preview_one(record, out, roots=roots, live=live)
            continue
        await _purge_or_refuse(record, out, run=run)

    _record_metrics(out)
    log.info(
        "trash_purge",
        extra={
            "due": out.due,
            "dry_run": out.dry_run,
            "purged": len(out.purged),
            "would_purge": len(out.would_purge),
            "refused": len(out.refused),
            "capped": out.capped,
            "bytes_reclaimed": sum(p.bytes_deleted for p in out.purged),
            "skipped_categories": out.skipped_categories,
        },
    )
    return out


async def purge_record(record: TrashRecord, settings: MaintenanceSettings, *, database: Database, control: ControlEmitter) -> TrashPurgeReport:
    """Purge one released record: what a destroying drop left. Never raises.

    It needs neither the purge's opt-in nor a clean drift report, since the caller of the drop asked for the bytes to go.
    Every refusal of `check` still holds. Whether the table stands again is read from the one root its location is under.
    """
    out = TrashPurgeReport(enabled=True)
    try:
        own = settings.storage_options()
        roots = await run_in_threadpool(maintained_roots, settings, database)
        root = _root_of(record.location or "", roots)
        # Under no maintained root nothing is read, and `check` refuses the location.
        read = {root} if root is not None else set()
        live = await run_in_threadpool(liveness_across, read, own)
    except Exception as exc:
        out.reason = f"the maintained estate could not be read ({type(exc).__name__}: {exc}) — refusing to purge on a partial map"
        log.exception("trash_purge_blocked", extra={"reason": out.reason, "uuid": record.uuid})
        return out
    out.ran = True
    out.due = 1
    run = _PurgeRun(settings=settings, own=own, roots=roots, read=read, live=live, control=control, database=database)
    await _purge_or_refuse(record, out, run=run)
    _record_metrics(out)
    return out


def _record_metrics(out: TrashPurgeReport) -> None:
    """Count the run's records by kind, zeros included."""
    purged: dict[str, int] = {}
    refused: dict[str, int] = {}
    planned: dict[str, int] = {}
    for entry in out.purged:
        purged[entry.kind] = purged.get(entry.kind, 0) + 1
    for refusal in out.refused:
        refused[refusal.kind] = refused.get(refusal.kind, 0) + 1
    for plan in out.would_purge:
        planned[plan.kind] = planned.get(plan.kind, 0) + 1
    record_trash_purge(
        purged_by_kind=purged,
        refused_by_kind=refused,
        bytes_reclaimed=sum(p.bytes_deleted for p in out.purged),
        planned_by_kind=planned,
        dry_run=out.dry_run,
    )


def _judged_data_directories(location: str, *, database: Database, uuid: str) -> list[RecordedBase]:
    """The data directories that end with the table `uuid`. Any other at the location is left, as another table's.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return directories_to_end(database, location, uuid=uuid)


def _delete_guarded(record: TrashRecord, storage_options: StorageOptions, *, database: Database) -> tuple[int, int]:
    """Delete the table's root and then its data directories, and return how many bytes and files went.

    The directories are read before the root is touched, so a failure to read them deletes nothing. They go last: when one
    fails, the record still names them, and the next purge finds the root empty and finishes them.
    """
    directories = _judged_data_directories(record.location, database=database, uuid=record.uuid)
    root_bytes, root_files = delete_location(record.location, storage_options, laid_out=record.catalog_laid_out)
    deleted = delete_directories(directories, storage_options)
    return root_bytes + deleted.bytes, root_files + deleted.files
