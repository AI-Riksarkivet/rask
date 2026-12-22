"""Version expiry: delete one dataset's superseded versions, and refuse the datasets where that would lose live data.

A pass deletes what `cleanup_old_versions` removes, the staged manifests no commit can land, and the files in the table's
own data directories that no retained version references. It commits nothing.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cached_property, partial
from typing import Any, Final, Literal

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
from lakehouse.lancekit.versions import cleanup_candidates, committed_at, replaced
from lakehouse.records import trash
from lakehouse.records.base_registry import RecordedBase
from lakehouse.records.history_holds import HistoryFencedError, HistoryWork, Hold, TableHistory
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.stored_objects import delete_objects, list_under_at, recording_removed_transactions
from lakehouse.table_paths import store_place
from maintenance.core.config import shared_lance_session
from maintenance.core.metrics import CatalogRefusal
from maintenance.services import base_reclaim


log = logging.getLogger(__name__)

#: Why a dataset was refused before anything was touched. A metric label, so a closed set.
type Gate = Literal["manifest_flags", "invalid_ref", "nested_branch", "governed_elsewhere", "unauthenticated", "vending_not_direct", "unnamed", "unidentified"]

#: Whether the table needs compacting or reindexing: `due` wrote its record, `clear` deleted it, `unnamed` found no
#: `__manifest` row naming the dataset, and `failed` could not decide and left the record as it was.
type DueVerdict = Literal["due", "clear", "unnamed", "failed"]


class FailedAt(StrEnum):
    """The step of a pass that failed, which decides what lineage event the pass emits."""

    OPEN = "open"
    REFS = "refs"
    MAINTAIN = "maintain"
    AUTO_CLEANUP = "auto_cleanup"
    COMMITTED_FILES = "committed files"


#: Why a pass did not maintain a dataset this time.
type Skip = Literal["policy_interval", "history_fenced", "policy_changed"]
#: A write of the table's tags or branches held its history.
HISTORY_FENCED: Final = "history_fenced"
#: The policy governing the dataset changed after the pass was planned under it.
POLICY_CHANGED: Final = "policy_changed"


class DatasetResult(BaseModel):
    """What one dataset's pass did, or why it did not run."""

    uri: str
    #: Why the pass left this dataset for another time; `None` when it ran.
    skipped: Skip | None = None
    #: Why this dataset was refused, and by which of the pass's gates or the catalog's answers.
    refused: str | None = None
    refused_by: Gate | CatalogRefusal | None = None
    #: The table id the catalog refused, when the refusal was the catalog's.
    refused_table_id: str | None = None
    #: The table's file format version as its manifest declares it; `None` when the manifest was not read.
    data_storage_version: str | None = None
    #: The manifest carries reader flag 256: its data files are at more than one file version. Nothing removes the flag,
    #: and pylance 11 and lancedb 0.34 cannot open the table.
    mixed_data_file_versions: bool = False
    #: The table's uuid when it was dropped into the trash after the pass began, so nothing was deleted.
    trashed: str | None = None
    #: How many versions the policy would remove when the pass looked; `None` when it did not count them.
    reclaimable_versions: int | None = None
    old_versions_removed: int = 0
    bytes_removed: int = 0
    #: Manifests no commit can land, removed by this pass.
    staged_manifests_removed: int = 0
    #: Files in the table's own data directories that no retained version references, removed by this pass.
    base_files_removed: int = 0
    base_bytes_removed: int = 0
    #: Fragments that keep a deleted row's bytes in one of the table's data directories. Only a compaction rewrites them,
    #: and the compaction gate refuses such a table.
    base_fragments_holding_deleted_rows: int = 0
    #: The files a commit added that were overwritten in place since, by path under the table.
    overwritten_files: list[str] = Field(default_factory=list)
    #: The table this dataset is, or whose branch it is, by name; `None` when no `__manifest` row names it.
    table_id: str | None = None
    #: The uuids of that table and its namespace, read only for a pass that emits a lineage event.
    uuids: DatasetUuids = Field(default_factory=DatasetUuids)
    due: DueVerdict | None = None
    #: The step that failed, then the cause.
    error: str | None = None
    #: The exception's class name.
    error_type: str | None = None
    failed_at: FailedAt | None = None
    #: Wall-clock seconds the pass took, or `None` when nothing was attempted.
    duration_seconds: float | None = None

    def park(self, reason: str, *, gate: CatalogRefusal, table_id: str | None) -> None:
        """Record that the catalog refused this dataset's table; nothing more is done to it in this pass."""
        self.refused = reason
        self.refused_by = gate
        self.refused_table_id = table_id

    def fail(self, step: FailedAt, cause: BaseException) -> DatasetResult:
        """This result, failed at `step` by `cause`."""
        self.error, self.error_type, self.failed_at = f"{step}: {cause}", type(cause).__name__, step
        return self

    def refuse(self, reason: str, *, gate: Gate) -> DatasetResult:
        """This result, refused by `gate`."""
        self.refused = reason
        self.refused_by = gate
        return self


class ExpiryPolicy(BaseModel):
    """The retention one dataset is expired under."""

    #: Versions older than this may go; `None` with `retain_versions` set keeps the last N. Never both `None`: pylance then
    #: applies a 14-day default of its own.
    older_than: timedelta | None
    retain_versions: int | None = None
    #: `False` keeps the whole version history, as a legal hold does.
    cleanup_enabled: bool = True
    #: The fewest reclaimable versions a cleanup runs for.
    min_reclaimable: int = Field(default=1, ge=1)
    #: How long a credential the catalog vends lives. A version replaced more recently may still be read under one, so it is
    #: kept whatever the bounds above say.
    readable_for: timedelta = timedelta(0)


class ExpiryTarget(BaseModel):
    """The dataset an expiry pass runs on, and what maintenance already knows about it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    uri: str
    #: What the pass reads with: maintenance's own session, which may read every table's history and write none.
    storage_options: StorageOptions
    #: What the pass deletes with: the catalog's credential for this table. With `None` it deletes nothing, and what it
    #: finds to delete waits for the next pass.
    write_options: StorageOptions | None = None
    table_id: str | None = None
    #: The table's own data directories; empty for a branch, whose files are its table's.
    data_directories: list[RecordedBase] = Field(default_factory=list)
    #: The pass's clock, which judges a data directory file's age and how long ago a version was replaced.
    now: datetime = Field(default_factory=lambda: datetime.now(UTC))
    #: The table's history, which the pass holds while it deletes; `None` holds nothing.
    history: TableHistory | None = None
    #: The table's uuid, by which the pass reads again, before it deletes, whether the table was dropped; `None` reads
    #: nothing.
    table_uuid: str | None = None
    database: SkipValidation[Database] | None = None
    #: Reads the policy that governs the dataset now, asked before the pass deletes; `None` keeps the policy it was given.
    policy_now: Callable[[], ExpiryPolicy] | None = None
    #: How many versions the policy would remove, when the probe already counted them on the handle this pass reads.
    reclaimable_versions: int | None = None

    @property
    def opened_with(self) -> StorageOptions:
        """What the pass opens the dataset with: Lance signs a cleanup with the options its handle was opened under."""
        return self.write_options or self.storage_options


class _Opened(BaseModel):
    """A dataset opened for expiry, with the manifest facts every outcome reports."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    ds: lance.LanceDataset
    reader_flags: int
    writer_flags: int
    data_storage_version: str | None
    mixed: bool

    @cached_property
    def versions(self) -> Sequence[Mapping[str, Any]]:
        """The ref's versions, listed once because Lance reads every retained manifest to list them."""
        return self.ds.versions()

    def result(self, uri: str) -> DatasetResult:
        return DatasetResult(uri=uri, data_storage_version=self.data_storage_version, mixed_data_file_versions=self.mixed)


#: The prefix pylance puts on every refusal of a ref's name; the text after it varies.
_INVALID_REF = "Ref is invalid:"


def classify_maintain_failure(message: str) -> Literal["invalid_ref"] | None:
    """`invalid_ref` for a branch directory whose name Lance will not parse, which no retry clears; `None` for a failure."""
    return "invalid_ref" if message.startswith(_INVALID_REF) else None


def _branches_inside(ds: lance.LanceDataset, uri: str) -> list[str]:
    """The branches whose directory lies inside the branch at `uri`; none when `uri` is no branch.

    Lance reads `tree/a/_versions/` as branch `a`'s versions, so a branch named `a/_versions` looks like part of `a`'s
    history: on pylance 12.0.0 `cleanup_old_versions` on `a` deleted that branch's manifests. `branches.list()` answers
    the whole table's branches from a branch's handle too.
    """
    if f"/{BRANCH_CONTAINER}/" not in uri:
        return []
    names = list(ds.branches.list())
    own = branch_named_by(uri, names)
    return [] if own is None else branches_inside(own, names)


def _refuse_a_branch_with_branches_inside(opened: _Opened, uri: str) -> DatasetResult | None:
    """The `nested_branch` refusal for `uri`, a failure when its refs cannot be read, or `None` to proceed."""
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
    """The `manifest_flags` refusal when the manifest sets a feature cleanup cannot handle, else `None`.

    A shallow clone (flag 16) is admitted: `cleanup_old_versions` deletes under the clone's own root and leaves its
    source's files alone (measured on pylance 9.0.0).
    """
    refusal = describe_gc_unsupported_flags(opened.reader_flags, opened.writer_flags)
    if refusal is None:
        return None
    log.warning("maintenance_refused_unsupported_features", extra={"uri": uri, "reason": refusal})
    return opened.result(uri).refuse(refusal, gate="manifest_flags")


class DatasetOpener:
    """One open of the dataset at `uri`, shared by a pass's readers.

    The first call opens it; every call answers that handle or raises that open's error again. A reader that deletes, or
    that must see what was committed since, opens its own.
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

    pylance itself refuses to open a manifest whose flags it does not know. That is reported as a refusal; as a failed
    open it would look transient, and no lineage event would tell of it.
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
    """The refusal of the first gate this dataset does not pass, or `None` to go on."""
    return _refuse_a_branch_with_branches_inside(opened, target.uri) or _refuse_unsupported_flags(opened, target.uri)


def released_at(versions: Sequence[Mapping[str, Any]], policy: ExpiryPolicy) -> list[datetime]:
    """The earliest time each superseded one of `versions` may be removed, soonest first.

    It has then passed `older_than`, and every credential vended while it was current has expired. A tag, a branch or
    `retain_versions` may keep it longer.
    """
    older_than = policy.older_than or timedelta(0)
    return sorted(max(committed_at(entry) + older_than, at + policy.readable_for) for entry, at in replaced(versions))


def count_reclaimable(ds: lance.LanceDataset, policy: ExpiryPolicy, versions: Sequence[Mapping[str, Any]], *, now: datetime, at: datetime | None = None) -> int:
    """How many of `versions`, as `ds.versions()` lists them, a cleanup at `at` (`now` by default) would remove.

    Lance itself answers, given the arguments the cleanup takes and `older_than` shifted to `at`. It reads every manifest
    of the ref and fails if one cannot be read, so it is asked only once some version may be removed.
    """
    at = at or now
    if not any(released <= at for released in released_at(versions, policy)):
        return 0
    explained = ds.explain_cleanup_old_versions(
        older_than=policy.older_than - (at - now) if policy.older_than is not None else None,
        retain_versions=policy.retain_versions,
        versions=cleanup_candidates(versions, readable_for=policy.readable_for, now=at),
        error_if_tagged_old_versions=False,
    )
    return explained.stats.old_versions


#: How long a manifest staged for a version the ref already holds is kept, so a commit still deciding its outcome does not
#: lose it.
STAGED_MANIFEST_GRACE: Final = timedelta(minutes=10)
#: How long a detached manifest is kept. A commit still at work may be reading it; an hour is far past the catalog's
#: request deadline (300 s by default).
DETACHED_MANIFEST_GRACE: Final = timedelta(hours=1)


class LostManifests(BaseModel):
    """The manifests under a ref that no commit can land.

    Ages are read by the store's clock alone (ADR 0179), so a pod whose clock runs ahead deletes nothing a commit may
    still need.
    """

    model_config = ConfigDict(frozen=True)

    #: Each manifest's store path, with the store's stamp on it.
    put_at: dict[str, datetime]
    #: The detached ones among them.
    detached: frozenset[str] = frozenset()
    #: The store's clock when it listed them.
    at: datetime

    def _due(self, path: str) -> datetime:
        return self.put_at[path] + (DETACHED_MANIFEST_GRACE if path in self.detached else STAGED_MANIFEST_GRACE)

    def past(self) -> list[str]:
        """The ones past their grace at the listing."""
        return [path for path in self.put_at if self._due(path) <= self.at]

    def due_in(self) -> timedelta | None:
        """How long after the listing the first one passes its grace; `None` when there is none."""
        return min(self._due(path) for path in self.put_at) - self.at if self.put_at else None


def lost_staged_manifests(uri: str, storage_options: StorageOptions, *, version: int) -> LostManifests:
    """The manifests under the ref at `uri` that no commit can land; `version` is the ref's latest.

    One kind is staged for a version the ref already holds: a writer that lost the race cannot delete its own, since the
    write tier grants no delete. The other is detached: the catalog writes one per commit and deletes it within the
    request, so an old one is from a commit that died. A manifest staged for a later version is a commit in flight and is
    left out.

    `cleanup_old_versions` removes neither kind (pylance 13.0.0), and every open of the table lists them.
    """
    listing = list_under_at(f"{store_place(uri)}/_versions", storage_options)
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


def _reclaim_staged_manifests(ds: lance.LanceDataset, *, result: DatasetResult, target: ExpiryTarget, vend: StorageOptions) -> None:
    lost = lost_staged_manifests(target.uri, target.storage_options, version=ds.version).past()
    delete_objects(target.uri, vend, lost)
    result.staged_manifests_removed = len(lost)


def _count(opened: _Opened, *, result: DatasetResult, target: ExpiryTarget, policy: ExpiryPolicy) -> None:
    """Count, on `result`, the versions the policy would remove and the fragments that keep deleted rows' bytes."""
    if policy.cleanup_enabled:
        counted = target.reclaimable_versions
        result.reclaimable_versions = counted if counted is not None else count_reclaimable(opened.ds, policy, opened.versions, now=target.now)
    if target.data_directories:
        result.base_fragments_holding_deleted_rows = base_reclaim.fragments_holding_deleted_rows(opened.ds, target.data_directories)


def _versions_due(result: DatasetResult, policy: ExpiryPolicy) -> bool:
    return policy.cleanup_enabled and (result.reclaimable_versions or 0) >= policy.min_reclaimable


def _reclaim_versions(opened: _Opened, *, result: DatasetResult, target: ExpiryTarget, vend: StorageOptions, policy: ExpiryPolicy) -> None:
    """Remove superseded versions once enough may go; tagged versions stay.

    `error_if_tagged_old_versions=False`, because by default Lance raises once any tagged version is older than
    `older_than`, and one long-lived tag would stop every cleanup of the dataset.
    """
    if not _versions_due(result, policy):
        log.debug("maintenance_expiry_below_threshold", extra={"uri": result.uri, "reclaimable": result.reclaimable_versions})
        return
    with recording_removed_transactions(store_place(target.uri), vend):
        stats = opened.ds.cleanup_old_versions(
            older_than=policy.older_than,
            retain_versions=policy.retain_versions,
            versions=cleanup_candidates(opened.versions, readable_for=policy.readable_for, now=target.now),
            error_if_tagged_old_versions=False,
        )
    result.old_versions_removed = stats.old_versions
    result.bytes_removed = stats.bytes_removed


def _reclaim_data_directories(ds: lance.LanceDataset, *, result: DatasetResult, target: ExpiryTarget, vend: StorageOptions) -> None:
    """Delete what no retained version references in the table's own data directories.

    It runs after `cleanup_old_versions`, which leaves these directories alone, so the versions just removed no longer
    hold a file here. It runs whatever the number of reclaimable versions, for the files an earlier pass found too young.
    """
    if not target.data_directories:
        return
    reclaimed = base_reclaim.reclaim(ds, target.data_directories, vend, now=target.now)
    result.base_files_removed, result.base_bytes_removed = reclaimed.files, reclaimed.bytes


def _deletes(result: DatasetResult, target: ExpiryTarget, policy: ExpiryPolicy) -> bool:
    """Whether this pass may delete versions, or files in the table's data directories."""
    return _versions_due(result, policy) or (policy.cleanup_enabled and bool(target.data_directories))


def _history_held(result: DatasetResult, target: ExpiryTarget, policy: ExpiryPolicy) -> AbstractContextManager[Hold | None]:
    """Hold the table's history against writes of its tags and branches, when this pass deletes.

    `cleanup_old_versions` reads the tags and branches once, when it starts, so one written while it runs could name a
    version it deletes.

    Raises:
        HistoryFencedError: A write of the table's tags or branches holds its history, or the table ended.
        ServiceUnavailableError: The catalog's database did not answer the take.
    """
    if target.history is None or not _deletes(result, target, policy):
        return nullcontext()
    return target.history.held(HistoryWork.RECLAIM)


def _dropped_since(target: ExpiryTarget) -> bool:
    """Whether the table was dropped into the trash since its pass began.

    A drop does not wait for the history hold, so one that lands after this read is still followed by one cleanup under
    the table's policy, which may remove versions an undrop would have restored.
    """
    if target.table_uuid is None or target.database is None:
        return False
    return target.database.read_blocking(partial(trash.keeps, uuid=target.table_uuid))


def _policy_changed_since(target: ExpiryTarget, planned: ExpiryPolicy) -> bool:
    """Whether another policy than `planned` governs the dataset now, in which case the pass must delete nothing.

    Setting a policy does not wait for the history hold, so one set after this read is still followed by one cleanup
    under the policy it replaced.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer, so what governs the table is unknown.
    """
    return target.policy_now is not None and target.policy_now() != planned


def _record_failure(result: DatasetResult, exc: BaseException) -> None:
    """Record what a pass raised: a ref name Lance never accepts is a refusal, anything else a failure."""
    if (gate := classify_maintain_failure(str(exc))) is not None:
        log.warning("maintenance_ref_unmaintainable", extra={"uri": result.uri, "reason": str(exc)})
        result.refuse(str(exc), gate=gate)
        return
    result.fail(FailedAt.MAINTAIN, exc)


def expire_versions(target: ExpiryTarget, policy: ExpiryPolicy, *, opener: DatasetOpener | None = None) -> DatasetResult:
    """Expire one dataset's versions under `policy`; never raises, a failure is in the result's `error`.

    `opener` is the handle the probe read, used only by a pass with no `write_options`: one that deletes opens the
    dataset under those options.
    """
    opened = _open(target, opener if target.write_options is None else None)
    if isinstance(opened, DatasetResult):
        return opened
    if (refused := _refusal(opened, target)) is not None:
        return refused
    result = opened.result(target.uri)
    result.table_id = target.table_id
    try:
        _count(opened, result=result, target=target, policy=policy)
        if not policy.cleanup_enabled:
            log.info("cleanup_disabled_by_policy", extra={"uri": result.uri})
            return result
        if (vend := target.write_options) is None:
            # Versions that crossed the threshold since the probe counted them wait for the next pass.
            if _versions_due(result, policy):
                log.info("maintenance_reclaim_awaits_its_vend", extra={"uri": result.uri, "reclaimable": result.reclaimable_versions})
            return result
        with _history_held(result, target, policy) as hold:
            if _dropped_since(target):
                log.info("maintenance_table_trashed_mid_pass", extra={"uri": result.uri, "uuid": target.table_uuid})
                result.trashed = target.table_uuid
                return result
            if _policy_changed_since(target, policy):
                log.info("maintenance_policy_changed_mid_pass", extra={"uri": result.uri, "uuid": target.table_uuid})
                result.skipped = POLICY_CHANGED
                return result
            _reclaim_versions(opened, result=result, target=target, vend=vend, policy=policy)
            # A lost hold no longer keeps a tag or branch write out, so the pass stops deleting here.
            if hold is not None and hold.lost:
                log.warning("maintenance_history_hold_lost", extra={"uri": result.uri, "table_id": result.table_id})
                return result
            _reclaim_data_directories(opened.ds, result=result, target=target, vend=vend)
        # Outside the hold, since no tag or branch can name these; and whether or not a version is due, since a table that
        # keeps one is due again at once.
        _reclaim_staged_manifests(opened.ds, result=result, target=target, vend=vend)
    except HistoryFencedError as exc:
        log.info("maintenance_history_fenced", extra={"uri": result.uri, "table_id": result.table_id, "reason": str(exc)})
        result.skipped = HISTORY_FENCED
    except BaseException as exc:
        # A panic in Lance's Rust code is a BaseException; escaping, it would end the pass for the table's other datasets.
        if isinstance(exc, KeyboardInterrupt | SystemExit):
            raise
        _record_failure(result, exc)
    return result
