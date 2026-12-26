"""Reports where OpenFGA, the catalog and object storage disagree about which projects, warehouses and tables exist.

It only reads what it compares, and writes nothing but the report's counts (`maintenance.services.drift_counts`). The
purge deletes bytes on the strength of this report, so whatever could not be read or was read in part must be said in it:
a zero that means "not looked at" would let the purge run on an estate nobody checked.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, Final, Literal, Protocol

import pyarrow.fs as pafs
from fastapi.concurrency import run_in_threadpool
from lance_namespace import LanceNamespaceError
from pydantic import BaseModel, Field
from sqlalchemy import TextClause, text
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import Database
from lakehouse.governed.fga_model import container_relation
from lakehouse.lancekit.base_refs import decoded_path, normalise
from lakehouse.lancekit.lance_session import fresh_session, open_dataset
from lakehouse.lancekit.manifest_ids import catalog_id
from lakehouse.maintenance_doors import GrantCensusResponse
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import control_prefixes, governed_objects, namespace_index, table_rows, trash
from lakehouse.records.project_records import ProjectRecord, standing_projects
from lakehouse.records.trash import TrashKind, TrashRecord
from lakehouse.records.warehouse_records import WarehouseRecord, standing_warehouses
from lakehouse.storage.objectfs import fs_and_base
from lakehouse.storage.options import StorageOptions, object_client, on_s3
from lakehouse.storage.uri import split_s3_uri
from maintenance.core.config import MaintenanceSettings, MaintenanceStore, shared_lance_session
from maintenance.services.discovery import discover_datasets
from maintenance.services.drift_counts import put_counts
from maintenance.services.naming import TableIds


if TYPE_CHECKING:
    from lakehouse.storage.client import S3Client


log = logging.getLogger(__name__)

#: One of the two tuples that link an object to its container, by its relation: the object's own, or the container's `child`.
type LinkHalf = Literal["parent", "project", "child"]


#: A root's index of its namespaces and tables. The purge reads the same one before it deletes: from a wrong path it would
#: find no live table and delete them all.
MANIFEST_DIR = control_prefixes.NAMESPACE_INDEX
_MANIFEST_NAMESPACE_TYPE = "namespace"
_MANIFEST_TABLE_TYPE = "table"

#: The drift categories, in report order.
CATEGORIES: tuple[str, ...] = (
    "ghost_projects",
    "ghost_warehouses",
    "unreferenced_projects",
    "untenanted_warehouses",
    "unreachable_namespaces",
    "orphan_buckets",
    "orphaned_trash",
    "ghost_tables",
    "ghost_namespaces",
    "ungoverned_tables",
    "unlinked_objects",
    "unregistered_datasets",
    "absent_datasets",
)

#: Categories that are reported and counted but left out of `total`, so a finding in one does not stop the purge. None of
#: them can change which bytes the purge deletes, and some cannot be cleared by any request, which would stop it for good.
NON_GATING_CATEGORIES: frozenset[str] = frozenset(
    {
        "untenanted_warehouses",
        "unreachable_namespaces",
        "ungoverned_tables",
        "orphaned_trash",
        "ghost_tables",
        "ghost_namespaces",
        "unlinked_objects",
        "unregistered_datasets",
        "absent_datasets",
    }
)


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


class AbsentDataset(BaseModel):
    """A table the catalog records at a location that holds no bytes."""

    table: str
    root: str
    #: Absolute, even where the catalog records it relative to the root.
    location: str


class GhostObject(BaseModel):
    """An object that holds grants in OpenFGA and that the catalog has no record of."""

    kind: str
    id: str
    fga_object: str
    #: How many grants it holds.
    tuples: int


class UnreferencedProject(BaseModel):
    """A project no one holds a grant on, so no one can administer or delete it."""

    id: str


class UntenantedWarehouse(BaseModel):
    """A warehouse that lost the link to its project in OpenFGA, or a half of it.

    Without its own `project` tuple nothing granted on the project reaches it. Without the project's `child` tuple nobody
    sees the project for holding something in the warehouse.
    """

    id: str
    #: The project its row names.
    project: str
    #: The halves of the link that are missing.
    missing: list[LinkHalf]


class UnreachableNamespace(BaseModel):
    """A top-level namespace recorded on a root that serves another warehouse, so no name reaches it.

    A name's first segment is its warehouse, and each warehouse is served from its own root. Everything recorded beneath
    the namespace is out of reach too.
    """

    namespace: str
    #: The root whose index records it.
    root: str


class UnregisteredDataset(BaseModel):
    """A dataset on storage that no catalog record names. Its rows are real: register it, never delete it."""

    location: str


class UngovernedTable(BaseModel):
    """A table that holds no tuple at all in OpenFGA, so every request on it is refused, its creator's included.

    The repair writes its link back, and its container's readers read it again. A grant made on the table itself is not
    restored: somebody has to make it again.
    """

    table: str
    #: The root whose index records it.
    root: str
    #: `None` when the table has no uuid. No tuple can then name it, and it is only reported.
    fga_object: str | None = None
    #: The object of the namespace that its name says it is in. `None` when that namespace was not read, or a request is
    #: changing the table; the repair then does not ask for its link.
    container: str | None = None
    #: The halves of the link that are missing. The container's `child` tuple may stand, as the table does not hold it.
    missing: list[LinkHalf] = Field(default_factory=list)


class UnlinkedObject(BaseModel):
    """A table or namespace that lost the link to its container in OpenFGA, or is linked to another container.

    What is granted on its container misses it, or what is granted on the other reaches it. The link is two tuples: the
    object's `parent` names the container, and the container's `child` names the object. A table that holds no tuple at all
    lost its link too, and is reported once, as an `UngovernedTable`.
    """

    kind: Literal["table", "namespace"]
    id: str
    fga_object: str
    name: str
    #: The object of the namespace or warehouse that the name says it is in.
    container: str
    #: The halves of the link that are missing.
    missing: list[LinkHalf]
    #: Other containers that its `parent` tuples name. The repair leaves an object that has one alone.
    linked_elsewhere: list[str] = Field(default_factory=list)


class OrphanBucket(BaseModel):
    """A bucket no warehouse claims, such as one left by a warehouse deleted without a purge."""

    bucket: str


class OrphanedTrash(BaseModel):
    """A trash record in a bucket no warehouse claims any more, so the purge never reaches its bytes."""

    id: str
    uuid: str
    kind: TrashKind
    location: str


class CategoryUnavailable(BaseModel):
    """A category that could not be checked, because a source it needs did not answer."""

    category: str
    reason: str


class CategorySkipped(BaseModel):
    """A category this run did not check, because the run walks no storage. It stops the purge (`WALK_CATEGORIES`)."""

    category: str
    reason: str


class IncompleteScan(BaseModel):
    """A source that was read only in part. The categories built on it still report, and may miss findings or invent some."""

    source: str
    reason: str


class ReconcileReport(BaseModel):
    """One drift report. A category that was not checked has no entry in `counts`; its empty list does not mean clean."""

    checked_at: str
    ghost_projects: list[GhostObject] = Field(default_factory=list)
    ghost_warehouses: list[GhostObject] = Field(default_factory=list)
    unreferenced_projects: list[UnreferencedProject] = Field(default_factory=list)
    untenanted_warehouses: list[UntenantedWarehouse] = Field(default_factory=list)
    unreachable_namespaces: list[UnreachableNamespace] = Field(default_factory=list)
    ungoverned_tables: list[UngovernedTable] = Field(default_factory=list)
    unlinked_objects: list[UnlinkedObject] = Field(default_factory=list)
    ghost_tables: list[GhostObject] = Field(default_factory=list)
    ghost_namespaces: list[GhostObject] = Field(default_factory=list)
    orphan_buckets: list[OrphanBucket] = Field(default_factory=list)
    orphaned_trash: list[OrphanedTrash] = Field(default_factory=list)
    unregistered_datasets: list[UnregisteredDataset] = Field(default_factory=list)
    absent_datasets: list[AbsentDataset] = Field(default_factory=list)
    unavailable: list[CategoryUnavailable] = Field(default_factory=list)
    skipped: list[CategorySkipped] = Field(default_factory=list)
    incomplete: list[IncompleteScan] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    #: The findings that stop the purge: every count except those of `NON_GATING_CATEGORIES`.
    total: int = 0


# --------------------------------------------------------------------------- #
# Read-only source readers
# --------------------------------------------------------------------------- #


def _reason(source: str, exc: BaseException) -> str:
    return f"{source}: {type(exc).__name__}: {exc}"


async def _read_async[T](source: str, awaitable: Awaitable[T]) -> tuple[T | None, str | None]:
    """Await one source: its value, or `None` and why it failed. Never raises."""
    try:
        return (await awaitable), None
    except Exception as exc:
        log.warning("reconcile_source_unavailable", extra={"source": source, "error": str(exc)}, exc_info=exc)
        return None, _reason(source, exc)


async def _read_blocking[**P, T](source: str, fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> tuple[T | None, str | None]:
    """As `_read_async`, for a blocking call, which runs in the thread pool."""
    return await _read_async(source, run_in_threadpool(fn, *args, **kwargs))


def _top_level_namespaces(root: str, storage_options: StorageOptions) -> list[str]:
    """The top-level namespaces `root`'s index records, sorted. A root with no index yet has none.

    A namespace has no directory, so listing the root would find none.
    """
    fs, base = fs_and_base(root, storage_options)
    # Opening an index that is not there raises, which would report a new root as unreadable.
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
    """The full id and the recorded location of every table in `root`'s index, sorted. A root with no index yet has none.

    A location may be null or relative to the root (`lance_docs/ns_catalog/catalog/dir/index.md`).
    """
    fs, base = fs_and_base(root, storage_options)
    if fs.get_file_info(f"{base}/{MANIFEST_DIR}/_versions").type != pafs.FileType.Directory:
        return []
    manifest_uri = f"s3://{base}/{MANIFEST_DIR}" if on_s3(root) else f"{base}/{MANIFEST_DIR}"
    dataset = open_dataset(manifest_uri, storage_options=storage_options.in_clear(), session=shared_lance_session())
    # The spec does not promise the `location` column on an index an older writer made. Without it no location is known.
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
    """Read every root's index for its tables. A root that cannot be read is returned with why, and the others still count.

    Returns:
        `(table, root)` pairs, `(root, reason)` for each unreadable root, and each table's `(root, location)`.
    """
    found: set[tuple[str, str]] = set()
    unreadable: list[tuple[str, str]] = []
    locations: dict[str, tuple[str, str | None]] = {}
    for root in roots:
        try:
            rows = _tables(root, storage_options)
        except Exception as exc:  # noqa: BLE001 — one unreachable bucket must not stop the whole scan
            unreadable.append((root, f"{type(exc).__name__}: {exc}"))
            continue
        found |= {(name, root) for name, _location in rows}
        for name, location in rows:
            locations[name] = (root, location)
    return sorted(found), unreadable, locations


def _top_level_namespaces_across(roots: list[str], storage_options: StorageOptions) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Read every root's index for its top-level namespaces. A root that cannot be read is returned with why.

    Returns:
        `(namespace, root)` pairs, and `(root, reason)` for each unreadable root.
    """
    found: set[tuple[str, str]] = set()
    unreadable: list[tuple[str, str]] = []
    for root in roots:
        try:
            found |= {(name, root) for name in _top_level_namespaces(root, storage_options)}
        except Exception as exc:  # noqa: BLE001 — one unreachable bucket must not stop the whole scan
            unreadable.append((root, f"{type(exc).__name__}: {exc}"))
    return sorted(found), unreadable


class BucketLister(Protocol):
    """The one call the report makes on an S3 client."""

    def list_buckets(self) -> Mapping[str, object]: ...


class _BucketListing(BaseModel):
    """The buckets of one listing, those too young to judge apart, and why it is not the whole list when it is not."""

    names: list[str]
    young: list[str]
    truncation: str | None


def _list_bucket_names(client: BucketLister, *, settled_before: datetime) -> _BucketListing:
    """Every bucket the credentials can see, sorted, with those made at or after `settled_before` apart.

    A warehouse's create makes its bucket before it writes the row that claims it, so a young bucket may still be claimed.
    A bucket the store gives no creation date is judged like an old one.
    """
    response = client.list_buckets()
    names: list[str] = []
    young: list[str] = []
    listed = response.get("Buckets")
    for bucket in listed if isinstance(listed, list) else []:
        if not isinstance(bucket, dict) or not (name := bucket.get("Name")):
            continue
        made = bucket.get("CreationDate")
        (young if isinstance(made, datetime) and made >= settled_before else names).append(str(name))
    truncated = response.get("ContinuationToken") or response.get("NextContinuationToken") or response.get("IsTruncated")
    truncation = f"ListBuckets returned a continuation cursor — these {len(names) + len(young)} bucket(s) are ONE PAGE, not the estate" if truncated else None
    return _BucketListing(names=sorted(names), young=sorted(young), truncation=truncation)


# --------------------------------------------------------------------------- #
# The detectors
# --------------------------------------------------------------------------- #


def _ghosts(kind: str, tuple_counts: Mapping[str, int], *, record_ids: set[str]) -> list[GhostObject]:
    """The objects of `kind` that hold grants and are not in `record_ids`."""
    return [
        GhostObject(kind=kind, id=obj_id, fga_object=f"{kind}:{obj_id}", tuples=count)
        for obj_id, count in sorted(tuple_counts.items())
        if obj_id not in record_ids
    ]


def _unreferenced_projects(record_ids: set[str], tuple_counts: Mapping[str, int]) -> list[UnreferencedProject]:
    return [UnreferencedProject(id=project_id) for project_id in sorted(record_ids) if not tuple_counts.get(project_id)]


def _untenanted_warehouses(sources: Sources) -> list[UntenantedWarehouse]:
    """The warehouses that stood both before and after the census and lack a half of the link to their project in it.

    One being deleted is left out: its delete revokes the link before it ends the row.
    """
    before = {record.id for record in sources.warehouses_scanned or []}
    return [
        UntenantedWarehouse(id=record.id, project=record.project, missing=missing)
        for record in sources.warehouse_records or []
        if record.id in before and not record.is_being_deleted and (missing := _missing_halves(sources, f"warehouse:{record.id}", f"project:{record.project}"))
    ]


def _trashed_keys(trashed: Iterable[str]) -> set[str]:
    """The store keys of the trashed locations.

    A trash record holds a URL, whose table name is percent-encoded, while a listing and the index hold the decoded name.
    """
    return {decoded_path(location) for location in trashed}


def _unregistered_datasets(*, discovered: Iterable[str], names: TableIds, trashed: set[str]) -> list[UnregisteredDataset]:
    """The discovered datasets that are no table's, no table's branch and not in the trash."""
    in_trash = _trashed_keys(trashed)
    unnamed = {uri.rstrip("/") for uri in discovered if normalise(uri) not in in_trash and names.table_of(uri) is None}
    return [UnregisteredDataset(location=location) for location in sorted(unnamed)]


def _manifest_names(registered: dict[str, tuple[str, str | None]]) -> TableIds:
    """The tables the indexes record, by location."""
    return TableIds(by_location={normalise(_resolved(root, location)): table for table, (root, location) in registered.items() if location})


def _resolved(root: str, location: str) -> str:
    """A recorded location made absolute: one with no scheme is relative to the root that records it."""
    return location if "://" in location else f"{root.rstrip('/')}/{location.lstrip('/')}"


def _absent_datasets(*, registered: dict[str, tuple[str, str | None]], discovered: set[str], trashed: set[str]) -> list[AbsentDataset]:
    """The recorded tables whose location is not among the `discovered` datasets, those in the trash left out.

    A table with no location is only declared and has no storage yet, so it is no finding.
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


def _ungoverned_tables(sources: Sources) -> list[UngovernedTable]:
    """The tables that hold no tuple, those without a uuid among them."""
    uuids, governed = sources.table_uuids or {}, _by_type(sources, "table")
    settled, containers = sources.settled_tables or {}, _namespace_objects(sources)
    findings: list[UngovernedTable] = []
    for table, root in sorted(sources.tables or []):
        uuid = uuids.get(table)
        if uuid is None:
            findings.append(UngovernedTable(table=table, root=root))
        elif not governed.get(uuid):
            obj = f"table:{uuid}"
            container = containers.get(table.rpartition(CATALOG_DELIMITER)[0]) if settled.get(uuid) == table else None
            missing = _missing_halves(sources, obj, container) if container is not None else []
            findings.append(UngovernedTable(table=table, root=root, fga_object=obj, container=container, missing=missing))
    return findings


def _missing_halves(sources: Sources, obj: str, container: str) -> list[LinkHalf]:
    """The halves of the link between `obj` and `container` that OpenFGA lacks."""
    missing: list[LinkHalf] = []
    if container not in sources.parents.get(obj, []):
        missing.append(container_relation(obj))
    if container not in sources.named_by.get(obj, []):
        missing.append("child")
    return missing


def _namespace_objects(sources: Sources) -> dict[str, str]:
    """The OpenFGA object of each namespace by its name. A name of one segment is a warehouse, which holds its grants as one."""
    return {name: f"namespace:{uuid}" for uuid, name in (sources.namespaces_after or {}).items() if CATALOG_DELIMITER in name}


def _unlinked_objects(sources: Sources, *, warehouses: set[str]) -> list[UnlinkedObject]:
    """The standing tables and namespaces that lack a half of their link, or have a `parent` tuple naming another container.

    One that a request is moving or ending as the rows are read is left out. An object a request was still writing may be
    reported; the catalog judges it again and answers that its link stands.
    """
    grants = _by_type(sources, "table")
    settled, names = sources.settled_tables or {}, sources.namespaces_after or {}
    standing = {
        f"table:{uuid}": table
        for table, _root in sources.tables or []
        if (uuid := (sources.table_uuids or {}).get(table)) is not None and settled.get(uuid) == table and grants.get(uuid)
    }
    before = sources.namespaces_before or {}
    settled_namespaces = sources.settled_namespaces or set()
    standing |= {f"namespace:{uuid}": name for uuid, name in names.items() if uuid in settled_namespaces and before.get(uuid) == name}
    containers = _namespace_objects(sources) | {warehouse: f"warehouse:{warehouse}" for warehouse in warehouses}
    findings: list[UnlinkedObject] = []
    for obj, name in sorted(standing.items()):
        if (container := containers.get(name.rpartition(CATALOG_DELIMITER)[0])) is None:
            continue
        missing = _missing_halves(sources, obj, container)
        elsewhere = sorted(set(sources.parents.get(obj, [])) - {container})
        if missing or elsewhere:
            kind, _, key = obj.partition(":")
            findings.append(
                UnlinkedObject(
                    kind="table" if kind == "table" else "namespace",
                    id=key,
                    fga_object=obj,
                    name=name,
                    container=container,
                    missing=missing,
                    linked_elsewhere=elsewhere,
                )
            )
    return findings


def _unreachable_namespaces(namespaces: Iterable[tuple[str, str]], served: Mapping[str, str]) -> list[UnreachableNamespace]:
    """The `(namespace, root)` pairs whose namespace is not the warehouse that root serves."""
    return [UnreachableNamespace(namespace=name, root=root) for name, root in sorted(namespaces) if name != served.get(root)]


def served_by_root(warehouse_records: Iterable[WarehouseRecord], *, namespace_root: str, estate_warehouse: str) -> dict[str, str]:
    """The warehouse each root serves, the estate's own on `namespace_root`."""
    return {namespace_root: estate_warehouse, **{record.root_uri: record.id for record in warehouse_records}}


def _orphaned_trash(records: list[TrashRecord], *, claimed: set[str]) -> list[OrphanedTrash]:
    """The trash records whose bucket is not in `claimed`. One whose location names no bucket is not reported."""
    out: list[OrphanedTrash] = []
    for record in records:
        location = record.location
        if not on_s3(location):
            continue
        bucket = split_s3_uri(location)[0]
        if bucket and bucket not in claimed:
            out.append(OrphanedTrash(id=record.id, uuid=record.uuid, kind=record.kind, location=location))
    return sorted(out, key=lambda o: (o.location, o.id))


def _orphan_buckets(buckets: Iterable[str], *, claimed: set[str], platform: set[str]) -> list[OrphanBucket]:
    """The buckets that no warehouse claims and that are not the platform's own."""
    return [OrphanBucket(bucket=bucket) for bucket in sorted(buckets) if bucket not in claimed and bucket not in platform]


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #


class Sources(BaseModel):
    """Everything the report reads. Each source holds its value, or `None` and why it failed."""

    #: The grants of the whole store, counted once, so every category built on them sees the same store.
    tuples: GrantCensusResponse | None = None
    tuples_error: str | None = None
    project_records: list[ProjectRecord] | None = None
    project_records_error: str | None = None
    #: The projects that stood before the grants were read. Only these can be unreferenced: a create commits a project's row
    #: together with its grant, so a later project may have a grant the census missed.
    projects_before: set[str] | None = None
    projects_before_error: str | None = None
    #: The warehouses that stood before the indexes were read, and whose roots were read. A namespace is judged against these.
    warehouses_scanned: list[WarehouseRecord] | None = None
    warehouses_scanned_error: str | None = None
    #: Buckets made within the catalog's request deadline, which a create may still be claiming.
    young_buckets: list[str] = Field(default_factory=list)
    warehouse_records: list[WarehouseRecord] | None = None
    warehouse_records_error: str | None = None
    trash: list[TrashRecord] | None = None
    trash_error: str | None = None
    #: `(namespace, root)` pairs.
    namespaces: list[tuple[str, str]] | None = None
    namespaces_error: str | None = None
    #: `(table, root)` pairs.
    tables: list[tuple[str, str]] | None = None
    #: Each table's `(root, location)`, from the same read as `tables`.
    table_locations: dict[str, tuple[str, str | None]] | None = None
    tables_error: str | None = None
    #: Each table's uuid, from the row that holds its location. A table no row holds is absent.
    table_uuids: dict[str, str] | None = None
    #: The uuid of every table row, whether in the trash or still being created. While its row stands, a table's grants are
    #: no ghost's.
    row_uuids: set[str] | None = None
    #: The name of each table that is live and that no request is changing, by uuid.
    settled_tables: dict[str, str] | None = None
    uuids_error: str | None = None
    #: The name of each namespace the indexes recorded before the grants were read, by uuid.
    namespaces_before: dict[str, str] | None = None
    namespaces_before_error: str | None = None
    #: The same, read after the grants.
    namespaces_after: dict[str, str] | None = None
    #: The recorded namespaces that no request is changing.
    settled_namespaces: set[str] | None = None
    #: The uuid of every namespace that stands (`_read_standing_namespaces`).
    namespace_uuids: set[str] | None = None
    namespace_uuids_error: str | None = None
    buckets: list[str] | None = None
    buckets_error: str | None = None
    incomplete: list[IncompleteScan] = Field(default_factory=list)

    @property
    def parents(self) -> dict[str, list[str]]:
        """The containers each object names in its own tuples; empty where the census was not read or names none."""
        return (self.tuples.parents if self.tuples else None) or {}

    @property
    def named_by(self) -> dict[str, list[str]]:
        """The containers whose `child` tuples name each object; empty as `parents` is."""
        return (self.tuples.named_by if self.tuples else None) or {}

    def live_tables(self) -> dict[str, str] | None:
        """Each live table's location by its uuid, or `None` unless every root and every row was read."""
        if self.table_uuids is None or self.table_locations is None or self.uuids_error or self.tables_error:
            return None
        if any(scan.source.startswith("catalog:tables") for scan in self.incomplete):
            return None
        return {
            uuid: _resolved(found[0], location)
            for table, uuid in self.table_uuids.items()
            if (found := self.table_locations.get(table)) is not None and (location := found[1])
        }


_FGA_ABSENT = "no grant census is wired into this process, so authz-vs-registry drift cannot be checked"
_FGA_OFF = "authorization is off in the catalog, so authz-vs-registry drift cannot be checked"
_LINKS_UNNAMED = "the catalog's grant census does not name the links between objects and their containers"

#: Counts the grants OpenFGA holds, or answers `None` when authorization is off in the catalog. Raises when it cannot.
type GrantCensusReader = Callable[[], GrantCensusResponse | None]


def _bucket_of(root_uri: str) -> str | None:
    """The bucket of a root, or `None` for a local one."""
    if not on_s3(root_uri):
        return None
    return split_s3_uri(root_uri)[0] or None


async def _fga_source(grants: GrantCensusReader | None) -> tuple[GrantCensusResponse | None, str | None]:
    """The grant census, or why there is none.

    The catalog refuses a census it could not read to the end, since a short one would report governed tables as ungoverned
    and hide ghosts.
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
    """What `read` answers from the catalog's database, or `None` and why it failed."""

    async def rows() -> T:
        async with database.reading() as session:
            return await read(session)

    return await _read_async(source, rows())


async def _bucket_source(sources: Sources, bucket_client: BucketLister | None, *, settle_seconds: float) -> tuple[list[str] | None, str | None]:
    """The bucket names, or why there are none. Notes a partial listing and the young buckets on `sources`."""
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


#: Takes a transaction id of its own, which is above every id given before. A snapshot's `xmax` is no such bound: the newest
#: open transaction can hold that very id.
_HORIZON: Final = text("SELECT pg_current_xact_id()::text::bigint")
#: The oldest transaction still open on the server, or the next id to be given when none is.
_OLDEST_OPEN: Final = text("SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint")
#: The longest pause between two looks at the oldest open transaction.
_SETTLE_PAUSE_CAP_SECONDS: Final = 1.0


async def _snapshot_bound(database: Database, statement: TextClause) -> int:
    """Read one transaction id with `statement`, in a transaction of its own."""
    async with database.reading() as session:
        return int((await (await session.connection()).execute(statement)).scalar_one())


async def _settled(database: Database, *, within: float) -> str | None:
    """Wait until every transaction open at the call has ended, and return `None`, or why the wait failed.

    A create writes a project's or warehouse's grant before the transaction that writes its row commits. A census read in
    between counts a grant whose row cannot be read yet, and the object would look like a ghost. Once those transactions
    have ended, each row reads as it ended up.

    Args:
        database: The catalog's database. The wait covers every transaction on its server, other databases' included.
        within: The catalog's request deadline in seconds. No create outlives it, so the wait stops there.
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
    """Read every root's index for its namespaces and its tables, into `sources`."""
    recorded, sources.namespaces_before_error = await _read_blocking(
        "catalog:namespace_index", partial(namespace_index.recorded_namespaces, session=shared_lance_session()), roots, storage_options
    )
    sources.namespaces_before = None if recorded is None else recorded.by_uuid
    scanned, sources.namespaces_error = await _read_blocking("catalog:namespaces", _top_level_namespaces_across, roots, storage_options)
    if scanned is not None:
        sources.namespaces, unreadable_roots = scanned
        sources.incomplete.extend(IncompleteScan(source=f"catalog:namespaces:{root}", reason=reason) for root, reason in unreadable_roots)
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
    bucket_client: BucketLister | None,
    settle_seconds: float,
) -> Sources:
    """Read every source. Never raises: a source that fails is noted, and the others are still read.

    The order keeps an object that is created during the run from being reported as drift:

    1. The projects and warehouses that stand before the grants are read.
    2. The indexes. A table's grant is written before an index names it, so the census read next counts it.
    3. The grant census and the bucket list.
    4. A wait for the transactions open at that moment (`_settled`). If it fails, step 5 is not read.
    5. The rows the grants and buckets are compared with. An object the census counted has its row by now.

    Args:
        grants: Reads the grant census.
        database: The catalog's database.
        namespace_root: The estate's own root, read beside every warehouse's.
        storage_options: How to reach the store.
        bucket_client: Lists the buckets.
        settle_seconds: The catalog's request deadline: how long step 4 may wait, and how old a bucket must be to be judged.
    """
    sources = Sources()
    (before, sources.projects_before_error), (sources.warehouses_scanned, sources.warehouses_scanned_error) = await asyncio.gather(
        _registry_rows("registry:projects", database, standing_projects),
        _registry_rows("registry:warehouses", database, standing_warehouses),
    )
    sources.projects_before = None if before is None else {record.id for record in before}
    if sources.warehouses_scanned is None:
        sources.namespaces_error = sources.namespaces_before_error = sources.tables_error = sources.warehouses_scanned_error
    else:
        warehouse_roots = sorted({record.root_uri for record in sources.warehouses_scanned})
        await _scan_manifests(sources, roots=[namespace_root, *(r for r in warehouse_roots if r != namespace_root)], storage_options=storage_options)
    (sources.tuples, sources.tuples_error), (sources.buckets, sources.buckets_error) = await asyncio.gather(
        _fga_source(grants), _bucket_source(sources, bucket_client, settle_seconds=settle_seconds)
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
        sources.settled_tables = {row.uuid: row.name for row in rows if not row.dropped and row.owed_step is None}
        if sources.table_locations is not None:
            sources.table_uuids = _uuids_of(sources.table_locations, rows)
    sources.namespace_uuids_error = await _read_standing_namespaces(sources, database, namespace_root=namespace_root, storage_options=storage_options)
    claimed = {record.bucket for record in sources.warehouse_records or []}
    if unclaimed := [bucket for bucket in sources.young_buckets if bucket not in claimed]:
        reason = (
            "made within the catalog's request deadline and claimed by no warehouse yet, so a create may still be writing the row that claims them; "
            f"the next sweep judges them: {', '.join(unclaimed)}"
        )
        sources.incomplete.append(IncompleteScan(source="storage:buckets", reason=reason))
    return sources


async def _read_standing_namespaces(sources: Sources, database: Database, *, namespace_root: str, storage_options: StorageOptions) -> str | None:
    """Read into `sources` every namespace that an index records or whose row keeps its grants, or answer why it is unknown.

    One root that cannot be read, or one namespace with no uuid, leaves all of it unread: a short answer would report
    live namespaces as ghosts. A request can move a namespace between the two reads here, so a ghost found with this is only
    a candidate, which the catalog judges again before it revokes anything.
    """
    if sources.warehouse_records is None:
        return sources.warehouse_records_error
    rows, error = await _registry_rows("rows:namespaces", database, governed_objects.namespace_rows)
    if rows is None:
        return error
    roots = list(dict.fromkeys(root.rstrip("/") for root in [namespace_root, *(record.root_uri for record in sources.warehouse_records)]))
    # A session of its own: the shared one can answer from its cache for files that are gone.
    recorded, error = await _read_blocking(
        "catalog:namespace_index", partial(namespace_index.recorded_namespaces, session=fresh_session()), roots, storage_options
    )
    if recorded is None:
        return error
    if recorded.unidentified:
        return f"catalog:namespace_index: namespaces carrying no uuid, whose grants cannot be told apart: {', '.join(recorded.unidentified)}"
    changing = {uuid for uuid, row in rows.items() if row.keeps_its_grants}
    sources.namespaces_after = recorded.by_uuid
    sources.settled_namespaces = set(recorded.by_uuid) - changing
    sources.namespace_uuids = set(recorded.by_uuid) | changing
    return None


def _uuids_of(registered: dict[str, tuple[str, str | None]], rows: list[table_rows.TableRow]) -> dict[str, str]:
    """The uuid of each recorded table that a row holds."""
    # Matched by location, since a rename during the run changes the row's name and not its location.
    by_path = {row.path: row.uuid for row in rows}
    live: dict[str, str] = {}
    for table, (root, location) in registered.items():
        if location and (uuid := by_path.get(table_rows.claimed_path(_resolved(root, location)))) is not None:
            live[table] = uuid
    return live


def _by_type(sources: Sources, object_type: str) -> dict[str, int]:
    """How many grants each object of one type holds."""
    return (sources.tuples.counts_by_type.get(object_type, {}) if sources.tuples else {}) or {}


def _first(*reasons: str | None) -> str | None:
    """The first failure among a category's sources, which the report gives as its reason.

    Categories that read the same sources must pass them in the same order, or one outage is reported two ways.
    """
    return next((reason for reason in reasons if reason), None)


def _run_category[Finding](
    report: ReconcileReport,
    category: str,
    *,
    inputs: tuple[str | None, ...],
    detect: Callable[[], list[Finding]],
) -> list[Finding]:
    """Run one detector and count its findings, or note the category as unavailable, with no count, when an input failed."""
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
    """Compare the sources and report where they disagree.

    Args:
        sources: What was read.
        served: The warehouse each root serves (`served_by_root`), made from `sources.warehouses_scanned`.
        platform_buckets: Buckets that need no warehouse to claim them.
    """
    report = ReconcileReport(checked_at=datetime.now(UTC).isoformat(), incomplete=list(sources.incomplete))
    project_ids = {record.id for record in sources.project_records or []}
    warehouse_ids = {record.id for record in sources.warehouse_records or []}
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
        inputs=(*tuples_and_projects, sources.projects_before_error),
        detect=lambda: _unreferenced_projects(project_ids & (sources.projects_before or set()), _by_type(sources, "project")),
    )
    links_unnamed = _LINKS_UNNAMED if sources.tuples is not None and (sources.tuples.parents is None or sources.tuples.named_by is None) else None
    report.untenanted_warehouses = _run_category(
        report,
        "untenanted_warehouses",
        inputs=(*tuples_and_warehouses, sources.warehouses_scanned_error, links_unnamed),
        detect=lambda: _untenanted_warehouses(sources),
    )

    report.unreachable_namespaces = _run_category(
        report,
        "unreachable_namespaces",
        inputs=(sources.namespaces_error, sources.warehouses_scanned_error),
        detect=lambda: _unreachable_namespaces(sources.namespaces or [], served),
    )

    report.ghost_tables = _run_category(
        report,
        "ghost_tables",
        # A table's row is written before its first grant and stands until its trash is purged.
        inputs=(sources.tuples_error, sources.uuids_error),
        detect=lambda: _ghosts("table", _by_type(sources, "table"), record_ids=sources.row_uuids or set()),
    )
    report.ghost_namespaces = _run_category(
        report,
        "ghost_namespaces",
        # A namespace's grants are written before its index entry, so one still being created is reported here. The catalog
        # keeps it when it judges the ghosts.
        inputs=(sources.tuples_error, sources.namespace_uuids_error),
        detect=lambda: _ghosts("namespace", _by_type(sources, "namespace"), record_ids=sources.namespace_uuids or set()),
    )
    report.ungoverned_tables = _run_category(
        report,
        "ungoverned_tables",
        inputs=(sources.tables_error, sources.tuples_error, sources.uuids_error),
        detect=lambda: _ungoverned_tables(sources),
    )
    report.unlinked_objects = _run_category(
        report,
        "unlinked_objects",
        inputs=(sources.tables_error, sources.tuples_error, sources.uuids_error, sources.namespaces_before_error, sources.namespace_uuids_error, links_unnamed),
        detect=lambda: _unlinked_objects(sources, warehouses=set(served.values())),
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

    report.total = sum(count for name, count in report.counts.items() if name not in NON_GATING_CATEGORIES)
    return report


_UNWALKED = "this run walks no storage: the hourly audit compares the stores and leaves the bucket walk to the daily scan"
#: The categories only the storage walk can find. The purge refuses a report that skipped them, since no bucket was read.
WALK_CATEGORIES: Final = ("unregistered_datasets", "absent_datasets")


def _scannable_buckets(report: ReconcileReport, settings: MaintenanceStore, sources: Sources) -> list[str]:
    """The buckets to walk: the configured ones and every warehouse's, deactivated ones included.

    When the warehouses could not be read, only the configured ones, and the report is marked incomplete.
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
        if record.bucket not in buckets:
            buckets.append(record.bucket)
    return buckets


def _registration_drift(report: ReconcileReport, sources: Sources, datasets: list[tuple[str, str]], *, walked_buckets: list[str]) -> None:
    """Compare the datasets the walk found with the tables the catalog records, in both directions.

    Both categories are unavailable when the tables or the trash could not be read: every dataset, or every dropped table,
    would be a finding.

    Args:
        report: Takes the findings.
        sources: What was read before the walk.
        datasets: `(uri, key)` of each dataset found.
        walked_buckets: Every bucket that was listed, those holding no dataset included.
    """
    if (unread := _first(sources.tables_error, sources.trash_error)) is not None:
        report.unavailable.extend(CategoryUnavailable(category=category, reason=unread) for category in ("unregistered_datasets", "absent_datasets"))
        return
    trashed = {record.location for record in (sources.trash or []) if record.location}
    report.unregistered_datasets = _unregistered_datasets(
        discovered=[uri for uri, _key in datasets],
        names=_manifest_names(sources.table_locations or {}),
        trashed=trashed,
    )
    report.counts["unregistered_datasets"] = len(report.unregistered_datasets)
    walked = {f"s3://{bucket}" for bucket in walked_buckets}
    candidates = _absent_datasets(
        registered=sources.table_locations or {},
        discovered={uri.rstrip("/") for uri, _key in datasets},
        trashed=trashed,
    )
    report.absent_datasets = [f for f in candidates if any(f.location.startswith(f"{prefix}/") for prefix in walked)]
    report.counts["absent_datasets"] = len(report.absent_datasets)
    # A table in a bucket that was not walked is unknown, so it makes the report incomplete.
    for finding in candidates:
        if finding not in report.absent_datasets:
            report.incomplete.append(
                IncompleteScan(
                    source="catalog:tables",
                    reason=f"{finding.table} is registered at {finding.location}, outside every scanned bucket — its bytes were not looked for",
                )
            )


def _skip_walk(report: ReconcileReport) -> None:
    """Mark the walk's categories as skipped."""
    report.skipped.extend(CategorySkipped(category=category, reason=_UNWALKED) for category in WALK_CATEGORIES)


def _walk_storage(report: ReconcileReport, settings: MaintenanceStore, sources: Sources) -> None:
    """List every bucket for its datasets and report what the catalog and storage disagree about. Never raises.

    The walk costs about two requests a directory. Whatever it could not read marks the report unavailable or incomplete,
    and either stops the purge.
    """
    buckets = _scannable_buckets(report, settings, sources)
    try:
        fs, _ = fs_and_base(f"s3://{settings.s3_bucket}", settings.storage_options())
    except Exception as exc:  # noqa: BLE001 — a storage failure costs the walk's categories, never the report
        reason = f"object storage unreachable: {exc}"
        report.unavailable.extend(CategoryUnavailable(category=category, reason=reason) for category in WALK_CATEGORIES)
        report.incomplete.extend(
            IncompleteScan(source=f"storage:{bucket}", reason=f"the bucket walk could not open object storage: {exc}") for bucket in buckets
        )
        return
    datasets: list[tuple[str, str]] = []
    walked_buckets: list[str] = []
    for bucket in buckets:
        try:
            found = discover_datasets(fs, bucket, max_depth=settings.discovery_max_depth)
        except Exception as exc:
            log.warning("reconcile_bucket_discovery_failed", extra={"bucket": bucket}, exc_info=exc)
            report.incomplete.append(IncompleteScan(source=f"storage:{bucket}", reason=f"dataset discovery failed: {exc}"))
            continue
        walked_buckets.append(bucket)
        datasets.extend((uri, uri.removeprefix("s3://")) for uri in found.uris)
        for prefix in found.truncated:
            report.incomplete.append(IncompleteScan(source=f"storage:{bucket}", reason=f"depth limit reached at {prefix} — datasets under it were not walked"))
    _registration_drift(report, sources, datasets, walked_buckets=walked_buckets)


class Reconciled(BaseModel):
    """A drift report and what it was built from, so that acting on the report needs no second read, which could differ."""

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
    bucket_client: BucketLister | None = None,
) -> Reconciled:
    """Compare the stores without walking storage, for the hourly audit. The purge refuses this report.

    Args:
        settings: The service's settings.
        grants: Reads the grant census. Without it every category built on grants is unavailable.
        database: The catalog's database.
        control_root: Its bucket counts as the platform's. Defaults to `settings.resolved_control_root`.
        namespace_root: The estate's own root. Defaults to the configured bucket.
        platform_buckets: Buckets that need no warehouse to claim them. Defaults to `settings.platform_buckets`.
        bucket_client: Lists the buckets. By default one is made from maintenance's own credentials.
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
    await _publish(found.report, database)
    return found


async def reconcile_walking(
    settings: MaintenanceSettings,
    grants: GrantCensusReader | None = None,
    *,
    database: Database,
    control_root: str | None = None,
    namespace_root: str | None = None,
    platform_buckets: Iterable[str] | None = None,
    bucket_client: BucketLister | None = None,
) -> Reconciled:
    """Compare the stores and walk every bucket, for the daily scan. The arguments are those of `reconcile`."""
    found = await _compare_stores(
        settings,
        grants,
        database=database,
        control_root=control_root,
        namespace_root=namespace_root,
        platform_buckets=platform_buckets,
        bucket_client=bucket_client,
    )
    await run_in_threadpool(_walk_storage, found.report, settings, found.sources)
    await _publish(found.report, database)
    return found


async def _compare_stores(
    settings: MaintenanceSettings,
    grants: GrantCensusReader | None,
    *,
    database: Database,
    control_root: str | None,
    namespace_root: str | None,
    platform_buckets: Iterable[str] | None,
    bucket_client: BucketLister | None,
) -> Reconciled:
    """Read every source once and build the report, without the walk's categories."""
    resolved_control_root = control_root or settings.resolved_control_root
    resolved_namespace_root = namespace_root or f"s3://{settings.s3_bucket}"
    storage_options = settings.storage_options()
    own_client: S3Client | None = None
    if bucket_client is None and on_s3(resolved_namespace_root):
        bucket_client = own_client = object_client(storage_options)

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
        if own_client is not None:
            own_client.close()
    report = build_report(
        sources,
        served=served_by_root(sources.warehouses_scanned or [], namespace_root=resolved_namespace_root, estate_warehouse=settings.estate_warehouse),
        platform_buckets=platform,
    )
    return Reconciled(report=report, sources=sources)


async def _publish(report: ReconcileReport, database: Database) -> None:
    """Record the finished report's counts, which every replica exports, and log it. Call it after the walk, which adds categories.

    Counts the database does not take are logged, and the last ones stand until the next report.
    """
    try:
        async with database.writing() as session:
            await put_counts(session, report.counts)
    except LanceNamespaceError as exc:
        log.warning("maintenance_drift_counts_not_recorded", extra={"error": f"{type(exc).__name__}: {exc}"[:300]})
    log.info(
        "reconcile_report",
        extra={
            "total": report.total,
            "counts": report.counts,
            "unavailable": [u.category for u in report.unavailable],
            "incomplete": len(report.incomplete),
        },
    )
