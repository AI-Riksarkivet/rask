"""The expired-trash purge (#79) — the ONLY module in this service that reclaims a dropped object.

Everything mutating for reclamation lives here so that :mod:`maintenance.services.reconcile` stays
report-only and its AST gate (``tests/unit/test_reconcile_report.py``) stays green. The split is the
design, not a filing convention: the report is what earns the delete permission, and a reporter that can
delete cannot be trusted to have earned it.

**Trash purge first, orphan reclaim later — deliberately.** A trash record names ONE path that the
catalog itself recorded at drop time, so the delete is bounded and its target is a fact. The orphan half
is prefix subtraction: "list the bucket, subtract what a live manifest references", a rule with five
documented false-positive classes (branches, multi-base clones, MemWAL shards, data overlays, blob
sidecars) whose first live run called 29 MB of real page images reclaimable. That half stays REPORT-ONLY.

What the purge does per record, in this order, each step idempotent so a crash mid-record re-runs the
whole record cleanly on the next tick ([[XC-084]]: maintenance holds no write of its own on the store and no client that
writes grants, so every write is one the catalog makes or vends for this record alone):

1. **delete the recorded table's bytes**, under the session the catalog vends for this record once its own reads find it
   past its deadline, at a place whose claim records the record's uuid and no live table holds. By key, under the key
   its location decodes to and the reservation marker under its spelling (:func:`lakehouse.table_paths.spellings`), and
   in the table's own data directories. The listings that sum the reclaimed bytes double as the existence probes; an
   already-absent path is idempotent success. A namespace and a declared-only table name no bytes and skip this.
2. **have the catalog end the record** (``DELETE /management/v1/trash/{kind}/{uuid}``): it revokes the grants the object
   still holds, ends the records it keeps under its uuid, a table's claim and base record, and the trash record last,
   once its own listing finds the place empty. Any failure before it leaves the record and the next tick retries.
3. **announce it** on the control stream (best-effort).

Four refusals stand in front of all of that, in order, and each exists because of a specific way this
could destroy live data:

* **STILL REGISTERED.** The catalog's undrop registers and THEN clears the record
  (``tables.py`` / ``namespaces.py``); a crash in between — or a manual ``register_table`` at the same
  location — leaves a LIVE table with a stale trash record. Purging that record deletes a live table's
  bytes. The same holds when ANOTHER id resolves to the location (a rename or a register attached the
  bytes under a new id, [[LH-204]]), so the id and the location are checked against ``__manifest`` (the
  spec's own object index, which is the only place a namespace exists at all) TWICE: once against the tick's shared snapshot, as a cheap filter
  over every due record, and again in :func:`_purge_one` at the last instant before the first mutation.
  The second read is the one that closes the undrop window — a snapshot taken before the loop cannot
  see a registration that lands during it, and undrop re-registers BEFORE clearing the record, which is
  exactly that window. Either read failing refuses EVERY record rather than degrading to "purge
  anyway".
* **namespace / empty location.** A ``kind="namespace"`` record (#96) and a declared-only table both
  carry ``location=""`` — there are no bytes, so the path checks do not apply and the catalog ends the record
  without a delete.
* **outside the maintained estate.** A record's ``location`` is DATA; nothing constrains it. It must
  resolve under a bucket this service maintains (the configured sweep buckets plus every registered,
  non-deactivated warehouse) or it is refused. A deactivated warehouse is outside that set on purpose:
  quarantine means nobody touches those bytes, least of all a reclaimer.
* **a store root or a control prefix.** ``s3://bkt`` as a location would ``delete_dir`` a whole bucket;
  a path through ``_trash``/``_policies``/``_bases``/``__manifest`` would delete the estate's own registries.

And one gate stands in front of the whole pass: :func:`report_is_clean`. The purge consumes the drift
report from the SAME tick, and reclaims nothing unless that report found no drift, could check every
category it did not deliberately skip, and completed every scan it started.

**Not proven against real object storage yet.** The suite below drives a real local-filesystem control
root and real Lance datasets through the real backend, which is what makes the refusal ladder honest —
but #80 (maintenance vs a live RustFS estate) is still open, so "tests green" is not "reclamation
witnessed". The flag ships OFF.
"""

import logging
from collections.abc import Callable, Sequence
from contextlib import suppress
from functools import partial
from typing import Any, Final

import pyarrow.fs as pafs
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import Database
from lakehouse.events.control_emit import ControlEmitter, NoopControlEmitter, emit_control
from lakehouse.events.control_events import ControlAction, ControlObjectType, ControlUuids
from lakehouse.lancekit.base_refs import decoded_path, decoded_segments, location_within, names_a_location, store_of
from lakehouse.lancekit.filters import lance_filter
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.lancekit.manifest_ids import catalog_id, manifest_object_id
from lakehouse.records import trash, warehouse_records
from lakehouse.records.base_registry import BaseRegistry, RecordedBase, UnreadableBaseRecordError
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

#: The principal recorded on every revoke and every control event. Not a user: nobody asked for this
#: delete at the moment it happens — the grace period expiring did. An audit row naming the dropper
#: would be a lie about who acted.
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
    """One expired trash record whose bytes and grants are now gone."""

    kind: str
    id: str
    #: The path that was deleted — ``""`` for a namespace record, which owns no bytes.
    location: str
    expires_at: str
    bytes_deleted: int = 0
    files_deleted: int = 0
    tuples_revoked: int = 0


class RefusedRecord(Refused):
    """One expired trash record the purge declined to act on, and WHY.

    A refusal is a finding, not an error: the common cases (still registered, outside the maintained
    estate) are precisely the states where deleting would have destroyed something live.
    """

    #: How many ticks have now refused this record, INCLUDING this one — persisted on the trash record
    #: itself, so the count survives a tick. Without it a record refused by every daily scan for thirty
    #: days is indistinguishable from one refused once, and a permanent exclusion — the state that
    #: actually needs a human — reads as a transient one. ``None`` when the annotation could not be
    #: written (the record was cleared concurrently, or the conditional write lost its race); the
    #: refusal itself is still reported, because the bookkeeping is the less important half.
    attempts: int | None = None


class PlannedRecord(BaseModel):
    """One record a DRY RUN would have reclaimed — the plan, not the deed.

    Deliberately NOT a ``PurgedRecord`` with zeroed counters: ``bytes_deleted=0`` on a plan reads as
    "there was nothing there", which is the one thing an operator inspecting a reclamation must not be
    told by accident. The byte counts are genuinely unknown until the delete walks the prefix.
    """

    kind: str
    id: str
    location: str
    expires_at: str


class TrashPurgeReport(BaseModel):
    """One tick's reclamation, machine-readable and honest about what it did NOT do.

    ``ran`` distinguishes "the purge executed and found nothing due" from "the purge never got past its
    gates" — the same distinction the drift report keeps between a zero count and an absent category.
    ``due`` is only meaningful when ``ran`` is true or the gate blocked after the listing: with the flag
    off nothing is listed at all, and ``reason`` says so.
    """

    enabled: bool = False
    ran: bool = False
    #: Why the purge did not run, when it did not. ``None`` on a run.
    reason: str | None = None
    due: int = 0
    #: True when this pass PREVIEWED rather than reclaimed. ``purged`` is then empty by construction and
    #: ``would_purge`` carries the plan — the two are never both populated, so a reader cannot mistake a
    #: preview for a reclamation.
    dry_run: bool = False
    purged: list[PurgedRecord] = Field(default_factory=list)
    #: What a real purge would have reclaimed on this tick. Populated only on a dry run.
    would_purge: list[PlannedRecord] = Field(default_factory=list)
    refused: list[RefusedRecord] = Field(default_factory=list)
    #: Records past the per-tick cap. REPORTED, never silently dropped — the next tick takes them.
    capped: int = 0
    #: Drift categories the report deliberately skipped. They do NOT block the purge (a skip is a rule that does not
    #: apply), but they are copied here so a purge can never read as "the whole estate was verified".
    skipped_categories: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Selection + the gate
# --------------------------------------------------------------------------- #


def due_records(database: Database, *, limit: int) -> tuple[list[TrashRecord], int]:
    """The ``limit`` released objects the purge takes first, and how many are due in all: the least refused first and,
    among those, the longest due, ordered by the database (`lakehouse.records.trash.due_for_purge`).

    Released, since the catalog vends an object's bytes session and ends it only then (``catalog.services.trash_reclaim``):
    the release tells each person who loses access. The reconcile tick releases before it purges, so an object is purged
    on the tick that releases it.

    The cap is applied BEFORE the refusal checks run, so an order by age alone would let a permanently refused object
    hold the same slot on every tick and the queue behind it never move (measured 2026-09-20: 18 of a 25 cap). The
    catalog counts each refusal on the object's row, which is what the order reads.
    """

    async def read(session: AsyncSession) -> tuple[list[TrashRecord], int]:
        return await trash.due_for_purge(session, limit=limit), await trash.count_due_for_purge(session)

    return database.read_blocking(read)


def report_is_clean(report: ReconcileReport) -> str | None:
    """The gate: ``None`` when this scan's drift report certifies the estate, else the blocking reason.

    CLEAN := no gating finding, no category unavailable, no source incomplete, and storage walked. What each requirement
    protects the purge
    from, which deletes the bytes under ONE trashed location after refusing any location a live table resolves into
    (:func:`resolves_into`) on the roots the warehouse registry names (:func:`maintained_roots`):

    * **No gating finding** (``report.total``). ``orphan_buckets`` says the registry and the store disagree about which
      buckets exist, and the purge's liveness check reads only the roots the registry names:
      a live table under a root no record names, whose location resolves into the trashed one, would be invisible to
      it. ``ghost_projects``, ``ghost_warehouses`` and ``unreferenced_projects`` say authorization and the registries
      disagree, which leaves the registries the purge reads in a state nobody has accounted for. The categories in
      ``NON_GATING_CATEGORIES`` are registration and authorization facts that cannot change which bytes go.
    * **No category unavailable.** A store the report could not read is one whose disagreement it cannot rule out.
    * **No source incomplete.** A registry, the grant census, the bucket listing or a catalog listing read in part, or a
      bucket the storage walk could not list (``storage:<bucket>``, a depth limit, ``catalog:tables`` outside every
      walked bucket, ``registry:warehouses``), is storage or a registry the report did not see whole.
    * **Storage walked.** A run that walks no storage (the hourly audit) lists no bucket, so its report can carry none
      of the walk's notes and says nothing about the buckets the purge's liveness check reads.

    What is inside each live table, its unreferenced files, is no part of the gate: it changes nothing about which
    bytes the purge deletes, which are the trashed location's alone.

    Real findings are reported FIRST, because they are immediately actionable.
    """
    if report.total:
        # THE GATING CATEGORIES ONLY, matching what `report.total` counts. `NON_GATING_CATEGORIES`
        # (`unreachable_namespaces` among them) are excluded from the total because none is a storage fact,
        # and `unreachable_namespaces` HAS NO DOOR — no endpoint moves or removes a stray row. Naming them here
        # pointed an operator at work that cannot be done and would not have unblocked the purge if it
        # could, which is the same failure the total's own exclusion exists to prevent: the categories that
        # DO matter hidden behind ones that never fall. Measured live 2026-09-10, where 13 findings were
        # reported "across" four categories and two of them contributed zero.
        drifting = sorted(name for name, count in report.counts.items() if count and name not in NON_GATING_CATEGORIES)
        return f"the drift report is NOT clean: {report.total} finding(s) across {drifting}"
    if report.unavailable:
        return f"the drift report could not check {sorted(u.category for u in report.unavailable)} — a category nobody looked at is not a clean one"
    if report.incomplete:
        return f"the drift report is INCOMPLETE ({sorted({i.source for i in report.incomplete})}) — a partial scan cannot certify the estate"
    if unwalked := sorted(s.category for s in report.skipped if s.category in WALK_CATEGORIES):
        return f"the drift report walked no storage ({unwalked} skipped): only the daily scan's report can certify the estate"
    return None


# --------------------------------------------------------------------------- #
# The maintained estate + the liveness re-check
# --------------------------------------------------------------------------- #


def maintained_roots(settings: MaintenanceStore, database: Database) -> set[str]:
    """Every root URI whose bytes this service is allowed to reclaim, read from the thread the purge runs on.

    The configured sweep buckets UNION the bucket of every warehouse that stands — the same runtime read
    maintenance does (#81), because a warehouse bucket is created by an API call and a config-time list is
    stale by construction. ``maintainable_buckets`` already drops DEACTIVATED warehouses, and that
    exclusion matters more here than it does for maintenance: deactivate is offboarding step one, and
    destroying a quarantined tenant's dropped tables is not a maintenance decision to make on their
    behalf.

    Raises while the catalog's database does not answer. The caller turns that into a refusal to run — "we could not
    enumerate what we maintain" is exactly the moment a reclaimer should stop rather than proceed on a partial map.
    """
    buckets = set(settings.sweep_buckets)
    buckets |= set(warehouse_records.maintainable_buckets(database.read_blocking(warehouse_records.standing_warehouses)))
    return {f"s3://{bucket}" for bucket in buckets if bucket}


class Liveness(BaseModel):
    """What the estate's ``__manifest`` rows say is live: every object id, every table's location, every namespace's uuid.

    A table's location answers "was this table recovered" and "does any id still resolve to these bytes" ([[LH-204]]):
    a rename or a register can attach a trashed table's bytes under ANOTHER id, while a name is free once its object
    is dropped, so another table of the same name says nothing about this one ([[LH-525]]). A namespace's uuid answers
    for a namespace, and the ids for a table recorded with no location.
    """

    ids: set[str] = Field(default_factory=set)
    #: Absolute table locations, joined onto the root that recorded them.
    locations: set[str] = Field(default_factory=set)
    #: A live namespace's id -> the uuid its row holds: what a purge's control event names its object's namespace by.
    namespace_uuids: dict[str, str] = Field(default_factory=dict)

    def __or__(self, other: Liveness) -> Liveness:
        return Liveness(ids=self.ids | other.ids, locations=self.locations | other.locations, namespace_uuids=self.namespace_uuids | other.namespace_uuids)

    def resolves_into(self, location: str) -> bool:
        """Whether a live table's location equals, contains or sits under ``location``."""
        return any(location_within(live, location) or location_within(location, live) for live in self.locations)


def manifest_rows(root: str, storage_options: StorageOptions) -> list[dict[str, Any]] | None:
    """Every row of ``root``'s ``__manifest`` (``object_id``, ``object_type``, ``location``, ``metadata``), each
    ``object_id`` the catalog id of the name it keys (:func:`lakehouse.lancekit.manifest_ids.catalog_id`), or ``None`` when
    unreadable.

    A root with no ``_versions`` directory is a fresh estate and yields ``[]``: an absent manifest is not an unreadable
    one, and collapsing the two would let a broken manifest read as "nothing is live".
    """
    return _manifest_rows(root, storage_options, where=None)


def manifest_rows_named(root: str, storage_options: StorageOptions, names: Sequence[Sequence[str]]) -> list[dict[str, Any]] | None:
    """The rows of ``root``'s ``__manifest`` that key one of ``names`` (each a name's segments), or ``None`` when
    unreadable (:func:`manifest_rows`).

    Measured on pylance 13.0.0 (2026-11-09): the ``dir`` namespace keeps its ``__manifest`` as one fragment whatever it
    holds (one at 10, 50 and 150 tables) and builds no index on it, so the read costs the same few requests on any estate,
    and the filter keeps the rows decoded to those asked for.

    Raises:
        ValueError: ``names`` is empty, which names no row to read.
    """
    ids = [manifest_object_id(name) for name in names]
    return _manifest_rows(root, storage_options, where=lance_filter(t"object_id IN ({ids})"))


def _manifest_rows(root: str, storage_options: StorageOptions, *, where: str | None) -> list[dict[str, Any]] | None:
    try:
        fs, base = fs_and_base(root, storage_options)
        if fs.get_file_info(f"{base}/{MANIFEST_DIR}/_versions").type != pafs.FileType.Directory:
            return []
        manifest_uri = f"s3://{base}/{MANIFEST_DIR}" if on_s3(root) else f"{base}/{MANIFEST_DIR}"
        dataset = open_dataset(manifest_uri, storage_options=storage_options.in_clear(), session=shared_lance_session())
        rows = dataset.to_table(columns=["object_id", "object_type", "location", "metadata"], filter=where).to_pylist()
    except Exception:  # noqa: BLE001 — ANY failure here must read as unreadable, never as a partial set
        log.warning("trash_purge_manifest_unreadable", extra={"root": root}, exc_info=True)
        return None
    return [{**row, "object_id": catalog_id(str(row["object_id"]))} if row.get("object_id") else row for row in rows]


def table_location(root: str, row: dict[str, Any]) -> str | None:
    """A table row's absolute location, joined onto the root that recorded it; ``None`` for any other row.

    A table row's ``location`` is relative to the root (``lance_docs/ns_catalog/catalog/dir/index.md`` § Manifest Table
    Schema) unless it carries a scheme.
    """
    stored = str(row.get("location") or "").strip()
    if row.get("object_type") != "table" or not stored:
        return None
    return stored if "://" in stored else f"{root.rstrip('/')}/{stored.strip('/')}"


def manifest_liveness(root: str, storage_options: StorageOptions) -> Liveness | None:
    """Every object id ``root``'s ``__manifest`` records — tables AND namespaces — and every table location, or ``None``.

    ``None`` means UNREADABLE, and the caller must treat it as "refuse everything". A missing manifest is
    NOT unreadable: a root with no ``_versions`` directory is a fresh estate and yields an empty answer (the
    same probe-first shape :func:`reconcile._top_level_namespaces` uses, so an absent dataset never rides
    an exception). The difference is load-bearing — collapsing the two would let a broken manifest read
    as "nothing is live" and authorise deleting all of it.

    No ``object_type`` filter on the ids, unlike the reconciler's read: a table record and a namespace
    record are both checked against them, and a namespace is only ever a manifest ROW. A table row's
    ``location`` is relative to the root (``lance_docs/ns_catalog/catalog/dir/index.md`` § Manifest Table
    Schema) unless it carries a scheme.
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
    """The union of every maintained root's liveness, or ``None`` if ANY root was unreadable.

    All-or-nothing on purpose. A ``kind="namespace"`` record carries no root of its own, so its liveness
    question is "is this id registered ANYWHERE in the estate", and a table's bytes can be resolved by a
    table registered under any root — an answer computed from a subset of the roots is not an answer, it
    is a smaller search that finds fewer live objects and therefore deletes more. One unreadable manifest
    poisons the whole tick; the next tick retries.

    Operational consequence, stated rather than discovered: a warehouse whose bucket the registry names
    but this process cannot REACH blocks reclamation estate-wide until it is fixed or the record is
    removed. That is the intended direction — an unreachable part of the estate is a part nobody checked
    — and it is visible: every failing root is logged by name (``trash_purge_manifest_unreadable``) and
    the refusal reason lands on every record. A bucket that merely has no ``__manifest`` yet is NOT this
    case; it lists as absent and contributes nothing.
    """
    live = Liveness()
    for root in sorted(roots):
        found = manifest_liveness(root, storage_options)
        if found is None:
            return None
        live |= found
    return live


def _root_of(location: str, roots: set[str]) -> str | None:
    """The maintained root ``location`` sits under, or ``None``. Longest match wins (nested roots)."""
    for root in sorted((r.rstrip("/") for r in roots), key=len, reverse=True):
        if location == root or location.startswith(f"{root}/"):
            return root
    return None


def still_registered(record: TrashRecord, live: Liveness) -> bool:
    """Whether the object ``record`` keeps stands again: an undrop or a register re-attached it since its drop.

    A table stands when a live table resolves to its location; a namespace when a live namespace of its name keeps its
    uuid, or keeps none; a table recorded with no location when a live object holds its name, since nothing else tells
    it from another.
    """
    obj_id, location = record.id, record.location
    if record.kind == "namespace":
        return obj_id in live.ids and live.namespace_uuids.get(obj_id) in (record.uuid, None)
    if not location:
        return obj_id in live.ids
    return any(decoded_path(held) == decoded_path(location) for held in live.locations)


def check(record: TrashRecord, *, roots: set[str], live: Liveness | None) -> str | None:
    """The refusal ladder — ``None`` to purge this record, else the reason not to. Order matters.

    Liveness is checked FIRST because it is the only refusal that protects data someone still has: the
    others protect the estate from a malformed record, this one protects a table the catalog just
    recovered. Path checks come after, and are skipped entirely for records that name no bytes; the
    last asks whether another id now resolves to the location ([[LH-204]]).

    The path checks judge the place the purge deletes, the location as it decodes ([[LH-319]], :func:`store_paths`), so a
    spelling that names no single place is refused before any of them.

    THE OBJECT IS ITS UUID, NOT ITS NAME ([[LH-525]]): a name is free once its object is dropped, so a live object of
    the same name may be another one entirely, and the purge reclaims the trashed object regardless. A table is still
    registered when a live table resolves to its location, a namespace when a live namespace of its name keeps its uuid.
    Only a table recorded with no location is judged by its name, since nothing else tells it from another.
    """
    if not record.id:
        return "the record names no object id"
    if live is None:
        return _MANIFEST_UNREADABLE
    if still_registered(record, live):
        return _STILL_REGISTERED
    location = record.location
    if record.kind == "namespace" or not location:
        # A namespace is a manifest ROW and a declared-only table never had bytes: nothing to path-check.
        return None
    if not names_a_location(location):
        return f"location {location!r} names no single place once decoded — refusing to delete what its spelling cannot locate"
    root = _root_of(location, roots)
    if root is None:
        # The count, not the list: this reason repeats per refused record on a WARNING line, and
        # rendering ~100 bucket URIs made one tick's line ~36 KB (measured 2026-09-20).
        return f"location {location!r} is outside the maintained estate ({len(roots)} roots)"
    remainder = (decoded_segments(location) or [])[len(decoded_segments(root) or []) :]
    if not remainder:
        return f"location {location!r} IS a store root — refusing to delete a whole bucket"
    # Every segment, not only the last: ``s3://bkt/_bases/x`` names a file inside the base records.
    if crossed := sorted(CONTROL_PREFIXES.intersection(remainder)):
        return f"location {location!r} crosses the control prefix(es) {crossed} — refusing to delete the estate's own registries"
    # After the path checks, which name a malformed record more exactly; a store root holds every live table.
    if live.resolves_into(location):
        return _LOCATION_LIVE
    return None


# --------------------------------------------------------------------------- #
# The mutations
# --------------------------------------------------------------------------- #


#: The Lance table-layout marker — a directory IS a dataset iff it holds this child. The same string
#: `maintenance.services.discovery.discover_datasets` decides discovery by, named here so the purge and
#: the walk cannot drift apart about what a dataset is.
_VERSIONS_MARKER = "_versions"


#: The marker pylance's ``dir`` namespace writes where it reserves a table's location
#: (``lance_docs/ns_catalog/namespace/supported-catalogs/lance-dir.md`` § DeclareTable, step 3).
_RESERVATION_MARKER = ".lance-reserved"


class NotADatasetRootError(RuntimeError):
    """The recorded location does not look like a Lance dataset, or its spelling holds more than the
    table's reservation marker, so a recursive delete of it is not a purge — it is data loss with a
    trash record for an alibi.

    The marker is `_versions/`, which is the SAME one `discover_datasets` uses to decide a directory
    is a dataset — one definition rather than a second opinion. On the happy path a trash record's
    location comes from `describe_table` at drop time and always has it; this guard is for the paths
    where it does not (a corrupted or hand-edited record, a location reused after a rename, a bug
    upstream writing the wrong string), none of which the other refusals in `check` can see.
    """


def objects_held(location: str, storage_options: StorageOptions) -> int:
    """How many objects the table recorded at ``location`` still holds, under both of its spellings
    (:func:`lakehouse.table_paths.spellings`).

    The tombstone sweep's proof that a record's bytes are gone ([[LH-061]]): counted as spelled alone, a table whose
    name holds a space reads as empty while every byte sits under the decoded key ([[LH-319]]).
    """
    return len(objects_at(location, storage_options))


def held_by(finding: OrphanedTrash, *, storage_options: StorageOptions, registry: BaseRegistry, database: Database) -> int:
    """How many objects the trashed table ``finding`` names still holds: the tombstone sweep's proof that its record's
    bytes are gone ([[LH-061]]).

    Counted where the catalog's end door counts them, so a record the tombstone sweep plans is one the door ends: the location in
    both spellings, and each data directory the table's row holds (:func:`lakehouse.records.data_directories
    .directories_to_end`, [[LH-286]]). A table whose fragments sit on a data base keeps them there once its root is
    empty, and a sweep judging the root alone planned the record the door then refused.

    Raises:
        OSError: The store refused, or could not be reached for, a listing.
        UnreadableBaseRecordError: The table's base record exists and cannot be read.
        StorageError: The store refused a read of the base record, or did not answer it.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    directories = directories_to_end(registry, database, finding.location, uuid=finding.uuid)
    held = objects_held(finding.location, storage_options)
    return held + sum(len(list_under(directory_uri(directory), storage_options)) for directory in directories)


def _store_path(place: str) -> str:
    """A listed place as the store paths beneath it are written: ``bucket/key`` on S3, the absolute path on a local root."""
    return place.removeprefix(f"{store_of(place)}://")


def _require_a_dataset(location: str, path: str, held: list[StoredObject]) -> None:
    """Refuse ``path`` when it holds something with no ``_versions/`` beside it: whatever it is, it is no Lance dataset.

    AN EMPTY OR ABSENT PATH PASSES, and that is the contract rather than an oversight: a crash between the delete and the
    record clear re-runs the whole record, and the delete takes ``_versions/`` last (:func:`delete_location`), so a
    half-completed purge leaves a path this still recognises and can finish.
    """
    prefix = f"{_store_path(path).rstrip('/')}/"
    if held and not any(stored.path.removeprefix(prefix).split("/")[0] == _VERSIONS_MARKER for stored in held):
        raise NotADatasetRootError(
            f"refusing to delete {location}: it holds {len(held)} file(s) but no {_VERSIONS_MARKER}/ marker, "
            f"so it is not a Lance dataset — a recursive delete here would destroy whatever it really is"
        )


def _require_only_the_marker(location: str, spelled: str, stray: list[StoredObject]) -> None:
    """Refuse when the location's spelling holds any object but the reservation marker: it is not this table's.

    Every such object is NAMED, a bounded sample with the count, never skipped: a purge that deleted what it could map
    and left the rest in silence would report a clean reclaim over bytes it never looked at.
    """
    marker = f"{_store_path(spelled).rstrip('/')}/{_RESERVATION_MARKER}"
    foreign = sorted(stored.path for stored in stray if stored.path != marker)
    if foreign:
        raise NotADatasetRootError(
            f"refusing to delete {location}: as spelled it names {spelled}, which holds {len(foreign)} object(s) beside the "
            f"table's reservation marker ({', '.join(foreign[:3])}) — they are not this table's, so neither path is deleted"
        )


def _versions_last(path: str, objects: list[StoredObject]) -> list[str]:
    """The store paths of ``objects``, those under ``path``'s ``_versions/`` last, so a delete that stops part-way leaves a
    path :func:`_require_a_dataset` still recognises."""
    versions = f"{_store_path(path).rstrip('/')}/{_VERSIONS_MARKER}/"
    return sorted((stored.path for stored in objects), key=lambda stored_path: stored_path.startswith(versions))


def delete_location(location: str, storage_options: StorageOptions) -> tuple[int, int]:
    """Delete the recorded table's bytes, under both of its spellings (:func:`lakehouse.table_paths.spellings`); return
    ``(bytes_deleted, files_deleted)``.

    Both paths are judged before either is touched, so a refusal deletes nothing: the one the location opens must be a
    Lance dataset (its ``_versions/`` marker, the one ``discover_datasets`` decides a dataset by) or empty, and the one
    it is spelled as may hold the reservation marker and nothing else. The listings that sum the bytes double as the
    existence probes, and an already-empty path deletes nothing (a crash between the delete and the record clear re-runs
    the whole record). Every object goes BY KEY, ``_versions/`` last, as the catalog's destructive drop deletes
    (``catalog.services.tables.destroy._delete_everything_under``): the reclaim session reaches the location alone, and
    pyarrow's directory delete puts the location's parent back as a marker outside it (measured on pyarrow 25.0.0). A
    store's refusal propagates as ``OSError``, so a purge is never reported over bytes that are still there.

    A trashed table a registered clone still reads through is never deleted here: the catalog vends no session to delete
    it with while the clone's tag stands on it (``catalog.services.trash_reclaim.clone_refusal``, ADR 0198 §1).
    """
    dataset, spelled = spellings(location)
    held = list_under(dataset, storage_options)
    stray = list_under(spelled, storage_options) if spelled != dataset else []
    _require_a_dataset(location, dataset, held)
    _require_only_the_marker(location, spelled, stray)
    objects = [*held, *stray]
    delete_objects(location, storage_options, _versions_last(dataset, objects))
    if store_of(location) == "file":
        _remove_emptied_directories(location, storage_options, dataset, spelled)
    return sum(stored.size for stored in objects), len(objects)


def _remove_emptied_directories(location: str, storage_options: StorageOptions, *places: str) -> None:
    """A local root keeps the directories its objects were deleted from, which an object store holds none of: they go too,
    as the catalog's destructive drop removes them (``catalog.services.tables.destroy._delete_everything_under``)."""
    fs, _ = fs_and_base(location, storage_options)
    for place in dict.fromkeys(places):
        with suppress(FileNotFoundError):
            fs.delete_dir(place)


#: A purge's own actions, never the drop actions: "someone decided to remove this" and "the grace period ran out and
#: maintenance collected it" differ in cause, in appealability and in finality (a purge is the last event an object ever
#: emits), and the governance feed a person reads shows the action and the actor, so a reclamation announced as a drop
#: would read as a person's deletion with a service identity in the actor column. The action alone says it was the
#: trash's expiry; ``extra`` carries the deadline and the size.
_PURGE_ACTION: Final[frozendict[str, ControlAction]] = frozendict({"table": "table_purged", "namespace": "namespace_purged"})


async def _refuse(out: TrashPurgeReport, record: TrashRecord, *, reason: str, settings: MaintenanceCatalogDoor) -> None:
    """Report a refusal AND have the catalog remember it on the record — the one place both halves happen.

    ONE HELPER RATHER THAN FIVE CALL SITES, because reporting the tick and remembering the history are
    not separable concerns: a refusal arm that appends without persisting produces a record whose
    ``attempts`` undercounts, which is worse than not counting at all — it reads as a transient
    exclusion with authority. Routing every arm through here means a NEW refusal cause cannot opt out
    of the memory by omission.

    The note is the catalog's to write (``POST /management/v1/trash/{kind}/{uuid}/refusals``, [[XC-084]]), and it is
    best-effort: a door that refuses or fails it leaves ``attempts`` unknown and the refusal reported under its own
    cause, rather than the note's failure standing in for it as :func:`_purge_or_refuse` would report it. The report
    carries ``reason`` whole; the note carries what a note takes of it (``credentials.note_trash_refusal``), so a
    reason of any length is counted.
    """
    kind, obj_id, uuid = record.kind, record.id, record.uuid
    attempts: int | None = None
    try:
        attempts = await run_in_threadpool(partial(note_trash_refusal, kind, uuid, settings, reason=reason))
    except (MaintenanceDenied, TableNotGoverned, VendUndecided) as exc:
        log.warning("trash_refusal_not_recorded", extra={"kind": kind, "id": obj_id, "error": f"{type(exc).__name__}: {exc}"})
    out.refused.append(RefusedRecord(kind=kind, id=obj_id, uuid=uuid, reason=reason, attempts=attempts))


def refusal_log_entry(record: RefusedRecord) -> dict[str, object]:
    """One refusal as the result line reports it, attempt count included.

    `attempts` is what the purge's order reads, so a refusal reported without it leaves the operator
    asking the one question the line exists to answer: is this record being demoted, or refused afresh
    every tick? `None` is a DRY RUN answering honestly — a preview notes no refusal so it
    cannot inflate the evidence it exists to show.
    """
    return {"id": f"{record.kind}:{record.id}", "reason": record.reason, "attempts": record.attempts}


class _Reclaim(BaseModel):
    """What one record's delete is signed and judged with: the session the catalog vends for it, maintenance's own session
    that reads the base record, the catalog's database that says which directories the table's row holds, and the uuid
    the record keeps, by which its directories are judged."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    session: StorageOptions
    own: StorageOptions
    # A pool is no pydantic type; what the run was handed is what the rows are read through.
    database: SkipValidation[Database]
    uuid: str


async def _delete_bytes_or_refuse(
    out: TrashPurgeReport, record: TrashRecord, reclaim: _Reclaim, *, settings: MaintenanceCatalogDoor, control_root: str
) -> tuple[int, int] | None:
    """Delete the bytes this record names, its root and its data directories, under its reclaim session, or record a
    refusal and answer ``None``.

    TWO ARMS RATHER THAN ONE, because they say different things to an operator and only one of them means the record
    itself is wrong: ``NotADatasetRootError`` means this record points at something that is not a dataset; an
    ``OSError``, or a base record that could not be read, is transient and the next run simply retries.

    The base record is READ with maintenance's own session (``reclaim.own``, read once for the run), which reads the
    control records and no table's bytes, and which of its data directories are the table's from the table's row; only the deletes are the reclaim
    session's (``reclaim.session``), which reaches the bytes and nothing else. Any other failure is the record's refusal too, made by :func:`_purge_or_refuse`.
    """
    location, obj_id = record.location, record.id
    registry = BaseRegistry(control_root=control_root, storage_options=reclaim.own)
    try:
        return await run_in_threadpool(partial(_delete_guarded, location, reclaim.session, registry=registry, database=reclaim.database, uuid=reclaim.uuid))
    except NotADatasetRootError as exc:
        await _refuse(out, record, reason=str(exc), settings=settings)
        log.warning("trash_purge_refused_not_a_dataset", extra={"kind": record.kind, "id": obj_id, "location": location})
    except (OSError, UnreadableBaseRecordError) as exc:
        reason = f"deleting {location!r} failed ({type(exc).__name__}: {exc}) — the record survives and the next tick retries"
        await _refuse(out, record, reason=reason, settings=settings)
        log.error("trash_purge_delete_failed", extra={"kind": record.kind, "id": obj_id, "location": location, "error": str(exc)})
    return None


async def _recovered_since_the_snapshot(
    record: TrashRecord, out: TrashPurgeReport, *, roots: set[str], recheck_live: Callable[[], Liveness | None], settings: MaintenanceCatalogDoor
) -> bool:
    """Re-read liveness at the last instant before the first mutation. ``True`` when the record was refused.

    THE REASON THE LADDER IN :func:`check` IS NOT SUFFICIENT ON ITS OWN. ``live`` is ONE snapshot,
    taken before the loop and shared by every record, so an undrop landing after it is invisible to
    every record processed later in the same tick — and undrop re-registers BEFORE it clears the
    record, which is precisely that window. Re-reading here shrinks what an undrop must win from "this
    tick" to "this call".

    ONLY RECORDS THAT REACHED A MUTATION PAY FOR IT, which is why the shared snapshot stays: it is the
    cheap filter over every due record and this is the correctness gate over the few that survive it.
    The SAME ladder, so an unreadable manifest refuses here exactly as it does above rather than
    degrading to "purge anyway".

    Pinned by `test_a_table_recovered_after_the_liveness_snapshot_is_still_refused`, which drives the
    window deterministically (re-registering from inside the estate pre-pass, which runs between the
    snapshot and the loop) rather than by timing — and which measured, before this existed, a live
    table losing 867 bytes across 4 files to a purge that answered success.
    """
    reason = check(record, roots=roots, live=await run_in_threadpool(recheck_live))
    if reason is None:
        return False
    await _refuse(out, record, reason=reason, settings=settings)
    log.warning("trash_purge_refused_on_recheck", extra={"kind": record.kind, "id": record.id, "reason": reason})
    return True


def _purged_uuids(record: TrashRecord) -> ControlUuids:
    """The uuids of a trashed object and of its namespace, for the control event its purge announces (ADR 0173 §10).

    Both are on the record, which keeps the uuid it is filed under and its namespace's at the drop: the name that
    namespace held then may be another namespace's now.
    """
    namespace_uuid = record.namespace_uuid
    return ControlUuids(object_uuid=record.uuid, namespace_uuid=namespace_uuid if isinstance(namespace_uuid, str) else None)


async def _asked_of_the_catalog[T](record: TrashRecord, out: TrashPurgeReport, ask: Callable[[], T], *, asked: str) -> T | None:
    """What the catalog answers ``ask`` for this record, or ``None`` with its refusal reported ([[XC-084]]).

    A refusal the catalog judged (409) it has noted on the record itself, so a record refused tick after tick sorts
    behind the ones that move; a 403 or an undecided door is reported here and remembered nowhere, since the catalog
    decided nothing it could note.
    """
    try:
        return await run_in_threadpool(ask)
    except (MaintenanceDenied, TableNotGoverned, VendUndecided) as exc:
        out.refused.append(RefusedRecord(kind=record.kind, id=record.id, uuid=record.uuid, reason=str(exc)))
        log.warning("trash_purge_refused_by_the_catalog", extra={"kind": record.kind, "id": record.id, "asked": asked, "reason": str(exc)})
        return None


async def _preview_one(record: TrashRecord, out: TrashPurgeReport, *, roots: set[str], live: Liveness | None) -> None:
    """Plan ONE record, or report why the purge would refuse it; writes nothing and asks for no session.

    The cut is placed after the REFUSAL CHECK deliberately: everything above it is a read, everything after it mutates,
    and the check is precisely the part an operator needs previewed — a plan that omitted the refusals would promise
    reclamation the real pass declines to perform. Its refusals are reported and never noted on the record: noting is a
    write onto the very records an operator is inspecting.
    """
    kind, obj_id, location = record.kind, record.id, record.location
    if (reason := check(record, roots=roots, live=live)) is not None:
        out.refused.append(RefusedRecord(kind=kind, id=obj_id, uuid=record.uuid, reason=reason))
        log.warning("trash_purge_refused", extra={"kind": kind, "id": obj_id, "reason": reason})
        return
    # PAST EVERY REFUSAL THIS PASS CAN EVALUATE WITHOUT MUTATING. `would_purge` remains an UPPER BOUND: the catalog's own
    # judgement, a non-dataset location and a failing delete can each still refuse a planned record, and none of them
    # can be evaluated without asking for or performing the act it guards.
    out.would_purge.append(PlannedRecord(kind=kind, id=obj_id, location=location, expires_at=record.expires_at))
    log.info("trash_purge_planned", extra={"kind": kind, "id": obj_id, "location": location})


class _PurgeRun(BaseModel):
    """What every record's purge in one run shares: read once, before the first record, in the run's guarded preamble."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    settings: MaintenanceSettings
    #: Maintenance's own session, which lists the estate and reads its history and the control records; a record's bytes
    #: go under the session the catalog vends for it.
    own: StorageOptions
    control_root: str
    roots: set[str]
    #: The roots whose manifests tell whether a record's object stands again, where they are fewer than ``roots``: one
    #: record's own root, for a purge of that record alone.
    read: set[str] | None = None
    #: The run's liveness snapshot: ``None`` when a manifest could not be read, which refuses every record.
    live: Liveness | None
    control: ControlEmitter
    database: SkipValidation[Database]


async def _purge_or_refuse(record: TrashRecord, out: TrashPurgeReport, *, run: _PurgeRun) -> None:
    """Purge ONE record, and make any failure it raises that record's refusal naming its cause: the batch holds "never
    raises" by construction, each record's failure reported beside the others' successes, so a record whose purge fails
    after an earlier record's bytes went leaves the later records purged and the run's counters and result line written.

    The refusal is reported and not noted on the record: noting it asks the catalog again, and a handler that can fail
    the way it handles is no handler. Its count stays unknown (``attempts`` ``None``), as a refusal the catalog failed to
    note does.
    """
    try:
        await _purge_one(record, out, run=run)
    except Exception as exc:  # noqa: BLE001 — one record's failure, whatever it is, is that record's refusal
        reason = f"the purge failed ({type(exc).__name__}: {exc}) — the record survives and the next tick retries"
        out.refused.append(RefusedRecord(kind=record.kind, id=record.id, uuid=record.uuid, reason=reason))
        log.exception("trash_purge_failed", extra={"kind": record.kind, "id": record.id})


async def _purge_one(
    record: TrashRecord,
    out: TrashPurgeReport,
    *,
    run: _PurgeRun,
) -> None:
    """Delete → end → announce, for ONE record. Each refusal it judges is reported here; a failure it does not expect
    raises, and :func:`_purge_or_refuse` makes it the record's refusal.

    NOTHING HERE IS SIGNED BY MAINTENANCE'S OWN SESSION ([[XC-084]]): a table's bytes go under the session the catalog
    vends for this record, and the record, what it keeps and its grants are the catalog's to end once its own listing
    finds the place empty.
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
        if (session := await _asked_of_the_catalog(record, out, partial(reclaim_options_for, kind, uuid, settings), asked="reclaim session")) is None:
            return
        reclaim = _Reclaim(session=session, own=run.own, database=run.database, uuid=uuid)
        reclaimed = await _delete_bytes_or_refuse(out, record, reclaim, settings=settings, control_root=run.control_root)
        if reclaimed is None:
            return
        deleted = reclaimed
    if (revoked := await _asked_of_the_catalog(record, out, partial(end_trash, kind, uuid, settings), asked="end")) is None:
        return
    deleted_bytes, deleted_files = deleted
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
    uuids = _purged_uuids(record)
    object_type: ControlObjectType = "namespace" if kind == "namespace" else "table"
    await emit_control(
        run.control,
        action=_PURGE_ACTION[kind],
        object_type=object_type,
        object_id=f"{kind}:{uuid}",
        object_name=obj_id,
        object_uuid=uuids.object_uuid,
        namespace_uuid=uuids.namespace_uuid,
        actor=ACTOR,
        extra={
            "expires_at": record.expires_at,
            "bytes_deleted": deleted_bytes,
            "tuples_revoked": revoked,
        },
    )


async def purge_expired_trash(
    settings: MaintenanceSettings,
    *,
    report: ReconcileReport,
    database: Database,
    control: ControlEmitter | None = None,
    control_root: str | None = None,
    data_roots: set[str] | None = None,
) -> TrashPurgeReport:
    """Reclaim every expired trash record this tick is allowed to reclaim.

    ``report`` MUST be the report THIS tick produced — the gate is "the drift report ran clean", and a
    stale report certifies a state that no longer exists. ``data_roots`` overrides the registry-derived
    maintained estate (tests drive a ``file://`` root; production never passes it).

    Never raises: every failure lands in the returned report, because a reclamation pass that 500s tells
    an operator nothing about which records it got to first.
    """
    control = control or NoopControlEmitter()
    # DRY RUN WINS WHENEVER IT IS SET, including over an enabled purge: it subtracts every MUTATION.
    # Wired the other way, a deployment that means to reclaim and silently previews forever would be
    # indistinguishable from a healthy one — so the counters carry a `dry_run` dimension rather than
    # leaving that state to be inferred. Note it does NOT subtract WORK: with reclamation off this
    # turns a zero-I/O early return into the full listing plus the estate-wide pre-pass below.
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
    resolved_control_root = control_root or settings.resolved_control_root
    try:
        # The run's own session is read here, once: a credential outage stops the run before any record is touched,
        # with its reason, as an unreadable registry does, rather than between two records.
        storage_options = settings.storage_options()
        roots = data_roots if data_roots is not None else await run_in_threadpool(maintained_roots, settings, database)
        due, due_in_all = await run_in_threadpool(partial(due_records, database, limit=settings.trash_purge_max_per_tick))
        # One manifest read per root per tick, shared by every record — and `None` (unreadable) refuses all
        # of them rather than letting a broken index read as "nothing is live".
        live = await run_in_threadpool(liveness_across, roots, storage_options) if due else Liveness()
    except Exception as exc:  # noqa: BLE001 — an unreadable session, registry or trash prefix stops the purge, it does not fail the tick
        out.reason = f"the maintained estate or the trash listing could not be read ({type(exc).__name__}: {exc}) — refusing to purge on a partial map"
        log.error("trash_purge_blocked", extra={"reason": out.reason})
        return out

    out.ran = True
    out.due = max(due_in_all, len(due))
    out.capped = out.due - len(due)

    run = _PurgeRun(settings=settings, own=storage_options, control_root=resolved_control_root, roots=roots, live=live, control=control, database=database)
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
    """Reclaim the one released record ``record``: what a destroying drop left for its task to delete. Never raises.

    It asks for neither of the scan's opt-ins. ``MAINTENANCE_TRASH_PURGE_ENABLED`` is the permission to make an expired
    recoverable drop permanent, and the drift report guards records that have sat in the trash; here the caller asked for
    the bytes to go, and the catalog judged the location as one table's own in the request that marked it. Every
    refusal of :func:`check` still applies, and the catalog judges the record again before it vends a session or ends it.

    What it reads is the record's, never the estate's (ADR 0198 §2): whether its table stands again is asked of the
    ``__manifest`` of the maintained root its location is under, as a task's release asks
    (:func:`maintenance.services.trash_release.release_record`). A location under no maintained root is refused by
    :func:`check` with no manifest read.
    """
    out = TrashPurgeReport(enabled=True)
    try:
        own = settings.storage_options()
        roots = await run_in_threadpool(maintained_roots, settings, database)
        root = _root_of(record.location or "", roots)
        read = {root} if root is not None else set()
        live = await run_in_threadpool(liveness_across, read, own)
    except Exception as exc:  # noqa: BLE001 — an unreadable session or registry stops the purge with its reason, it does not fail the task
        out.reason = f"the maintained estate could not be read ({type(exc).__name__}: {exc}) — refusing to purge on a partial map"
        log.exception("trash_purge_blocked", extra={"reason": out.reason, "uuid": record.uuid})
        return out
    out.ran = True
    out.due = 1
    run = _PurgeRun(
        settings=settings, own=own, control_root=settings.resolved_control_root, roots=roots, read=read, live=live, control=control, database=database
    )
    await _purge_or_refuse(record, out, run=run)
    _record_metrics(out)
    return out


def _record_metrics(out: TrashPurgeReport) -> None:
    """Emit the reclamation counters — always, including the zeroes, so the series exist from tick one."""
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


def _judged_data_directories(location: str, *, registry: BaseRegistry, database: Database, uuid: str) -> list[RecordedBase]:
    """The data directories ending the table ``uuid`` at ``location`` deletes, each judged before any byte goes ([[LH-286]]).

    :func:`lakehouse.records.data_directories.directories_to_end` decides which are the table's (the row the trash record
    is holds them, and every other one is left, a table registered under the trashed table's name since included,
    [[LH-575]]).

    Raises:
        UnreadableBaseRecordError: The record exists and cannot be read.
        StorageError: The store refused a read of the record, or did not answer it.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return directories_to_end(registry, database, location, uuid=uuid)


def _delete_guarded(location: str, storage_options: StorageOptions, *, registry: BaseRegistry, database: Database, uuid: str) -> tuple[int, int]:
    """`delete_location`, and the table's data directories after its root; ``(bytes, files)``.

    Every directory is judged before the root is touched, so a refusal deletes nothing. The record names the directories,
    so it is forgotten only after them (:func:`_delete_bytes_or_refuse`): a failure here leaves the record for the next
    tick, which finds the root already empty and finishes the directories.
    """
    directories = _judged_data_directories(location, registry=registry, database=database, uuid=uuid)
    root_bytes, root_files = delete_location(location, storage_options)
    deleted = delete_directories(directories, storage_options)
    return root_bytes + deleted.bytes, root_files + deleted.files
