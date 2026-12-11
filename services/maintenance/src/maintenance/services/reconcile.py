"""The cross-store drift reconciler — a REPORT, beside the passes.

**NOTHING DELETES. NOTHING MUTATES.** Every path in this module is read-only, and that is the point:
a reclaimer that deletes on its first run against an unvalidated rule eats live data. The output is a
typed report a later, separately-decided reclaimer can consume — once the report has run clean on a
real estate.

Three stores must agree about the hierarchy (project > warehouse > namespace > table) and NOTHING
checks that they do:

* **OpenFGA** says WHO. It can hold tuples for a tenant the catalog has never heard of (the live estate
  held three such projects), and it can hold none at all for one that exists. Maintenance holds no OpenFGA credential,
  since one could write any tuple ([[XC-084]]): it reads the store's grant census through the catalog
  (``GET /management/v1/grants/census``).
* **The registries** — the rows of the catalog's database (projects, warehouses, each table's row) — say WHAT
  EXISTS. Since Decision 1 this is the definition of existence.
* **Object storage** holds the BYTES. A warehouse delete removes the record; the bucket survives unless
  someone explicitly asked to purge it, so a bucket can outlive the record that named it.

One detector per drift category, each independently testable and each degrading on its own: a
category whose source is unreachable reports UNAVAILABLE **with the reason** while the others still
report. A drift report that 500s on one bad store tells you nothing about the others. Nor is
anything capped silently — a truncated scan that reads as "all clear" is worse than no scan, so every
page ceiling, unreadable record and paginated listing lands in :attr:`ReconcileReport.incomplete`.

Why the registries are read here rather than asked of the catalog: maintenance reads them on a database role of its
own, which may read them and write none of them (ADR 0230 §9), so the rows are the shared contract and the catalog's
doors stay the only writers.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, Any, Final

import pyarrow.fs as pafs
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import TextClause, text
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import Database
from lakehouse.governed import fga_reads
from lakehouse.lancekit.base_refs import decoded_path, normalise
from lakehouse.lancekit.lance_session import fresh_session, open_dataset
from lakehouse.lancekit.manifest_ids import catalog_id
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import control_prefixes, governed_objects, namespace_index, table_rows, trash
from lakehouse.records.project_records import ProjectRecord, standing_projects
from lakehouse.records.trash import TrashKind, TrashRecord
from lakehouse.records.warehouse_records import WarehouseRecord, standing_warehouses
from lakehouse.storage.objectfs import fs_and_base
from lakehouse.storage.options import StorageOptions, object_client, on_s3
from lakehouse.storage.uri import split_s3_uri
from maintenance.core import metrics
from maintenance.core.config import MaintenanceSettings, MaintenanceStore, shared_lance_session
from maintenance.services.discovery import discover_datasets
from maintenance.services.naming import TableIds


if TYPE_CHECKING:
    from lakehouse.storage.client import S3Client


log = logging.getLogger(__name__)


#: The namespace spec's own object index, one per root: ``object_id``/``object_type`` rows recording
#: every namespace and table. It is the ONLY place a namespace exists — namespaces are not directories
#: — so the unreachable-namespace scan reads this rather than listing prefixes.
#: Public because the #79 purge re-reads the SAME index to re-check liveness before it deletes anything.
#: One constant rather than two copies: a purge looking at the wrong path would find no live objects and
#: happily destroy every one of them.
MANIFEST_DIR = control_prefixes.NAMESPACE_INDEX
_MANIFEST_NAMESPACE_TYPE = "namespace"
_MANIFEST_TABLE_TYPE = "table"

#: The drift categories, in report order. `counts` carries exactly the ones that were CHECKED — an
#: unavailable or skipped category is absent rather than zero, so a 0 can never read as "clean".
CATEGORIES: tuple[str, ...] = (
    "ghost_projects",
    "ghost_warehouses",
    "unreferenced_projects",
    "unreachable_namespaces",
    "orphan_buckets",
    "orphaned_trash",
    "ghost_tables",
    "ghost_namespaces",
    "ungoverned_tables",
    "unregistered_datasets",
    "absent_datasets",
)

#: Categories that are REPORTED but do not gate the #79 purge — counted, named, visible in every
#: report, and excluded from `total`.
#:
#: THE GATE'S JOB IS TO PROVE THE STORAGE STATE IS UNDERSTOOD before the purge deletes expired trash
#: bytes. None of these is a storage fact, and none can change which bytes the purge touches:
#:
#:   * `unreachable_namespaces` — a top-level namespace row on a root that is not its warehouse's, so no
#:     name reaches it ([[LH-593]]). It is a fact about naming, not about which bytes exist, and no door
#:     removes or moves such a row, so gating on it would make the gate unsatisfiable by any action an
#:     operator could take: an unreachable gate is not a safety property, and it hides the categories that
#:     DO matter behind a total that never falls.
#:   * `ungoverned_tables` — a catalog table carrying NO authorization tuples. Same test as the one
#:     above and the same answer: it is an AUTHZ fact rather than a storage one (the bytes are intact
#:     and the purge cannot touch them differently for it), and no endpoint clears it directly. Gating
#:     on it would make the gate unsatisfiable again, which this comment already argues is not a safety
#:     property.
#:   * `absent_datasets` — a catalog record whose location holds no bytes ([[LH-192]]). Same answer as
#:     its mirror `unregistered_datasets`: a registration fact, and the purge deletes expired TRASH
#:     bytes, which are not the bytes a live record fails to find.
NON_GATING_CATEGORIES: frozenset[str] = frozenset(
    {
        "unreachable_namespaces",
        "ungoverned_tables",
        "orphaned_trash",
        "ghost_tables",
        "ghost_namespaces",
        "unregistered_datasets",
        "absent_datasets",
    }
)


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


class AbsentDataset(BaseModel):
    """A catalog record whose registered location holds no bytes — the mirror of `UnregisteredDataset`.

    The report compares the catalog against AUTHZ in both directions and against STORAGE in one: bytes
    with no record were found, a record with no bytes was not. Measured on the live estate 2026-09-22,
    that blind spot covered a bronze table — `describe bronze$events` answered 200 with
    `location = s3://lance-catalog/medallion/bronze` and the path did not exist, so a policy set on it
    policed no bytes and an FGA grant keyed off a table whose data was elsewhere.

    `location` is reported RESOLVED rather than as the manifest spells it, because the field's job is to
    send someone to look.
    """

    table: str
    root: str
    location: str


class GhostObject(BaseModel):
    """An FGA object carrying tuples that no registry record names — authz for a tenant that does not exist."""

    kind: str
    id: str
    fga_object: str
    #: How many tuples hang off it — the size of the grant surface a reclaimer would revoke.
    tuples: int


class UnreferencedProject(BaseModel):
    """A project record with NO tuples at all: nobody can administer it, so nobody can delete it either."""

    id: str


class UnreachableNamespace(BaseModel):
    """A top-level namespace row on a root whose warehouse it does not name, so no name reaches it ([[LH-593]]).

    A name's first segment is its warehouse, and a warehouse's names are served from its own root, so the only top-level
    row a root's ``__manifest`` may hold is the id of the warehouse served from it (the estate's own on the estate's root).
    Any other row, and everything recorded beneath it, is on disk under a name the catalog routes to another root.
    """

    namespace: str
    #: The root whose manifest holds the row: which bucket an operator goes and looks in.
    root: str


class UnregisteredDataset(BaseModel):
    """A dataset on storage that no catalog table record names — the inverse of `UngovernedTable`.

    WHY IT NEEDED ITS OWN CATEGORY. Measured live 2026-09-19 and unchanged 2026-09-20,
    `s3://lance-catalog/m2proof_silver$m2-proof-1788537252` holds 300 rows across one live version and
    answers 404 from the table door, and NOTHING in this report counted it. The two neighbours that
    sound like they should each miss it structurally: `ungoverned_tables` compares REGISTERED tables
    against FGA tuples, so a dataset in neither set is outside its domain; `orphan_buckets` is per
    bucket and `lance-catalog` is claimed by a real warehouse.

    IT IS REAL BYTES, so `repair.py` refuses it by name for the same reason it refuses
    `ungoverned_tables`: the resolution is registration, never deletion.
    """

    #: WHERE, and that is the whole finding: no `__manifest` row names the location, so no table does ([[LH-520]]).
    location: str


class UngovernedTable(BaseModel):
    """A table the catalog knows and OpenFGA does not — no tuples at all on `table:<id>`.

    WHY THIS CATEGORY EXISTS. Every `table` relation in `model.fga` resolves through a direct tuple or
    `X from parent`, so a table carrying none denies EVERY principal, including the identity that
    created it. Nothing in the product reports that: the reconciler compares the registry against
    storage and against FGA at the project/warehouse rungs, and was blind at the table rung — so the
    first door that ever asked such a table a permission question was maintenance's
    `can_maintain`, and a governance hole surfaced as a compaction statistic.

    NO TUPLES AT ALL is the test, deliberately narrower than "missing its parent edge". That is the
    shape actually measured, it is unambiguous from a whole-store scan, and it cannot be produced by a
    partial grant — whereas "has an owner but no parent" needs the scan to carry relations as well as
    counts, which it does not. A narrower detector that never cries wolf beats a broader one nobody
    trusts.
    """

    table: str
    #: The root whose manifest recorded it — which bucket an operator goes and looks in.
    root: str


class OrphanBucket(BaseModel):
    """A bucket no warehouse record claims — the "deleted without purge" residue."""

    bucket: str


class OrphanedTrash(BaseModel):
    """A trash record naming a root the estate no longer maintains, so no purge tick can reclaim it.

    A dropped table leaves a trash record so it can be undropped inside the retention window. Deleting
    its warehouse removes the registry entry that made the location maintainable, and the record
    outlives it — promising a recovery the estate can no longer perform and holding a purge slot it can
    never use. Measured live 2026-09-20: 869 of 877 expired records, across 45 deleted warehouses.

    The catalog no longer creates these (`delete_warehouse_record` clears them with the warehouse), so
    a non-zero count here is RESIDUE from before that, or a path nobody has found yet. Either way it is
    worth a number rather than a silence."""

    id: str
    #: The uuid the record is filed under ([[LH-525]]): what the tombstone sweep clears it by.
    uuid: str
    kind: TrashKind
    location: str


class CategoryUnavailable(BaseModel):
    """A category that could NOT be checked because a store it needs was unreachable."""

    category: str
    reason: str


class CategorySkipped(BaseModel):
    """A category deliberately not checked, with why: the two the storage walk finds while the run walks no storage
    (the hourly audit). Kept out of ``counts``, so a category nobody checked never reads as a zero. A skipped walk gates
    the purge (:data:`WALK_CATEGORIES`)."""

    category: str
    reason: str


class IncompleteScan(BaseModel):
    """A source that answered PARTIALLY — a page ceiling, a paginated listing, an unreadable record.

    Recorded separately from a failure because the categories built on it still report: they may
    under- or over-report, and this names which input to distrust.
    """

    source: str
    reason: str


class ReconcileReport(BaseModel):
    """One cross-store drift scan. Machine-readable on purpose — a later reclaimer consumes this shape.

    ``counts`` holds one entry per CHECKED category and ``total`` their sum; an unavailable or skipped
    category appears in neither, so "absent" and "zero findings" stay distinguishable.
    """

    checked_at: str
    ghost_projects: list[GhostObject] = Field(default_factory=list)
    ghost_warehouses: list[GhostObject] = Field(default_factory=list)
    unreferenced_projects: list[UnreferencedProject] = Field(default_factory=list)
    unreachable_namespaces: list[UnreachableNamespace] = Field(default_factory=list)
    ungoverned_tables: list[UngovernedTable] = Field(default_factory=list)
    #: The INVERSE of `ungoverned_tables`: tuples on a table neither the catalog nor the trash names.
    #: Reported, never gating.
    ghost_tables: list[GhostObject] = Field(default_factory=list)
    #: Tuples on a namespace no index records and no row keeps: one a drop removed and whose revoke an outage cut short.
    #: Reported, never gating, as `ghost_tables`.
    ghost_namespaces: list[GhostObject] = Field(default_factory=list)
    orphan_buckets: list[OrphanBucket] = Field(default_factory=list)
    #: Trash naming a root nothing maintains. Reported, never gating — see `NON_GATING_CATEGORIES`.
    orphaned_trash: list[OrphanedTrash] = Field(default_factory=list)
    #: Datasets on storage no catalog record names, from the daily walk.
    unregistered_datasets: list[UnregisteredDataset] = Field(default_factory=list)
    #: The INVERSE of `unregistered_datasets`: a catalog record whose location holds no bytes
    #: ([[LH-192]]). Reported, never gating.
    absent_datasets: list[AbsentDataset] = Field(default_factory=list)
    unavailable: list[CategoryUnavailable] = Field(default_factory=list)
    skipped: list[CategorySkipped] = Field(default_factory=list)
    incomplete: list[IncompleteScan] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    total: int = 0


# --------------------------------------------------------------------------- #
# Read-only source readers
# --------------------------------------------------------------------------- #


def _reason(source: str, exc: BaseException) -> str:
    """A failure reason that names the source AND the exception class — "unavailable" alone is not a lead."""
    return f"{source}: {type(exc).__name__}: {exc}"


async def _read_async[T](source: str, awaitable: Awaitable[T]) -> tuple[T | None, str | None]:
    """Await one source, converting any failure into a reason string. Never raises — a dead store
    degrades its own categories and nothing else."""
    try:
        return (await awaitable), None
    except Exception as exc:
        log.warning("reconcile_source_unavailable", extra={"source": source, "error": str(exc)}, exc_info=exc)
        return None, _reason(source, exc)


async def _read_blocking[T](source: str, fn: Callable[..., T], *args: Any, **kwargs: Any) -> tuple[T | None, str | None]:
    """The blocking twin of :func:`_read_async` — the registry/bucket listings are blocking IO, so they
    run in the threadpool exactly like a pass's.

    Forwards keywords as well as positionals so the readers it drives can declare their ambiguous
    parameters keyword-only (MAINT-16) instead of being forced positional by this seam."""
    return await _read_async(source, run_in_threadpool(fn, *args, **kwargs))


def _top_level_namespaces(root: str, storage_options: StorageOptions) -> list[str]:
    """The top-level namespaces recorded on ``root``, sorted.

    Read from the namespace MANIFEST (``<root>/__manifest``, the spec's own object index), not from
    the directory listing. A namespace is not a directory: ``create_namespace`` on the ``dir`` impl —
    what the chart runs (``LANCE_REST_IMPL=dir``) — writes a row and nothing else, while a TABLE lands
    flat at the root as ``<uuid>_<ns><delimiter><table>/``. Scanning directories therefore finds every
    table and no namespace at all, which is the failure direction that reports an estate CLEAN.

    ``object_type`` separates namespaces from tables and the delimiter separates top-level from nested
    (a child is recorded as ``parent<delimiter>child``). A root with no manifest yet is a fresh estate,
    not an error: it yields ``[]``.

    Each warehouse's names are recorded in its own root's manifest under its id ([[LH-593]]), so a root's top-level row
    is the warehouse served from it, and any other is a row no name reaches.
    """
    fs, base = fs_and_base(root, storage_options)
    # Probe first so the fresh-estate case never rides an exception: an absent dataset raises, and a
    # raise here would report the category unavailable on a brand-new estate.
    if fs.get_file_info(f"{base}/{MANIFEST_DIR}/_versions").type != pafs.FileType.Directory:
        return []
    manifest_uri = f"s3://{base}/{MANIFEST_DIR}" if on_s3(root) else f"{base}/{MANIFEST_DIR}"
    dataset = open_dataset(manifest_uri, storage_options=storage_options.in_clear(), session=shared_lance_session())
    table = dataset.to_table(columns=["object_id", "object_type"])
    return sorted(
        {
            catalog_id(str(object_id))
            for object_id, object_type in zip(table.column("object_id").to_pylist(), table.column("object_type").to_pylist(), strict=True)
            if object_type == _MANIFEST_NAMESPACE_TYPE and object_id and CATALOG_DELIMITER not in str(object_id)
        }
    )


def _tables(root: str, storage_options: StorageOptions) -> list[tuple[str, str | None]]:
    """Every ``(table id, location)`` recorded on ``root``, sorted — the same manifest the namespace scan
    reads. `location` per `lance_docs/ns_catalog/catalog/dir/index.md:103-111`: nullable, relative to the root, tables only.

    The FULL object id is kept, not just a leading segment: a table is recorded as
    ``<namespace><delimiter><table>`` (and nests further), and that whole string is the catalog id an
    FGA object is named after. Trimming it the way `_top_level_namespaces` trims a namespace would
    produce an id that matches no tuple and report every table as ungoverned.

    A root with no manifest yet is a fresh estate, not an error: it yields ``[]``.
    """
    fs, base = fs_and_base(root, storage_options)
    if fs.get_file_info(f"{base}/{MANIFEST_DIR}/_versions").type != pafs.FileType.Directory:
        return []
    manifest_uri = f"s3://{base}/{MANIFEST_DIR}" if on_s3(root) else f"{base}/{MANIFEST_DIR}"
    dataset = open_dataset(manifest_uri, storage_options=storage_options.in_clear(), session=shared_lance_session())
    # `location` is TOLERATED ABSENT, not required: the spec's "Schema Extensibility" clause guarantees
    # no column on a manifest an older writer produced. Missing it yields no locations and [[LH-192]]
    # reports nothing — the fail-quiet direction for a detector.
    wanted = ["object_id", "object_type"] + (["location"] if "location" in dataset.schema.names else [])
    table = dataset.to_table(columns=wanted)
    locations = table.column("location").to_pylist() if "location" in wanted else [None] * table.num_rows
    return sorted(
        {
            (catalog_id(str(object_id)), str(location) if location else None)
            for object_id, object_type, location in zip(table.column("object_id").to_pylist(), table.column("object_type").to_pylist(), locations, strict=True)
            if object_type == _MANIFEST_TABLE_TYPE and object_id
        }
    )


def _tables_across(roots: list[str], storage_options: StorageOptions) -> tuple[list[tuple[str, str]], list[tuple[str, str]], dict[str, tuple[str, str | None]]]:
    """``(table, root)`` pairs across EVERY root, the roots that could not be read, and each table's
    ``(root, location)``.

    Per-root tolerance for the same reason `_top_level_namespaces_across` has it: one unreachable
    tenant bucket must not blind the scan for the whole estate.
    """
    found: set[tuple[str, str]] = set()
    unreadable: list[tuple[str, str]] = []
    locations: dict[str, tuple[str, str | None]] = {}
    for root in roots:
        try:
            rows = _tables(root, storage_options)
        except Exception as exc:  # noqa: BLE001 — one unreachable bucket must not blind the whole scan
            unreadable.append((root, f"{type(exc).__name__}: {exc}"))
            continue
        found |= {(name, root) for name, _location in rows}
        for name, location in rows:
            locations[name] = (root, location)
    return sorted(found), unreadable, locations


def _top_level_namespaces_across(roots: list[str], storage_options: StorageOptions) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """``(namespace, root)`` pairs across EVERY root, plus the roots that could not be read (F3.3).

    Each tenant's namespaces are in that tenant's OWN root, so a scan of one root leaves every other warehouse's
    namespace layer outside the reconciler's field of view: not merely unrepaired, UNREPORTED, and a zero in a drift
    report is read as "checked and clean".

    The root travels WITH each namespace rather than being applied to the batch, because
    `UnreachableNamespace.root` is what tells an operator which bucket to go and look in — and with more
    than one root in play, a batch-level root would be wrong for every finding but one.

    PER-ROOT TOLERANCE, and the alternative was measured and rejected. Raising on the first unreadable
    root turns one unreachable tenant bucket — a deleted warehouse, revoked credentials, a quarantined
    tenant — into a `CategoryUnavailable`, which blocks `report_is_clean` and with it the purge, for
    the WHOLE estate. So a failed root is reported as an `IncompleteScan` and the readable ones still
    report, which is exactly the rule the storage walk follows: name the input to distrust
    rather than either hiding the gap or stopping everything.
    """
    found: set[tuple[str, str]] = set()
    unreadable: list[tuple[str, str]] = []
    for root in roots:
        try:
            # `|=`, not `.update(...)`: the module's read-only AST guard bans any call named `update`
            # and cannot tell a set method from a store write. Augmented assignment is not a call.
            found |= {(name, root) for name in _top_level_namespaces(root, storage_options)}
        except Exception as exc:  # noqa: BLE001 — one unreachable bucket must not blind the whole scan
            unreadable.append((root, f"{type(exc).__name__}: {exc}"))
    return sorted(found), unreadable


class _BucketListing(BaseModel):
    """What one ListBuckets answered: the buckets made before ``settled_before``, the younger ones apart, and a truncation
    reason when the listing paged."""

    names: list[str]
    young: list[str]
    truncation: str | None


def _list_bucket_names(client: Any, *, settled_before: datetime) -> _BucketListing:  # noqa: ANN401 — the S3 client, which boto3 builds dynamically
    """Every bucket the credentials can see, sorted, those made at or after ``settled_before`` apart.

    A warehouse's create provisions its bucket before its row's transaction begins, so a bucket younger than the catalog's
    request deadline may be one whose create is still writing the row that claims it. A bucket the store dates no
    creation of is judged, as S3 dates every one.

    S3 ListBuckets grew pagination; a page silently read as the whole estate would make every bucket
    past it look claimed, which is the direction that HIDES drift.
    """
    response = client.list_buckets()
    names: list[str] = []
    young: list[str] = []
    for bucket in response.get("Buckets") or []:
        if not (name := bucket.get("Name")):
            continue
        made = bucket.get("CreationDate")
        (young if isinstance(made, datetime) and made >= settled_before else names).append(str(name))
    truncated = response.get("ContinuationToken") or response.get("NextContinuationToken") or response.get("IsTruncated")
    truncation = f"ListBuckets returned a continuation cursor — these {len(names) + len(young)} bucket(s) are ONE PAGE, not the estate" if truncated else None
    return _BucketListing(names=sorted(names), young=sorted(young), truncation=truncation)


# --------------------------------------------------------------------------- #
# The detectors — pure, one per category
# --------------------------------------------------------------------------- #


def _ghosts(kind: str, tuple_counts: Mapping[str, int], *, record_ids: set[str]) -> list[GhostObject]:
    """FGA objects of ``kind`` holding tuples that no registry record names. The objects a
    deployment keeps for itself are not in the census, which the catalog reads without them."""
    return [
        GhostObject(kind=kind, id=obj_id, fga_object=f"{kind}:{obj_id}", tuples=count)
        for obj_id, count in sorted(tuple_counts.items())
        if obj_id not in record_ids
    ]


def _unreferenced_projects(record_ids: set[str], tuple_counts: Mapping[str, int]) -> list[UnreferencedProject]:
    """Project records with no tuples at all — an undeletable tenant is drift too."""
    return [UnreferencedProject(id=project_id) for project_id in sorted(record_ids) if not tuple_counts.get(project_id)]


def _trashed_keys(trashed: Iterable[str]) -> set[str]:
    """The keys the store keeps each trashed location under ([[LH-319]]).

    A record holds the URL ``describe_table`` answered, which percent-encodes the table's name
    (``…$r%C3%A4ksm%C3%B6rg%C3%A5s``) and decodes once to the directory discovery lists and the ``__manifest`` names
    (``…$räksmörgås``), so the record is read as the path it decodes to and the listed key is compared as listed.
    """
    return {decoded_path(location) for location in trashed}


def _unregistered_datasets(*, discovered: Iterable[str], names: TableIds, trashed: set[str]) -> list[UnregisteredDataset]:
    """Discovered datasets no ``__manifest`` row names, by their location ([[LH-520]]).

    THE INVERSE OF :func:`_ungoverned_tables`: there the catalog knows a table and authorization does
    not; here storage holds a dataset and the catalog does not. A dataset is named by the row whose location it is,
    or whose table it is a branch of (:meth:`TableIds.table_of`), the one rule every maintenance reader asks: a table
    the catalog makes lives under its uuid, so no name can be read off a location.

    ``trashed`` is excluded rather than filtered downstream, because a dropped table's bytes stay on
    disk under a trash record that names them while its table record is gone BY DEFINITION. Counting
    those would make this category loudest exactly when the estate is behaving correctly. Each record is
    matched at the key it decodes to (:func:`_trashed_keys`).
    """
    in_trash = _trashed_keys(trashed)
    unnamed = {uri.rstrip("/") for uri in discovered if normalise(uri) not in in_trash and names.table_of(uri) is None}
    return [UnregisteredDataset(location=location) for location in sorted(unnamed)]


def _manifest_names(registered: dict[str, tuple[str, str | None]]) -> TableIds:
    """The tables the manifests name, by the location each row resolves to on the root that recorded it."""
    return TableIds(by_location={normalise(_resolved(root, location)): table for table, (root, location) in registered.items() if location})


def _resolved(root: str, location: str) -> str:
    """A row's location made absolute: a relative one is under the root that recorded it (`lance_docs/ns_catalog/catalog/dir/index.md:103-111`)."""
    return location if "://" in location else f"{root.rstrip('/')}/{location.lstrip('/')}"


def _absent_datasets(*, registered: dict[str, tuple[str, str | None]], discovered: set[str], trashed: set[str]) -> list[AbsentDataset]:
    """Catalog records whose registered location is not among the datasets storage actually holds.

    THE MISSING HALF OF THE CATALOG<->STORAGE PAIR ([[LH-192]]). `_unregistered_datasets` answers
    "storage holds a dataset and the catalog does not"; this answers the reverse, which nothing did.

    IT COSTS NO NEW I/O, which is why it rides `_walk_storage`'s walk. `discovered` is the URI set
    that pass already built for its own comparison, and the location comes from a column of `__manifest`
    the reconciler was simply not selecting (`lance_docs/ns_catalog/catalog/dir/index.md:103-111`).

    A NULL LOCATION IS NOT A FINDING, and the schema is what says so: the spec makes `location`
    nullable and present "only for tables", and a declared-only table is "reserved, no storage yet".
    Such a record has nothing to resolve, so treating its absence as drift would report every
    reservation in the estate as a defect — the loudest possible way to say nothing.

    BOTH SPELLINGS RESOLVE. The spec calls `location` a "relative path to the table directory within
    the root", while a table registered through `register_written_dataset` carries an ABSOLUTE `s3://`
    uri. Understanding only one form would either miss every explicitly
    registered table or mis-resolve every ordinary one.

    ``trashed`` is excluded for the reason its mirror excludes it: a dropped table's record and bytes
    part company BY DESIGN while the purge window runs, so neither direction of the pair is a defect.
    Each record is matched at the key it decodes to (:func:`_trashed_keys`).
    """
    in_trash = _trashed_keys(trashed)
    findings: list[AbsentDataset] = []
    for table, (root, location) in registered.items():
        if not location:
            continue
        resolved = _resolved(root, location).rstrip("/")
        if resolved in discovered or normalise(resolved) in in_trash:
            continue
        findings.append(AbsentDataset(table=table, root=root, location=resolved))
    return sorted(findings, key=lambda finding: (finding.table, finding.location))


def _ungoverned_tables(tables: Iterable[tuple[str, str]], uuids: Mapping[str, str], governed: Mapping[str, int]) -> list[UngovernedTable]:
    """Catalog tables carrying NO authorization tuples at all.

    ``governed`` is ``{object_id: tuple_count}`` for the ``table`` type out of the single whole-store scan, keyed by the
    uuid each object names ([[LH-524]]), so a table is ungoverned exactly when its uuid is absent from that map or maps
    to zero. A table whose claim records no uuid has no object any tuple could name, so it is ungoverned too.
    """
    return sorted(
        (UngovernedTable(table=table, root=root) for table, root in tables if not governed.get(uuids.get(table, ""))),
        key=lambda finding: (finding.table, finding.root),
    )


def _unreachable_namespaces(namespaces: Iterable[tuple[str, str]], served: Mapping[str, str]) -> list[UnreachableNamespace]:
    """Top-level namespace rows naming no warehouse their root serves, each carrying the root it was found on."""
    return [UnreachableNamespace(namespace=name, root=root) for name, root in sorted(namespaces) if name != served.get(root)]


def served_by_root(warehouse_records: Iterable[WarehouseRecord], *, namespace_root: str, estate_warehouse: str) -> dict[str, str]:
    """The warehouse each root serves: the estate's own on the estate's root, and each registered one on its bucket's root,
    which backs that warehouse alone (ADR 0230 §1)."""
    return {namespace_root: estate_warehouse, **{record.root_uri: record.id for record in warehouse_records}}


def _orphaned_trash(records: list[TrashRecord], *, claimed: set[str]) -> list[OrphanedTrash]:
    """Trash whose location sits in a bucket no live warehouse claims, so no purge tick can reclaim it.

    Keyed on the BUCKET rather than the warehouse id: the two are separate fields on a warehouse record
    and a record naming a bucket that is not its own id would otherwise read as orphaned while it is
    perfectly reachable. Platform buckets count as claimed for the same reason they do for
    `_orphan_buckets` — they are the estate's own, held by no tenant warehouse.

    A location that names no bucket at all is NOT reported. It is malformed rather than orphaned, and
    inventing a tenant for it would put a guess into a report whose whole value is that it does not.
    """
    out: list[OrphanedTrash] = []
    for record in records:
        location = record.location
        if not on_s3(location):
            continue
        bucket = split_s3_uri(location)[0]
        if bucket and bucket not in claimed and (uuid := record.uuid) is not None:
            out.append(OrphanedTrash(id=record.id, uuid=uuid, kind=record.kind, location=location))
    return sorted(out, key=lambda o: (o.location, o.id))


def _orphan_buckets(buckets: Iterable[str], *, claimed: set[str], platform: set[str]) -> list[OrphanBucket]:
    """Buckets no warehouse record claims and no platform role explains.

    Over-reporting is the SAFE direction for a report: an unrecognised platform bucket shows up as a
    finding a human dismisses, whereas an over-broad exemption hides a real orphan permanently.
    """
    return [OrphanBucket(bucket=bucket) for bucket in sorted(buckets) if bucket not in claimed and bucket not in platform]


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #


class Sources(BaseModel):
    """Every store this report reads, each paired with the reason it FAILED instead of a value.

    One field per source rather than one try/except per category, so a dead store degrades exactly the
    categories that needed it and no others — which is the whole difference between this and a report
    that 500s.
    """

    #: ONE census of the store's grants (`_fga_source`), bucketed by object type. All six categories built on it
    #: (`ghost_projects`, `ghost_warehouses`, `unreferenced_projects`, `ghost_tables`, `ghost_namespaces`,
    #: `ungoverned_tables`) read this same snapshot, so they cannot disagree about the store's contents.
    tuples: fga_reads.GrantCensus | None = None
    tuples_error: str | None = None
    project_records: list[ProjectRecord] | None = None
    project_records_error: str | None = None
    #: The projects whose rows had committed before the grant census was read: a project whose census holds no grant is
    #: unreferenced only if its row had, since a create commits its row with its grant.
    projects_before: set[str] | None = None
    projects_before_error: str | None = None
    #: The warehouses standing before the manifests were read, whose roots were scanned: a top-level namespace is
    #: unreachable only against the warehouse its root served when it was read.
    warehouses_scanned: list[WarehouseRecord] | None = None
    warehouses_scanned_error: str | None = None
    #: The buckets made within the catalog's request deadline, which a warehouse create may still be claiming.
    young_buckets: list[str] = Field(default_factory=list)
    warehouse_records: list[WarehouseRecord] | None = None
    warehouse_records_error: str | None = None
    trash: list[TrashRecord] | None = None
    trash_error: str | None = None
    namespaces: list[tuple[str, str]] | None = None
    namespaces_error: str | None = None
    tables: list[tuple[str, str]] | None = None
    #: Each table's ``(root, location)``, from the same manifest read that produced `tables`. Beside the
    #: pairs rather than widening them: three call sites unpack `(table, root)`.
    table_locations: dict[str, tuple[str, str | None]] | None = None
    tables_error: str | None = None
    #: Each table's uuid (ADR 0173 §6), read off the row holding its location; a table no row holds is absent.
    table_uuids: dict[str, str] | None = None
    #: The uuid of every table's row, in the trash or not, mid-create or not: a table's grants are no ghost's while its row
    #: stands, as the catalog's revoke judges them (`catalog.services.grant_reconcile.row_refusal`).
    row_uuids: set[str] | None = None
    uuids_error: str | None = None
    #: The uuid of every namespace the indexes record and of every namespace whose row keeps its grants, read after the
    #: census: a namespace either names is no candidate ghost, and the catalog's revoke judges every candidate again
    #: (`catalog.services.grant_reconcile.namespace_refusals`).
    namespace_uuids: set[str] | None = None
    namespace_uuids_error: str | None = None
    buckets: list[str] | None = None
    buckets_error: str | None = None
    incomplete: list[IncompleteScan] = Field(default_factory=list)

    def live_tables(self) -> dict[str, str] | None:
        """Each live table's location by its uuid, as this run read them off ``__manifest`` and the claims; ``None``
        unless every table root and every claim was read, since a caller deciding what holds no task must see them all."""
        if self.table_uuids is None or self.table_locations is None or self.uuids_error or self.tables_error:
            return None
        if any(scan.source.startswith("catalog:tables") for scan in self.incomplete):
            return None
        return {
            uuid: _resolved(found[0], location)
            for table, uuid in self.table_uuids.items()
            if (found := self.table_locations.get(table)) is not None and (location := found[1])
        }


#: Said when no census is asked for at all — distinct from an outage, and the distinction matters: with no reader
#: there is nothing wrong with the estate, only with the scan.
_FGA_ABSENT = "no grant census is wired into this process, so authz-vs-registry drift cannot be checked"
#: Said when the catalog answers that authorization is off: the store holds nothing to count, which is not an empty one.
_FGA_OFF = "authorization is off in the catalog, so authz-vs-registry drift cannot be checked"

#: What the drift report reads OpenFGA through: the catalog's census of the store's grants, or ``None`` when the catalog
#: answers that authorization is off. Raises when the census cannot be had.
type GrantCensusReader = Callable[[], fga_reads.GrantCensus | None]


def _bucket_of(root_uri: str) -> str | None:
    """The bucket a root URI addresses, or ``None`` for a local/file root (which owns no bucket)."""
    if not on_s3(root_uri):
        return None
    return split_s3_uri(root_uri)[0] or None


async def _fga_source(sources: Sources, grants: GrantCensusReader | None) -> tuple[fga_reads.GrantCensus | None, str | None]:
    """ONE census of the store's grants feeding all six categories built on it (:attr:`Sources.tuples`), so they cannot
    disagree about its contents.

    A census the catalog could not read to the end is no census: the catalog refuses it, and the categories built on it
    are unavailable rather than computed from a short answer, which would invent ghosts on the registry side and hide
    them on the grant side in the same run.
    """
    if grants is None:
        return None, _FGA_ABSENT
    census, error = await _read_blocking("fga:tuples", grants)
    if error is not None:
        return None, error
    if census is None:
        return None, _FGA_OFF
    return census, None


async def _registry_rows[T](source: str, database: Database, read: Callable[[AsyncSession], Awaitable[T]]) -> tuple[T | None, str | None]:
    """The rows ``read`` answers from the catalog's database, or why not: a registry the database did not answer
    degrades the categories that read it and no others."""

    async def rows() -> T:
        async with database.reading() as session:
            return await read(session)

    return await _read_async(source, rows())


async def _bucket_source(sources: Sources, bucket_client: Any, *, settle_seconds: float) -> tuple[list[str] | None, str | None]:  # noqa: ANN401 — the S3 client
    """The bucket listing, folding its pagination note into ``sources.incomplete``; the buckets too young to judge are kept
    apart in ``sources.young_buckets``."""
    if bucket_client is None:
        return None, "no S3 client is wired into this process, so bucket residue cannot be checked"
    settled_before = datetime.now(UTC) - timedelta(seconds=settle_seconds)
    listing, error = await _read_blocking("storage:buckets", _list_bucket_names, bucket_client, settled_before=settled_before)
    if listing is None:
        return None, error
    if listing.truncation:
        sources.incomplete.append(IncompleteScan(source="storage:buckets", reason=listing.truncation))
    sources.young_buckets = listing.young
    return listing.names, None


#: The sweep's horizon: a transaction id of its own, which the server gives above every id it gave before. A snapshot's
#: ``xmax`` is no such bound: a transaction open with the newest id sits at it, not among the snapshot's open ones
#: (measured on the development Postgres 2026-12-05: ``758:758:`` while 758 held an insert open).
_HORIZON: Final = text("SELECT pg_current_xact_id()::text::bigint")
#: The oldest transaction still open on the server, or the next id to complete when none is.
_OLDEST_OPEN: Final = text("SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint")
#: The longest pause between two looks at the oldest open transaction.
_SETTLE_PAUSE_CAP_SECONDS: Final = 1.0


async def _snapshot_bound(database: Database, statement: TextClause) -> int:
    """One bound of the server's current snapshot, read in a transaction of its own."""
    async with database.reading() as session:
        return int((await (await session.connection()).execute(statement)).scalar_one())


async def _settled(database: Database, *, within: float) -> str | None:
    """``None`` once every transaction open on the server when it was called has ended, else why not.

    A project's or warehouse's grant is written inside the transaction that writes its row, so a census read while such
    a create runs counts a grant whose row has not committed. Every such transaction wrote its row before its grant, so
    it holds an id below the horizon taken here; once the oldest open transaction is past it, each has committed or rolled
    back and its row reads as it ended. No door's write outlives ``within``, the catalog's request deadline, so a
    transaction open longer is not a create the sweep can wait out; the snapshot spans the server, whose other databases'
    transactions count too, which the bound also covers.
    """
    try:
        horizon = await _snapshot_bound(database, _HORIZON)
        deadline = monotonic() + within
        pause = 0.05
        while await _snapshot_bound(database, _OLDEST_OPEN) <= horizon:
            if (left := deadline - monotonic()) <= 0:
                return (
                    f"registry:cutoff: a transaction open on the catalog's database when the grant census was read was still open "
                    f"{within:g} s later, so the rows it may write could not be read as they end"
                )
            await asyncio.sleep(min(pause, left))
            pause = min(pause * 2, _SETTLE_PAUSE_CAP_SECONDS)
    except Exception as exc:
        log.warning("reconcile_source_unavailable", extra={"source": "registry:cutoff", "error": str(exc)}, exc_info=exc)
        return _reason("registry:cutoff", exc)
    return None


async def _scan_manifests(sources: Sources, *, roots: list[str], storage_options: StorageOptions) -> None:
    """Read every root's ``__manifest`` for its top-level namespaces and its tables, into ``sources``."""
    scanned, sources.namespaces_error = await _read_blocking("catalog:namespaces", _top_level_namespaces_across, roots, storage_options)
    if scanned is not None:
        sources.namespaces, unreadable_roots = scanned
        sources.incomplete.extend(IncompleteScan(source=f"catalog:namespaces:{root}", reason=reason) for root, reason in unreadable_roots)
    # THE SAME ROOTS, read for their TABLE rows. One more pass over a manifest the scan above already opened is
    # affordable, and the alternative — deriving tables from the namespace scan — cannot work: that one trims every
    # id to its leading segment.
    scanned_tables, sources.tables_error = await _read_blocking("catalog:tables", _tables_across, roots, storage_options)
    if scanned_tables is not None:
        sources.tables, unreadable_table_roots, sources.table_locations = scanned_tables
        sources.incomplete.extend(IncompleteScan(source=f"catalog:tables:{root}", reason=reason) for root, reason in unreadable_table_roots)


async def load_sources(
    *,
    grants: GrantCensusReader | None,
    database: Database,
    namespace_root: str,
    storage_options: StorageOptions,
    bucket_client: Any,  # noqa: ANN401 — the S3 client, which boto3 builds dynamically
    settle_seconds: float,
) -> Sources:
    """Read every source, in the order the catalog's doors write, so a record written during the sweep is never treated
    as missing. Nothing here raises.

    1. **The projects and warehouses standing before the evidence.** A project is unreferenced only if its row had
       committed before the census was read; the warehouses name every root the manifests are read on.
    2. **The manifests.** A table's row and its grant are written before a manifest names it, so a table the manifests
       name has a grant the census, read after, counts.
    3. **The evidence: the grant census and the bucket listing**, together. A bucket younger than ``settle_seconds``, the
       catalog's request deadline, is left to the next sweep (:func:`_list_bucket_names`).
    4. **The cutoff** (:func:`_settled`): every transaction open when the census was read has ended, so a grant counted in
       it whose row's transaction was open reads with its row.
    5. **The rows the evidence is subtracted from**: projects, warehouses, the trash and every table's row, together, then
       the namespaces' rows and the namespaces the indexes of those warehouses' roots record (:func:`_standing_namespaces`),
       whose complement is a candidate the catalog judges again.
       Past the cutoff's bound they are not read, and the categories subtracted from them are unavailable.
    """
    sources = Sources()
    (before, sources.projects_before_error), (sources.warehouses_scanned, sources.warehouses_scanned_error) = await asyncio.gather(
        _registry_rows("registry:projects", database, standing_projects),
        _registry_rows("registry:warehouses", database, standing_warehouses),
    )
    sources.projects_before = None if before is None else {record.id for record in before}
    if sources.warehouses_scanned is None:
        sources.namespaces_error = sources.tables_error = sources.warehouses_scanned_error
    else:
        # EVERY root, not just the shared one (diff2 F3.3).
        warehouse_roots = sorted({record.root_uri for record in sources.warehouses_scanned})
        await _scan_manifests(sources, roots=[namespace_root, *(r for r in warehouse_roots if r != namespace_root)], storage_options=storage_options)
    (sources.tuples, sources.tuples_error), (sources.buckets, sources.buckets_error) = await asyncio.gather(
        _fga_source(sources, grants), _bucket_source(sources, bucket_client, settle_seconds=settle_seconds)
    )
    if (unsettled := await _settled(database, within=settle_seconds)) is not None:
        sources.project_records_error = sources.warehouse_records_error = sources.trash_error = sources.uuids_error = sources.namespace_uuids_error = unsettled
        return sources
    (
        (sources.project_records, sources.project_records_error),
        (sources.warehouse_records, sources.warehouse_records_error),
        (sources.trash, sources.trash_error),
        (rows, sources.uuids_error),
    ) = await asyncio.gather(
        _registry_rows("registry:projects", database, standing_projects),
        _registry_rows("registry:warehouses", database, standing_warehouses),
        _registry_rows("registry:trash", database, trash.every),
        _registry_rows("rows:tables", database, table_rows.every_table),
    )
    if rows is not None:
        sources.row_uuids = {row.uuid for row in rows}
        if sources.table_locations is not None:
            sources.table_uuids = _uuids_of(sources.table_locations, rows)
    sources.namespace_uuids, sources.namespace_uuids_error = await _standing_namespaces(
        sources, database, namespace_root=namespace_root, storage_options=storage_options
    )
    claimed = {record.bucket for record in sources.warehouse_records or []}
    if unclaimed := [bucket for bucket in sources.young_buckets if bucket not in claimed]:
        reason = f"made within the catalog's request deadline and claimed by no warehouse yet, so a create may still be writing the row that claims them; the next sweep judges them: {', '.join(unclaimed)}"
        sources.incomplete.append(IncompleteScan(source="storage:buckets", reason=reason))
    return sources


async def _standing_namespaces(
    sources: Sources, database: Database, *, namespace_root: str, storage_options: StorageOptions
) -> tuple[set[str] | None, str | None]:
    """The uuids of the namespaces that stand, read after the census: those the indexes record and those whose row keeps
    their grants (``governed_objects.NamespaceRow.keeps_its_grants``); or ``None`` and why they could not be read whole.

    One read of the rows and one of the indexes. What is left out of both is a CANDIDATE ghost, never a verdict: a door may
    move a namespace between the two reads, and the catalog's ghost door judges each candidate again under a claim on its
    row that no such door can move it around (``catalog.services.namespace_judgements``), so a candidate this reading
    misjudges is kept there. Every root the warehouses read after the census name is read, and one that cannot be, or a
    namespace recording no uuid, makes the reading unavailable rather than short. The index is opened on an evidence
    session (``lance_session.fresh_session``).
    """
    if sources.warehouse_records is None:
        return None, sources.warehouse_records_error
    rows, error = await _registry_rows("rows:namespaces", database, governed_objects.namespace_rows)
    if rows is None:
        return None, error
    roots = list(dict.fromkeys(root.rstrip("/") for root in [namespace_root, *(record.root_uri for record in sources.warehouse_records)]))
    recorded, error = await _read_blocking(
        "catalog:namespace_index", partial(namespace_index.recorded_namespaces, session=fresh_session()), roots, storage_options
    )
    if recorded is None:
        return None, error
    if recorded.unidentified:
        return None, f"catalog:namespace_index: namespaces carrying no uuid, whose grants cannot be told apart: {', '.join(recorded.unidentified)}"
    return set(recorded.by_uuid) | {uuid for uuid, row in rows.items() if row.keeps_its_grants}, None


def _uuids_of(registered: dict[str, tuple[str, str | None]], rows: list[table_rows.TableRow]) -> dict[str, str]:
    """Each live table's uuid, read off the row holding its location ([[LH-524]]).

    The objects OpenFGA holds a table's grants on are keyed by these, so they are what the store's objects are compared
    with: a table the manifest names is the uuid of the row holding its location.
    """
    # By the location, whichever name the row holds: a rename landing mid-scan hands the row to the table's new name, and
    # the table is still the uuid's.
    by_path = {row.path: row.uuid for row in rows}
    live: dict[str, str] = {}
    for table, (root, location) in registered.items():
        if location and (uuid := by_path.get(table_rows.claimed_path(_resolved(root, location)))) is not None:
            live[table] = uuid
    return live


def _by_type(sources: Sources, object_type: str) -> dict[str, int]:
    """``{object_id: tuple_count}`` for one object type out of the single whole-store scan."""
    return (sources.tuples.counts_by_type.get(object_type, {}) if sources.tuples else {}) or {}


def _first(*reasons: str | None) -> str | None:
    """The first source failure among a category's inputs — the reason that category cannot be checked.

    ORDER IS POLICY, not presentation. When two of a category's inputs are down at once this picks
    which outage the report names, so two categories reading the SAME pair of sources must list that
    pair in the SAME order or the report explains one outage two different ways depending on which
    line the reader looks at (MAINT-10 — it did: `unreferenced_projects` listed the registry first
    while `ghost_projects` listed the tuple scan first). The shared
    orders now live in the named tuples below rather than being retyped per category.
    """
    return next((reason for reason in reasons if reason), None)


def _run_category[Finding](
    report: ReconcileReport,
    category: str,
    *,
    inputs: tuple[str | None, ...],
    detect: Callable[[], list[Finding]],
) -> list[Finding]:
    """Run ONE detector, or record why its inputs could not be read — the seven-times-repeated shape.

    Every category in :func:`build_report` had this block written out in full: the `_first` guard, the
    `CategoryUnavailable` append, the detector call, the assignment and the `counts` line. Five of the
    seven differed only in the names, and the two that differed in anything else differed by MISTAKE
    (see `_first`). Returning the findings rather than assigning them keeps each category's typed
    field explicit at the call site — a `setattr` by category name would collapse the repetition and
    the type checking with it.

    UNAVAILABLE deliberately leaves the category OUT of ``counts``: a 0 there would read as "checked,
    nothing found", which is the one thing this report must never print about a store it could not read.
    """
    if (reason := _first(*inputs)) is not None:
        report.unavailable.append(CategoryUnavailable(category=category, reason=reason))
        return []
    findings = detect()
    report.counts[category] = len(findings)
    return findings


def build_report(
    sources: Sources,
    *,
    served: Mapping[str, str],
    platform_buckets: set[str],
) -> ReconcileReport:
    """Run every detector whose inputs are present; record the rest as unavailable or skipped.

    ``served`` is the warehouse each scanned root serves (:func:`served_by_root`), read off the warehouses whose roots were
    scanned (``sources.warehouses_scanned``).
    """
    report = ReconcileReport(checked_at=datetime.now(UTC).isoformat(), incomplete=list(sources.incomplete))
    project_ids = {record.id for record in sources.project_records or []}
    warehouse_ids = {record.id for record in sources.warehouse_records or []}
    # The shared input orders, named once. Three categories read the tuple scan and the project
    # registry; three read the warehouse registry. Naming them is what stops a fourth category from
    # quietly introducing a fourth opinion about which outage to report.
    tuples_and_projects = (sources.tuples_error, sources.project_records_error)
    tuples_and_warehouses = (sources.tuples_error, sources.warehouse_records_error)

    report.ghost_projects = _run_category(
        report,
        "ghost_projects",
        inputs=tuples_and_projects,
        detect=lambda: _ghosts("project", _by_type(sources, "project"), record_ids=project_ids),
    )
    report.ghost_warehouses = _run_category(
        report,
        "ghost_warehouses",
        inputs=tuples_and_warehouses,
        detect=lambda: _ghosts("warehouse", _by_type(sources, "warehouse"), record_ids=warehouse_ids),
    )
    report.unreferenced_projects = _run_category(
        report,
        "unreferenced_projects",
        # The rows before the census join the guard: a project is unreferenced only if its row stood before the census
        # was read and still stands, since a create commits its row with its grant (:func:`load_sources`).
        inputs=(*tuples_and_projects, sources.projects_before_error),
        detect=lambda: _unreferenced_projects(project_ids & (sources.projects_before or set()), _by_type(sources, "project")),
    )

    # The warehouses read before the scan join the guard: they ENUMERATE the roots scanned and name the warehouse each
    # serves, so a warehouse that ends after its root was read is judged as it stood when its manifest was read.
    report.unreachable_namespaces = _run_category(
        report,
        "unreachable_namespaces",
        inputs=(sources.namespaces_error, sources.warehouses_scanned_error),
        detect=lambda: _unreachable_namespaces(sources.namespaces or [], served),
    )

    report.ghost_tables = _run_category(
        report,
        "ghost_tables",
        # A table is the uuid of its row ([[LH-524]]), which stands from the door that brings the table into being, before
        # its grant is written and a manifest names it, until its trash is purged ([[LH-516]]): a grant on a uuid no row
        # holds is a ghost's, as the catalog's revoke judges it. Without the tuple scan every table reads as ghostly, and
        # without the rows every grant does.
        inputs=(sources.tuples_error, sources.uuids_error),
        detect=lambda: _ghosts("table", _by_type(sources, "table"), record_ids=sources.row_uuids or set()),
    )
    report.ghost_namespaces = _run_category(
        report,
        "ghost_namespaces",
        # A namespace is the uuid its index row carries, and its grants are written before that row: a census-counted uuid
        # no index records and no row keeps is a ghost's, as the catalog's revoke judges it, and one a create is still
        # writing is kept by the catalog's judgement of its filing, which this report does not read.
        inputs=(sources.tuples_error, sources.namespace_uuids_error),
        detect=lambda: _ghosts("namespace", _by_type(sources, "namespace"), record_ids=sources.namespace_uuids or set()),
    )
    report.ungoverned_tables = _run_category(
        report,
        "ungoverned_tables",
        # The tuple scan joins the guard: without it every table reads as ungoverned, which would turn
        # an OpenFGA outage into a report naming the whole estate as drift.
        inputs=(sources.tables_error, sources.tuples_error, sources.uuids_error),
        detect=lambda: _ungoverned_tables(sources.tables or [], sources.table_uuids or {}, _by_type(sources, "table")),
    )

    report.orphan_buckets = _run_category(
        report,
        "orphan_buckets",
        inputs=(sources.buckets_error, sources.warehouse_records_error),
        detect=lambda: _orphan_buckets(sources.buckets or [], claimed={record.bucket for record in sources.warehouse_records or []}, platform=platform_buckets),
    )
    report.orphaned_trash = _run_category(
        report,
        "orphaned_trash",
        inputs=(sources.trash_error, sources.warehouse_records_error),
        detect=lambda: _orphaned_trash(sources.trash or [], claimed={record.bucket for record in sources.warehouse_records or []} | platform_buckets),
    )

    # `total` is the PURGE GATE, not the drift count — every category stays in `counts` and is still
    # reported. See `NON_GATING_CATEGORIES` for why these two are reported without gating.
    report.total = sum(count for name, count in report.counts.items() if name not in NON_GATING_CATEGORIES)
    return report


_UNWALKED = "this run walks no storage: the hourly audit compares the stores and leaves the bucket walk to the daily scan"
#: The categories only the storage walk finds. A report that skipped them saw no bucket, so it carries none of the walk's
#: ``storage:<bucket>`` notes either, and the purge's gate refuses it (:func:`maintenance.services.purge.report_is_clean`).
WALK_CATEGORIES: Final = ("unregistered_datasets", "absent_datasets")


def _scannable_buckets(report: ReconcileReport, settings: MaintenanceStore, sources: Sources) -> list[str]:
    """Every bucket the storage walk lists: the configured list PLUS every registered warehouse.

    A bucket is created by an API CALL at runtime, so every tenant provisioned since the last config edit is
    invisible to the configured list alone (#81): a walk of that list would report no unregistered dataset for them, and
    a zero in a drift report is read as "checked and clean".

    Reuses the registry :func:`load_sources` ALREADY loaded rather than reading it again. Two reads would
    be two answers — the second could disagree with the one `orphan_buckets` and `orphaned_trash`
    were computed from, and a report whose categories disagree about which warehouses exist is worse
    than one that is merely incomplete.

    The FAILURE posture differs from a pass's deliberately. A pass logs a warning and degrades
    to the configured list, which is exactly its old behaviour and costs only a maintenance cycle. A
    REPORT may not do that: an unreadable registry means buckets nobody looked at, so it is recorded
    as an IncompleteScan. "A 0 that means 'we did not look' is the one number this report must never
    print" is this section's own rule, and a silent degrade is precisely how that 0 gets printed.
    """
    buckets = list(settings.sweep_buckets)
    if sources.warehouse_records_error is not None:
        report.incomplete.append(
            IncompleteScan(
                source="registry:warehouses",
                reason=f"warehouse registry unreadable, so any bucket outside the configured list went UNSCANNED: {sources.warehouse_records_error}",
            )
        )
        return buckets
    for record in sources.warehouse_records or []:
        # Deactivated warehouses are still WALKED, unlike a table's pass, which skips them. Reporting is
        # not rewriting: a quarantined tenant's unregistered datasets are exactly what an operator wants
        # named before deciding whether to offboard it, and naming them changes nothing on disk.
        if record.bucket not in buckets:
            buckets.append(record.bucket)
    return buckets


def _registration_drift(report: ReconcileReport, sources: Sources, datasets: list[tuple[str, str]], *, walked_buckets: list[str]) -> None:
    """Both directions of catalog-vs-storage disagreement, from the walk's findings and the manifest.

    [[LH-176]] finds bytes no catalog record names; [[LH-192]] a record whose location holds no bytes.
    One function because they are the same comparison from opposite ends and must not be able to
    disagree about which datasets were discovered.

    GUARDED ON THE TABLE LISTING AND THE TRASH INDEX: both findings are an ABSENCE from one of the two
    sets, so a catalog read failure would otherwise report every dataset in the estate as unregistered,
    and an unread trash index every table in the trash ([[LH-319]]).

    Measured 2026-09-19: an unknown dataset's files were counted while no category said the dataset was
    unknown. Measured 2026-09-22: `bronze$events` answered `describe` 200 at a location holding nothing,
    over a clean report.
    """
    if (unread := _first(sources.tables_error, sources.trash_error)) is not None:
        # The same comparison read from both sides: an unread input makes both answers unknown, not one.
        report.unavailable.extend(CategoryUnavailable(category=category, reason=unread) for category in ("unregistered_datasets", "absent_datasets"))
        return
    trashed = {record.location for record in (sources.trash or []) if record.location}
    report.unregistered_datasets = _unregistered_datasets(
        discovered=[uri for uri, _key in datasets],
        names=_manifest_names(sources.table_locations or {}),
        # A dropped table's bytes are still on disk under the record that names them.
        trashed=trashed,
    )
    report.counts["unregistered_datasets"] = len(report.unregistered_datasets)
    # FILTERED TO THE BUCKETS ACTUALLY WALKED — which is what `discover_datasets` was POINTED at,
    # never what it happened to find. Derived from the findings, an EMPTY bucket would drop its own
    # absences to "unknown", making the same missing record a finding next to one live dataset and
    # not a finding alone: emptiness is the strongest evidence of absence there is.
    walked = {f"s3://{bucket}" for bucket in walked_buckets}
    candidates = _absent_datasets(
        registered=sources.table_locations or {},
        discovered={uri.rstrip("/") for uri, _key in datasets},
        trashed=trashed,
    )
    report.absent_datasets = [f for f in candidates if any(f.location.startswith(f"{prefix}/") for prefix in walked)]
    report.counts["absent_datasets"] = len(report.absent_datasets)
    # Outside every walked bucket is UNKNOWN, not clean; dropping it is how a detector reports zero
    # for an estate it only partly saw.
    for finding in candidates:
        if finding not in report.absent_datasets:
            report.incomplete.append(
                IncompleteScan(
                    source="catalog:tables",
                    reason=f"{finding.table} is registered at {finding.location}, outside every scanned bucket — its bytes were not looked for",
                )
            )


def _skip_walk(report: ReconcileReport) -> None:
    """Say that this run walked no storage: both of the walk's categories are SKIPPED with the reason, never a zero,
    since a 0 that means "we did not look" is the one number this report must never print."""
    report.skipped.extend(CategorySkipped(category=category, reason=_UNWALKED) for category in WALK_CATEGORIES)


def _walk_storage(report: ReconcileReport, settings: MaintenanceStore, sources: Sources) -> None:
    """Walk every bucket for its datasets and attach the two registration categories, or say why they are absent.

    The walk lists directories, about two requests per directory, so it grows with the estate: the daily scan runs it
    and the hourly audit does not (:func:`_skip_walk`). What is inside each dataset (its unreferenced files) is no part
    of this report.

    Every storage call is guarded, like every other source in this module: a drift report that 500s on one bad store
    tells you nothing about the other categories. A failure is UNAVAILABLE with the reason, or a ``storage:<bucket>``
    note in ``incomplete``, and both block the purge (:func:`maintenance.services.purge.report_is_clean`).
    """
    buckets = _scannable_buckets(report, settings, sources)
    try:
        fs, _ = fs_and_base(f"s3://{settings.s3_bucket}", settings.storage_options())
    except Exception as exc:  # noqa: BLE001 — any storage failure degrades the walk's categories, never the report
        reason = f"object storage unreachable: {exc}"
        report.unavailable.extend(CategoryUnavailable(category=category, reason=reason) for category in WALK_CATEGORIES)
        report.incomplete.extend(
            IncompleteScan(source=f"storage:{bucket}", reason=f"the bucket walk could not open object storage: {exc}") for bucket in buckets
        )
        return
    datasets: list[tuple[str, str]] = []
    #: The buckets discovery REACHED, as opposed to the ones it was asked for — a bucket whose listing
    #: raised is not evidence about anything registered into it.
    walked_buckets: list[str] = []
    for bucket in buckets:
        try:
            found = discover_datasets(fs, bucket, max_depth=settings.discovery_max_depth)
        except Exception as exc:
            # One bucket's walk, never the others': it is reported incomplete, which holds the purge.
            log.warning("reconcile_bucket_discovery_failed", extra={"bucket": bucket}, exc_info=exc)
            report.incomplete.append(IncompleteScan(source=f"storage:{bucket}", reason=f"dataset discovery failed: {exc}"))
            continue
        walked_buckets.append(bucket)
        datasets.extend((uri, uri.removeprefix("s3://")) for uri in found.uris)
        # The depth bound is a REAL gap in coverage, so it becomes a real incomplete-scan note: a
        # dataset nested deeper than the walk reaches was never seen, and `report_is_clean` — the
        # gate the #79 purge waits on — must not certify an estate whose datasets we only partly saw.
        for prefix in found.truncated:
            report.incomplete.append(IncompleteScan(source=f"storage:{bucket}", reason=f"depth limit reached at {prefix} — datasets under it were not walked"))
    _registration_drift(report, sources, datasets, walked_buckets=walked_buckets)


class Reconciled(BaseModel):
    """A drift report and the stores it was built from, for a caller that acts on the snapshot the report saw. The
    tuple rebuild is that caller: it writes grants a registry record justifies, and a second load of a live control root
    could name a record the report never saw."""

    report: ReconcileReport
    sources: Sources


async def reconcile(
    settings: MaintenanceSettings,
    grants: GrantCensusReader | None = None,
    *,
    database: Database,
    control_root: str | None = None,
    namespace_root: str | None = None,
    platform_buckets: Iterable[str] | None = None,
    bucket_client: Any = None,
) -> Reconciled:
    """The hourly audit's drift report: the three stores compared, and no storage walked. Deletes nothing; mutates
    nothing.

    ``grants`` reads the store's grant census through the catalog (``None`` → the two ghost categories and
    ``unreferenced_projects`` report unavailable rather than silently empty). ``bucket_client`` is an S3 client (``None`` → one
    is built from maintenance's own credentials). ``control_root`` defaults to the catalog's control root
    (``settings.resolved_control_root``), the one place the project and warehouse records live; ``namespace_root`` to
    the primary lakehouse bucket, the estate's own root, which serves the estate's own warehouse.

    The walk's two categories are skipped, not zero (:func:`_skip_walk`), so the purge's gate refuses this report.
    """
    found = await _compare_stores(
        settings,
        grants,
        database=database,
        control_root=control_root,
        namespace_root=namespace_root,
        platform_buckets=platform_buckets,
        bucket_client=bucket_client,
    )
    _skip_walk(found.report)
    _publish(found.report)
    return found


async def reconcile_walking(
    settings: MaintenanceSettings,
    grants: GrantCensusReader | None = None,
    *,
    database: Database,
    control_root: str | None = None,
    namespace_root: str | None = None,
    platform_buckets: Iterable[str] | None = None,
    bucket_client: Any = None,
) -> Reconciled:
    """The daily scan's drift report: the three stores compared, then every bucket listed for its datasets
    (:func:`_walk_storage`). Deletes nothing; mutates nothing."""
    found = await _compare_stores(
        settings,
        grants,
        database=database,
        control_root=control_root,
        namespace_root=namespace_root,
        platform_buckets=platform_buckets,
        bucket_client=bucket_client,
    )
    # Blocking S3 IO, so it goes to the threadpool like every other read here.
    await run_in_threadpool(_walk_storage, found.report, settings, found.sources)
    _publish(found.report)
    return found


async def _compare_stores(
    settings: MaintenanceSettings,
    grants: GrantCensusReader | None,
    *,
    database: Database,
    control_root: str | None,
    namespace_root: str | None,
    platform_buckets: Iterable[str] | None,
    bucket_client: Any,  # noqa: ANN401 — the S3 client, which boto3 builds dynamically
) -> Reconciled:
    """Read the registries, the catalog's listing, the grant census and the bucket list once, and report where they
    disagree."""
    resolved_control_root = control_root or settings.resolved_control_root
    resolved_namespace_root = namespace_root or f"s3://{settings.s3_bucket}"
    storage_options = settings.storage_options()
    own_client: S3Client | None = None
    if bucket_client is None and on_s3(resolved_namespace_root):
        # The storage seam's client for maintenance's own options: signed by the whole credential in force (a session's
        # access key signs only beside its token), at the options' endpoint and region, never by the ambient chain.
        bucket_client = own_client = object_client(storage_options)

    # `settings.platform_buckets`, not `sweep_buckets`: the swept set alone omits infrastructure the
    # estate creates for ITSELF and never governs — `rask-observability` (GreptimeDB's object store,
    # created by the chart's own mkbucket job) was reported as an orphan bucket on every tick, which is a
    # finding no operator can ever clear and which therefore held the drift total permanently above zero.
    platform = {b for b in (platform_buckets if platform_buckets is not None else settings.platform_buckets) if b}
    for uri in (resolved_control_root, resolved_namespace_root):
        if (bucket := _bucket_of(uri)) is not None:
            platform.add(bucket)

    try:
        sources = await load_sources(
            grants=grants,
            database=database,
            namespace_root=resolved_namespace_root,
            storage_options=storage_options,
            bucket_client=bucket_client,
            settle_seconds=settings.catalog_request_deadline_s,
        )
    finally:
        # The one read that uses the client is done; a client this run built is closed with it, its connections with it.
        if own_client is not None:
            own_client.close()
    report = build_report(
        sources,
        served=served_by_root(sources.warehouses_scanned or [], namespace_root=resolved_namespace_root, estate_warehouse=settings.estate_warehouse),
        platform_buckets=platform,
    )
    return Reconciled(report=report, sources=sources)


def _publish(report: ReconcileReport) -> None:
    """Record the finished report on the drift gauge and in the log, which read one dict a line apart."""
    # ON THE WIRE, not just in a log line. This report gates the purge and answers whether the estate's
    # storage state is understood; a number only a reader of pod logs can see is one no alert can fire
    # on. Best-effort — a telemetry failure must never fail the reconcile that produced the finding.
    #
    # AFTER THE WALK, which is the whole point of its position. `build_report` compares three STORES;
    # `_walk_storage` then attaches the categories that read STORAGE (`unregistered_datasets`,
    # `absent_datasets`). A gauge recorded inside `build_report` carries fewer categories than
    # the log — measured live 2026-09-24, with `absent_datasets=9` non-zero, blocking the trash purge,
    # and reaching no series any alert could fire on.
    try:
        metrics.record_drift(report.counts)
    except Exception as exc:  # noqa: BLE001 — reporting about a report must not outrank it
        log.warning("drift_metric_not_recorded", extra={"error": f"{type(exc).__name__}: {exc}"})
    log.info(
        "reconcile_report",
        extra={
            "total": report.total,
            "counts": report.counts,
            "unavailable": [u.category for u in report.unavailable],
            "incomplete": len(report.incomplete),
        },
    )
