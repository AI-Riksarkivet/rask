"""Version expiry: one dataset's superseded versions reclaimed, behind the refusal ladder that guards reclamation.

Maintenance decides and does not rewrite (ADR 0155, ADR 0156 C4): it compacts nothing and builds or optimizes no
index. What it still writes is reclamation — ``cleanup_old_versions`` deletes superseded manifests and the files only
they reference, the pass deletes the manifests stock writers staged for versions another commit took, and what no
retained version references in the table's own data directories (:mod:`maintenance.services.base_reclaim`). It commits
nothing: the disarm of Lance's commit-path auto-cleanup is the catalog's, which the table's pass asks for before this
runs ([[LH-575]]). Every gate here guards one of those deletes.
"""

import logging
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import Final, Literal

import lance
from pydantic import BaseModel, ConfigDict, Field, SkipValidation

from lakehouse.database import Database
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.lancekit import manifest_names
from lakehouse.lancekit.branch_layout import BRANCH_CONTAINER, branch_named_by, branches_inside
from lakehouse.lancekit.features import (
    describe_gc_unsupported_flags,
    flags_from_open_error,
    manifest_feature_flags,
    mixes_data_file_versions,
    unsupported_features_from_open_error,
)
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.records import trash
from lakehouse.records.base_registry import RecordedBase
from lakehouse.records.history_holds import HistoryFencedError, HistoryWork, Hold, TableHistory
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.stored_objects import delete_objects, list_under_at, recording_removed_transactions
from maintenance.core.config import shared_lance_session
from maintenance.core.metrics import CatalogRefusal
from maintenance.services import base_reclaim


log = logging.getLogger(__name__)

#: A refusal is "we declined, before touching a byte" — never a skip ("not this tick") and never an error ("something
#: failed"). The gate names which: a count that merges them is not actionable, because a manifest flag is a pylance
#: upgrade away from being supported, a bad branch name clears when somebody removes a directory, and
#: ``vending_not_direct`` holds while the deployment vends no direct credential. A closed set: it is a metric label.
type Gate = Literal["manifest_flags", "invalid_ref", "nested_branch", "governed_elsewhere", "unauthenticated", "vending_not_direct", "unnamed", "unidentified"]

#: Whether the dataset's table needs compacting or reindexing, as this tick's due evaluation decided
#: (:mod:`maintenance.services.due`): ``due`` wrote its record, ``clear`` deleted it, ``unnamed`` found no
#: ``__manifest`` row naming the dataset, ``failed`` could not decide and left the record as it was.
type DueVerdict = Literal["due", "clear", "unnamed", "failed"]


class FailedAt(StrEnum):
    """The step of a pass that failed. A failure's lineage lane is decided by it: a dataset that would not open emits
    nothing, one whose maintenance failed emits FAIL, and any other leaves what the pass did reclaim to be announced."""

    OPEN = "open"
    REFS = "refs"
    MAINTAIN = "maintain"
    AUTO_CLEANUP = "auto_cleanup"
    COMMITTED_FILES = "committed files"


#: Why a pass that would delete did not run this tick: a write of the table's tags or branches held its history ([[LH-308]]).
HISTORY_FENCED: Final = "history_fenced"


class DatasetResult(BaseModel):
    """What one dataset's pass did, or why it did not run."""

    uri: str
    #: Why this dataset's pass did not run this tick: the policy cadence (``policy_interval``), or a write of one of the
    #: table's tags or branches holding its history ([[LH-308]], :data:`HISTORY_FENCED`); ``None`` when the pass ran.
    skipped: str | None = None
    #: Why this dataset was REFUSED, and by which gate (:data:`Gate`, or one of the catalog's answers for the id).
    refused: str | None = None
    refused_by: Gate | CatalogRefusal | None = None
    #: The id the catalog refused, on one of its refusals: which `maintenance.tables.parked` counts a refusal of.
    refused_table_id: str | None = None
    #: The table's ``data_storage_version`` as its manifest declares it; ``None`` when the manifest was not read.
    data_storage_version: str | None = None
    #: The manifest carries reader flag 256: its data files are at more than one file version. Sticky, and the table
    #: is unopenable by pylance 11 and lancedb 0.34, so it is counted on its own beside any refusal.
    mixed_data_file_versions: bool = False
    #: The table was dropped into the trash after its pass began, so the pass reclaimed nothing: a trashed table is frozen
    #: until its undrop or purge. Names the table's uuid.
    trashed: str | None = None
    #: The versions the policy would reclaim when the pass looked, ``None`` when it did not count them.
    reclaimable_versions: int | None = None
    old_versions_removed: int = 0
    bytes_removed: int = 0
    #: Manifests stock writers staged for versions the ref already holds, removed by this pass ([[LH-529]]).
    staged_manifests_removed: int = 0
    #: Files in the table's own data directories that no retained version references, removed by this pass ([[LH-286]]).
    base_files_removed: int = 0
    base_bytes_removed: int = 0
    #: The table's fragments that keep a deleted row's bytes in one of its data directories: only a compaction rewrites
    #: them, and the compaction gate refuses such a table ([[LH-286]]).
    base_fragments_holding_deleted_rows: int = 0
    #: Each file a commit added, by its path under the table, that the store no longer holds as the catalog recorded it
    #: when it committed: overwritten in place ([[LH-419]]).
    overwritten_files: list[str] = Field(default_factory=list)
    #: The table this dataset is, or whose branch it is, as the catalog's ``__manifest`` names it; ``None`` when none does.
    table_id: str | None = None
    #: The uuids of that table and its namespace, read for a pass whose lineage event names them (ADR 0173 §10).
    uuids: DatasetUuids = Field(default_factory=DatasetUuids)
    due: DueVerdict | None = None
    #: What failed, as its log line and the FAIL event's message carry it: the step, then the cause.
    error: str | None = None
    #: The exception CLASS name, never the message: a stable identifier for span aggregation.
    error_type: str | None = None
    #: The step that failed; ``None`` when none did.
    failed_at: FailedAt | None = None
    #: Wall-clock seconds the pass took, or ``None`` when nothing was attempted ([[LH-098]]).
    duration_seconds: float | None = None

    def park(self, reason: str, *, gate: CatalogRefusal, table_id: str | None) -> None:
        """Record a catalog refusal for this dataset's table id: nothing more is done to it this tick."""
        self.refused = reason
        self.refused_by = gate
        self.refused_table_id = table_id

    def fail(self, step: FailedAt, cause: BaseException) -> DatasetResult:
        """This result, failed at ``step`` by ``cause``."""
        self.error, self.error_type, self.failed_at = f"{step}: {cause}", type(cause).__name__, step
        return self

    def refuse(self, reason: str, *, gate: Gate) -> DatasetResult:
        """This result, refused by ``gate``."""
        self.refused = reason
        self.refused_by = gate
        return self


class ExpiryPolicy(BaseModel):
    """The retention one dataset is expired under, resolved from the winning policy record."""

    #: Versions older than this may go; ``None`` with ``retain_versions`` set is pure keep-last-N. Never both ``None``:
    #: pylance then substitutes a 14-day default.
    older_than: timedelta | None
    retain_versions: int | None = None
    #: ``False`` keeps the ENTIRE version history: a table under legal hold, or one whose time-travel window is the product.
    cleanup_enabled: bool = True
    #: Reclaim only once at least this many versions are reclaimable (``MAINTENANCE_MIN_VERSIONS_TO_EXPIRE``).
    min_reclaimable: int = Field(default=1, ge=1)
    #: How long a manifest staged for a version the ref already holds is kept before the pass removes it
    #: (``MAINTENANCE_STAGED_MANIFEST_GRACE_SECONDS``): past any commit still deciding its outcome. A detached manifest a
    #: catalog commit left is kept that long and :data:`DETACHED_MANIFEST_GRACE` at least.
    staged_grace: timedelta = timedelta(minutes=10)


class ExpiryTarget(BaseModel):
    """The dataset an expiry pass runs on, and what maintenance already knows about it."""

    # `arbitrary_types_allowed` for `database`: a pool is no pydantic type.
    model_config = ConfigDict(arbitrary_types_allowed=True)

    uri: str
    #: What the pass reads with: maintenance's own session, which reads every table's history, none of its data, and
    #: writes none of it ([[LH-575]]).
    storage_options: StorageOptions
    #: What the pass deletes with, every cleanup and delete: the table's maintain-tier vend ([[LH-219]]). ``None``
    #: when the probe found nothing to write and so asked for none: the pass then writes nothing, and a write it finds
    #: needed waits for the next pass rather than being signed by anything else.
    write_options: StorageOptions | None = None
    #: The id the caller resolved, and vended the credential under.
    table_id: str | None = None
    #: The table's own data directories, as its base record names them; empty for a branch, whose files are its table's.
    data_directories: list[RecordedBase] = Field(default_factory=list)
    #: The tick's clock, which a file's age in a data directory is judged by.
    now: datetime = Field(default_factory=lambda: datetime.now(UTC))
    #: The table's history, which the pass holds while it deletes ([[LH-308]]); ``None`` holds none.
    history: TableHistory | None = None
    #: The table's uuid, by which whether a drop keeps it is read again once its history is held and before anything is
    #: reclaimed; ``None`` reads none.
    table_uuid: str | None = None
    #: The catalog's database, whose row for the table says whether a drop keeps it.
    database: SkipValidation[Database] | None = None
    #: The versions the policy would reclaim, as the probe counted them on the handle this pass reads (no vend); ``None``
    #: counts them here.
    reclaimable_versions: int | None = None

    @property
    def opened_with(self) -> StorageOptions:
        """What the pass opens the dataset with: the vend where it deletes, so every cleanup through the handle signs with it."""
        return self.write_options or self.storage_options


class _Opened(BaseModel):
    """A dataset opened for expiry, with the manifest facts every outcome reports."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    ds: lance.LanceDataset
    reader_flags: int
    writer_flags: int
    data_storage_version: str | None
    mixed: bool

    def result(self, uri: str) -> DatasetResult:
        return DatasetResult(uri=uri, data_storage_version=self.data_storage_version, mixed_data_file_versions=self.mixed)


#: The prefix pylance puts on every ref-name rejection. Matched as a PREFIX: the bodies are upstream's wording, and a
#: list of them would silently stop matching the day upstream rephrases one.
_INVALID_REF = "Ref is invalid:"


def classify_maintain_failure(message: str) -> Literal["invalid_ref"] | None:
    """The refusal gate a pass failure belongs to, or ``None`` when it is a real failure.

    A ref whose NAME Lance will not parse can never be maintained — no retry, no upgrade and no action on this pass
    changes it — so it is a refusal, not a failure nothing can clear. Measured on the live estate 2026-09-20: eleven
    such datasets across three parents, all branch directories under `<dataset>/tree/`. NARROW ON PURPOSE: classifying
    too broadly would file genuine faults as "declined".
    """
    return "invalid_ref" if message.startswith(_INVALID_REF) else None


def _branches_inside(ds: lance.LanceDataset, uri: str) -> list[str]:
    """The branches whose directory lies inside the one ``uri`` opens, when ``uri`` is a branch ([[LH-203]]).

    A dataset opened at ``<root>/tree/a`` lists what lies under ``tree/a/_versions/`` as its own versions, so branch
    ``a/_versions`` reads as part of ``a``'s history: measured on pylance 12.0.0, ``cleanup_old_versions`` through
    ``tree/a`` deleted that branch's manifests and a cold read of it failed ``Not found``. ``branches.list()`` answers
    the ROOT's refs from a branch handle too (measured), so one read gives both the name ``uri`` is and the names
    under it.
    """
    if f"/{BRANCH_CONTAINER}/" not in uri:
        return []
    names = list(ds.branches.list())
    own = branch_named_by(uri, names)
    return [] if own is None else branches_inside(own, names)


def _refuse_a_branch_with_branches_inside(opened: _Opened, uri: str) -> DatasetResult | None:
    """The ``nested_branch`` refusal for ``uri``, an error when its refs cannot be read, or ``None`` to proceed."""
    try:
        nested = _branches_inside(opened.ds, uri)
    except Exception as exc:  # noqa: BLE001 — a per-dataset result: the error and its type are the dataset's to report
        return opened.result(uri).fail(FailedAt.REFS, exc)
    if not nested:
        return None
    log.warning("maintenance_refused_nested_branch", extra={"uri": uri, "nested": nested})
    why = f"branches {nested} lie inside this branch's directory; Lance reads their files as this branch's, so reclaiming here would delete them"
    return opened.result(uri).refuse(why, gate="nested_branch")


def _refuse_unsupported_flags(opened: _Opened, uri: str) -> DatasetResult | None:
    """The ``manifest_flags`` refusal when the manifest sets a feature reclamation cannot handle (#64), else ``None``.

    The mask is ``SUPPORTED_FOR_GC``, which admits flag 16: ``cleanup_old_versions`` is root-scoped, so it removes a
    clone's own dead files and leaves the base's alone (measured on pylance 9.0.0, the base still read in a fresh
    process).
    """
    refusal = describe_gc_unsupported_flags(opened.reader_flags, opened.writer_flags)
    if refusal is None:
        return None
    log.warning("maintenance_refused_unsupported_features", extra={"uri": uri, "reason": refusal})
    return opened.result(uri).refuse(refusal, gate="manifest_flags")


class DatasetOpener:
    """One open of the dataset at ``uri`` for a pass's readers that read under one session: the first call opens it, and
    every call answers that handle, or raises that open's error again.

    A reader that writes, or opens under the vend, opens its own; so does one that must see what the pass committed.
    """

    def __init__(self, uri: str, options: StorageOptions) -> None:
        self._uri, self._options = uri, options
        self._held: lance.LanceDataset | Exception | None = None

    def __call__(self) -> lance.LanceDataset:
        if self._held is None:
            try:
                self._held = open_dataset(self._uri, storage_options=self._options.in_clear(), session=shared_lance_session())
            except Exception as exc:  # noqa: BLE001 — raised again to each reader, which reports it as its own open's failure
                self._held = exc
        if isinstance(self._held, Exception):
            raise self._held
        return self._held


def _open(target: ExpiryTarget, opener: DatasetOpener | None = None) -> _Opened | DatasetResult:
    """The dataset opened with its manifest facts, or the result that says why it could not be.

    pylance refuses a manifest whose flags IT does not know before they can be read here (measured: a committed data
    overlay, flag 64). That is a REFUSAL, not an unopenable directory: reported as `open:` it reads as transient noise
    and the lineage layer drops it.
    """
    try:
        ds = opener() if opener is not None else open_dataset(target.uri, storage_options=target.opened_with.in_clear(), session=shared_lance_session())
        reader_flags, writer_flags = manifest_feature_flags(ds)
        return _Opened(
            ds=ds,
            reader_flags=reader_flags,
            writer_flags=writer_flags,
            data_storage_version=ds.data_storage_version,
            mixed=mixes_data_file_versions(reader_flags),
        )
    except Exception as exc:  # noqa: BLE001 — a per-dataset result: a refusal, or the error and its type, for the dataset
        if (refusal := unsupported_features_from_open_error(exc)) is None:
            return DatasetResult(uri=target.uri).fail(FailedAt.OPEN, exc)
        log.warning("maintenance_refused_unsupported_features", extra={"uri": target.uri, "reason": refusal})
        refused = DatasetResult(uri=target.uri, mixed_data_file_versions=mixes_data_file_versions(flags_from_open_error(exc) or 0))
        return refused.refuse(refusal, gate="manifest_flags")


def _refusal(opened: _Opened, target: ExpiryTarget) -> DatasetResult | None:
    """The first gate that refuses reclamation on this dataset, in ladder order, or ``None`` to reclaim."""
    return _refuse_a_branch_with_branches_inside(opened, target.uri) or _refuse_unsupported_flags(opened, target.uri)


def count_reclaimable(ds: lance.LanceDataset, policy: ExpiryPolicy) -> int:
    """How many versions the pass's own ``cleanup_old_versions`` would reclaim on the ref ``ds`` is opened on.

    Lance's own answer, ``explain_cleanup_old_versions`` with the arguments the pass's cleanup takes, so the threshold
    counts exactly what the cleanup would delete, under any pylance ([[LH-562]]).
    """
    explained = ds.explain_cleanup_old_versions(older_than=policy.older_than, retain_versions=policy.retain_versions, error_if_tagged_old_versions=False)
    return explained.stats.old_versions


#: How long a detached manifest is kept at least, whatever the staged grace is set to. Unlike a manifest staged for a
#: version the ref already holds, a detached one may belong to a commit still at work: it is read from when the catalog
#: judges the version until the backend finalizes it, across the judgement, the commit's records and a wait for the
#: ref's commit turn. An hour is far past the catalog's request deadline (300 s by default) and its turn hold, so no
#: request that wrote one is still reading it.
DETACHED_MANIFEST_GRACE: Final = timedelta(hours=1)


class LostManifests(BaseModel):
    """The manifests under a ref that no commit can land (:func:`lost_staged_manifests`): those stock writers staged for
    versions it already holds and the detached ones catalog commits left, each with when the store put it, and the store's
    clock when it listed them."""

    model_config = ConfigDict(frozen=True)

    #: Each one's store path, and the time the store stamped on it.
    put_at: dict[str, datetime]
    #: The detached ones among them, which are kept :data:`DETACHED_MANIFEST_GRACE` at least.
    detached: frozenset[str] = frozenset()
    #: The store's clock at the listing (:attr:`lakehouse.storage.stored_objects.StoreListing.at`).
    at: datetime

    def _due(self, path: str, grace: timedelta) -> datetime:
        """When the store's clock passes the grace of the manifest at ``path``."""
        return self.put_at[path] + (max(grace, DETACHED_MANIFEST_GRACE) if path in self.detached else grace)

    def past(self, grace: timedelta) -> list[str]:
        """The ones the store put at least their grace before it listed them: ``grace`` for a staged one, and no less
        than :data:`DETACHED_MANIFEST_GRACE` for a detached one."""
        return [path for path in self.put_at if self._due(path, grace) <= self.at]

    def due_in(self, grace: timedelta) -> timedelta | None:
        """How long after the listing the first one passes its grace, by the store's clock; ``None`` when there is none."""
        return min(self._due(path, grace) for path in self.put_at) - self.at if self.put_at else None


def lost_staged_manifests(uri: str, storage_options: StorageOptions, *, version: int) -> LostManifests:
    """Each manifest staged under the ref at ``uri`` for a version it already holds (``version`` is its latest), with when
    the store put it: one whose commit lost its version to another, which no later commit can land ([[LH-529]]).

    A commit that loses its version to another leaves the manifest it staged: Lance deletes a losing one with the
    committer's own credential, which the write tier does not grant, and keeps one whose outcome it cannot prove
    (`lose_or_retain`, `rust/lance-table/src/io/commit/external_manifest.rs` at v13.0.0). Neither can land once another
    commit holds its version, and each is one more key every open of the table lists. One staged for a later version is
    a commit still in flight, and is not one of these. ``cleanup_old_versions`` never reclaims a staged one: Lance's
    listing drops the name (`detect_scheme`, `rust/lance-table/src/io/commit.rs:138-150` at v13.0.0).

    A detached manifest (:func:`lakehouse.lancekit.manifest_names.is_detached`) is one of these whatever the version: every
    catalog commit writes one to judge the version before it finalizes it, and deletes it within the request
    (`catalog.core.table_objects.discard_detached_manifest`), so one past :data:`DETACHED_MANIFEST_GRACE` belongs to a
    commit that died, or whose delete the store refused, between the two. Lance's cleanup keeps it: measured on pylance
    13.0.0 (2026-11-17), `cleanup_old_versions(older_than=0, delete_unverified=True)` left a `d5.manifest` and one whose
    id has the top bit set ([[LH-401]]).

    Its age is the store's reading alone ([[LH-575]], ADR 0179): the listing's ``Date`` against the stamp the store put
    on it, so a pod whose clock runs ahead removes nothing a commit may still be deciding on.
    """
    listing = list_under_at(f"{uri.rstrip('/')}/_versions", storage_options)
    lost: dict[str, datetime] = {}
    detached: set[str] = set()
    for listed in listing.objects:
        name = listed.path.rsplit("/", 1)[-1]
        staged_for = manifest_names.staged_version(name)
        if manifest_names.is_detached(name):
            detached.add(listed.path)
            lost[listed.path] = listed.modified
        elif staged_for is not None and staged_for <= version:
            lost[listed.path] = listed.modified
    return LostManifests(put_at=lost, detached=frozenset(detached), at=listing.at)


def _reclaim_staged_manifests(ds: lance.LanceDataset, *, result: DatasetResult, target: ExpiryTarget, vend: StorageOptions, policy: ExpiryPolicy) -> None:
    """Remove each manifest no commit can land (:func:`lost_staged_manifests`) once past its grace by the store's clock
    (:meth:`LostManifests.past`): the grace keeps a commit still deciding its outcome from losing the file."""
    lost = lost_staged_manifests(target.uri, target.storage_options, version=ds.version).past(policy.staged_grace)
    delete_objects(target.uri, vend, lost)
    result.staged_manifests_removed = len(lost)


def _count(ds: lance.LanceDataset, *, result: DatasetResult, target: ExpiryTarget, policy: ExpiryPolicy) -> None:
    """What the pass reads before it writes anything: the versions the policy would reclaim, and the fragments that keep a
    deleted row's bytes in one of the table's data directories."""
    if policy.cleanup_enabled:
        result.reclaimable_versions = target.reclaimable_versions if target.reclaimable_versions is not None else count_reclaimable(ds, policy)
    if target.data_directories:
        result.base_fragments_holding_deleted_rows = base_reclaim.fragments_holding_deleted_rows(ds, target.data_directories)


def _versions_due(result: DatasetResult, policy: ExpiryPolicy) -> bool:
    """Whether enough superseded versions are reclaimable for the pass to reclaim them."""
    return policy.cleanup_enabled and (result.reclaimable_versions or 0) >= policy.min_reclaimable


def _reclaim_versions(ds: lance.LanceDataset, *, result: DatasetResult, target: ExpiryTarget, vend: StorageOptions, policy: ExpiryPolicy) -> None:
    """Reclaim superseded versions once enough are reclaimable; tagged versions are EXEMPT.

    ``error_if_tagged_old_versions=False``: the default RAISES once any tag ages past ``older_than``, and a table's
    long-lived tag (a pipeline's ``stable``) would then stall reclamation on that dataset forever. Each transaction file the cleanup
    removes is recorded under the vend ([[LH-232]]); Lance records the rest itself.
    """
    if not _versions_due(result, policy):
        log.debug("maintenance_expiry_below_threshold", extra={"uri": result.uri, "reclaimable": result.reclaimable_versions})
        return
    with recording_removed_transactions(target.uri, vend):
        stats = ds.cleanup_old_versions(older_than=policy.older_than, retain_versions=policy.retain_versions, error_if_tagged_old_versions=False)
    result.old_versions_removed = stats.old_versions
    result.bytes_removed = stats.bytes_removed


def _reclaim_data_directories(ds: lance.LanceDataset, *, result: DatasetResult, target: ExpiryTarget, vend: StorageOptions) -> None:
    """Reclaim what no retained version references in the table's own data directories.

    After ``cleanup_old_versions``, which deletes the manifests and the root's files and leaves every base alone, so the
    versions it removed no longer hold a base file here ([[LH-286]]). Whatever the reclaimable-version count, because a
    base file a past pass found too young waits for a later one.
    """
    if not target.data_directories:
        return
    reclaimed = base_reclaim.reclaim(ds, target.data_directories, vend, now=target.now)
    result.base_files_removed, result.base_bytes_removed = reclaimed.files, reclaimed.bytes


def _deletes(result: DatasetResult, target: ExpiryTarget, policy: ExpiryPolicy) -> bool:
    """Whether this pass will delete: versions past the policy's threshold, or files in the table's data directories."""
    return _versions_due(result, policy) or (policy.cleanup_enabled and bool(target.data_directories))


def _history_held(result: DatasetResult, target: ExpiryTarget, policy: ExpiryPolicy) -> AbstractContextManager[Hold | None]:
    """The table's history held for a reclaim while a pass that deletes runs ([[LH-308]]); nothing held for one that does not.

    ``cleanup_old_versions`` reads the table's tags and branches once, when it starts, so a ref written while it runs can
    name a version it deletes. Only a pass that deletes holds the fence, so a table's ref writes wait on no pass that
    reclaims nothing.

    Raises:
        HistoryFencedError: A write of the table's tags or branches holds its history, or the table ended.
        ServiceUnavailableError: The catalog's database did not answer the take.
    """
    if target.history is None or not _deletes(result, target, policy):
        return nullcontext()
    return target.history.held(HistoryWork.RECLAIM)


def _dropped_since(target: ExpiryTarget) -> bool:
    """Whether the table was dropped into the trash since its pass read the trash, read again once its history is held.

    The table's pass reads the trash before it opens anything (:func:`maintenance.services.table_pass.run_table_pass`),
    and a recoverable drop lands at any time after: the catalog's drop door takes no history fence, since a drop refused
    while maintenance cleans would cost every caller more than this residual does. So a drop landing after this read is
    followed by one cleanup under the table's own policy, which may reclaim versions an undrop would otherwise restore.
    """
    if target.table_uuid is None or target.database is None:
        return False
    return target.database.read_blocking(partial(trash.keeps, uuid=target.table_uuid))


def _record_failure(result: DatasetResult, exc: BaseException) -> None:
    """A reclaim that raised: a ref Lance will never accept is a refusal, anything else a failure."""
    if (gate := classify_maintain_failure(str(exc))) is not None:
        log.warning("maintenance_ref_unmaintainable", extra={"uri": result.uri, "reason": str(exc)})
        result.refuse(str(exc), gate=gate)
        return
    result.fail(FailedAt.MAINTAIN, exc)


def expire_versions(target: ExpiryTarget, policy: ExpiryPolicy, *, opener: DatasetOpener | None = None) -> DatasetResult:
    """One dataset's version expiry. Never raises: a per-dataset failure is captured in ``error``.

    Opens the dataset, runs the refusal ladder that guards reclamation, then reclaims the versions and what they left in
    the table's data directories. A pass holding no vend deletes nothing, so it may hand down the handle its probe read
    (``opener``); one holding a vend opens under it, so every delete through the handle signs with the vend.
    """
    opened = _open(target, opener if target.write_options is None else None)
    if isinstance(opened, DatasetResult):
        return opened
    if (refused := _refusal(opened, target)) is not None:
        return refused
    result = opened.result(target.uri)
    result.table_id = target.table_id
    try:
        _count(opened.ds, result=result, target=target, policy=policy)
        if not policy.cleanup_enabled:
            # A table whose whole history is kept keeps every file that history could name.
            log.info("cleanup_disabled_by_policy", extra={"uri": result.uri})
            return result
        if (vend := target.write_options) is None:
            # A pass holding no vend writes nothing: versions that crossed the threshold since its probe counted them are
            # the next pass's.
            if _versions_due(result, policy):
                log.info("maintenance_reclaim_awaits_its_vend", extra={"uri": result.uri, "reclaimable": result.reclaimable_versions})
            return result
        with _history_held(result, target, policy) as hold:
            if _dropped_since(target):
                log.info("maintenance_table_trashed_mid_pass", extra={"uri": result.uri, "uuid": target.table_uuid})
                result.trashed = target.table_uuid
                return result
            _reclaim_versions(opened.ds, result=result, target=target, vend=vend, policy=policy)
            # A hold its renewals lost no longer keeps a ref write out, so the deletes that can stop here do, and the
            # data directories wait for the next pass.
            if hold is not None and hold.lost:
                log.warning("maintenance_history_hold_lost", extra={"uri": result.uri, "table_id": result.table_id})
                return result
            _reclaim_data_directories(opened.ds, result=result, target=target, vend=vend)
        # Whether or not any version is due: a lost staged manifest is no version's, so no ref's fence guards it, and a
        # pass that left it would find the table due again at once.
        _reclaim_staged_manifests(opened.ds, result=result, target=target, vend=vend, policy=policy)
    except HistoryFencedError as exc:
        log.info("maintenance_history_fenced", extra={"uri": result.uri, "table_id": result.table_id, "reason": str(exc)})
        result.skipped = HISTORY_FENCED
    except BaseException as exc:  # noqa: BLE001 — a Rust PANIC is not an Exception
        # A pyo3 panic derives from BaseException; measured on the live estate 2026-08-16, one escaping panic answered
        # the entire pass HTTP 500 and every other dataset lost its reclamation.
        if isinstance(exc, KeyboardInterrupt | SystemExit):
            raise
        _record_failure(result, exc)
    return result
