"""Finds the files under a dataset that no live version references. It only reads; the table's orphan check deletes.

A file is referenced when any version still in `_versions/` cites it. An older version is readable until its manifest is
deleted, so judging by the latest version alone would name live files as garbage.

Lance's own cleanup deletes most unreferenced files once they are 7 days old. It never lists a transaction or deletion
file written after the earliest retained manifest's commit, whatever flag it is given, so those stand until the orphan
check deletes them. `OrphanFile.reclaimable_by_lance` says which a file is.
"""

import logging
import time
from collections.abc import Iterator

import lance
import pyarrow.fs as pafs
from pydantic import BaseModel, Field

from lakehouse.lancekit import branch_layout, lance_session
from lakehouse.lancekit.features import unsupported_features, unsupported_features_from_open_error
from lakehouse.lancekit.versions import committed_at
from lakehouse.storage.options import StorageOptions
from maintenance.core.config import shared_lance_session


log = logging.getLogger(__name__)


class _FilesPastTheCeiling(Exception):
    """A dataset's live versions reference more than `_MAX_REFERENCED_FILES` files."""

    def __init__(self, dataset_uri: str, files: int) -> None:
        super().__init__(
            f"{dataset_uri}: {files} referenced files exceed the {_MAX_REFERENCED_FILES}-file ceiling, so its unreferenced files were not looked for"
        )


class _ListingPastTheCeiling(Exception):
    """More than `_MAX_LISTED_FILES` files lie under a dataset."""

    def __init__(self, dataset_uri: str) -> None:
        super().__init__(f"{dataset_uri}: more than {_MAX_LISTED_FILES} files lie under it, past the listing ceiling, so its unreferenced files were not named")


class _HistoryPastTheCeiling(Exception):
    """A dataset keeps more than `_MAX_VERSIONS` live versions."""

    def __init__(self, dataset_uri: str, versions: int) -> None:
        super().__init__(f"{dataset_uri}: {versions} versions exceed the {_MAX_VERSIONS}-version ceiling, so its unreferenced files were not looked for")


class _ReferencedElsewhere(Exception):
    """A referenced file is not under the dataset's root, so subtracting from the root's listing proves nothing."""

    def __init__(self, dataset_uri: str, missing: set[str]) -> None:
        super().__init__(
            f"{dataset_uri}: {len(missing)} referenced file(s) are not listed under it (e.g. {min(missing)}) — a file of the"
            " dataset lives under another root (shallow clone / multi-base) or is gone, so a listing of its root cannot be subtracted"
        )


_DATA_DIR = "data"
_DELETIONS_DIR = "_deletions"
_INDICES_DIR = "_indices"
_TRANSACTIONS_DIR = "_transactions"
_VERSIONS_DIR = "_versions"
#: Tags and branch pointers. No manifest references them, and deleting a tag's file would unpin the version it keeps.
_REFS_DIR = "_refs"

#: `tree/<branch>/` holds a whole dataset of its own.
_TREE_DIR = "tree"

_MEM_WAL_WHY = (
    "has MemWAL shards — WAL entries and SSTable datasets that no base-table "
    "manifest references. Reclaiming there needs the shard manifests, and the spec warns that "
    "deleting WAL files WEAKENS writer fencing (fencing detects a stalled writer by a "
    "put-if-not-exists COLLISION, which GC removes)"
)

#: An empty marker at the dataset's root that no manifest references.
_RESERVED_MARKER = ".lance-reserved"

#: The `type` that `tracked_files()` gives a data file (pylance 13.0.0).
_TRACKED_DATA_FILE = "data file"

#: Each ceiling bounds the time or memory of one scan. A dataset past one is left out whole: half of a referenced set
#: would name live files as orphans.
_MAX_VERSIONS = 500

_MAX_REFERENCED_FILES = 50_000

#: A writer that keeps crashing leaves files that no version references, so only this ceiling bounds them (about 1.4 KiB
#: of memory a file).
_MAX_LISTED_FILES = 100_000

#: Lance's cleanup lists these kinds whatever the retained versions are (lance v13.0.0), so age alone clears them.
_LISTED_PAST_THE_FLOOR_KINDS = frozenset({"data", "indices"})


class OrphanFile(BaseModel):
    """One file under a dataset that no live version references."""

    #: The dataset's URI.
    dataset: str
    #: Relative to the dataset, such as `_transactions/3-<uuid>.txn`.
    path: str
    #: data, deletions, indices, transactions, versions, refs or other.
    kind: str
    size_bytes: int = 0
    #: True when Lance's own cleanup deletes the file once it is old enough, false when it never lists it, and `None`
    #: when the versions could not be read to tell.
    reclaimable_by_lance: bool | None = None
    mtime_epoch: float = 0.0


class DatasetOrphanScan(BaseModel):
    """One dataset's result. When `checked` is false nothing was judged, and an empty `orphans` does not mean clean."""

    dataset: str
    checked: bool
    orphans: list[OrphanFile] = Field(default_factory=list)
    versions_scanned: int = 0
    reason: str | None = None
    #: True when a rule leaves the dataset out: a layout the scan cannot judge, or a size past a ceiling. False beside
    #: `checked=False` means the scan failed and a later one may succeed.
    excluded: bool = False


def _kind_of(rel_path: str) -> str:
    head = rel_path.split("/", 1)[0]
    return {
        _DATA_DIR: "data",
        _DELETIONS_DIR: "deletions",
        _INDICES_DIR: "indices",
        _TRANSACTIONS_DIR: "transactions",
        _VERSIONS_DIR: "versions",
        _REFS_DIR: "refs",
    }.get(head, "other")


def open_dataset(dataset_uri: str, storage_options: StorageOptions | None = None) -> lance.LanceDataset:
    """Open a dataset on the process's shared, bounded Lance session."""
    return lance_session.open_dataset(
        dataset_uri, storage_options=None if storage_options is None else storage_options.in_clear(), session=shared_lance_session()
    )


def referenced_paths_of(ds: lance.LanceDataset, dataset_uri: str) -> tuple[set[str], int]:
    """Every path a live version references, relative to the dataset, and how many versions there are.

    A path ending in `/` references the whole directory. Each data file adds its blob directory (`data/<stem>/`) that way,
    since `tracked_files()` does not name the blobs beside a data file.

    Raises:
        _HistoryPastTheCeiling: The dataset keeps more than `_MAX_VERSIONS` versions.
    """
    versions = len(ds.version_refs())
    if versions > _MAX_VERSIONS:
        raise _HistoryPastTheCeiling(dataset_uri, versions)
    referenced: set[str] = set()
    for batch in ds.tracked_files():
        for path, kind in zip(batch.column("path").to_pylist(), batch.column("type").to_pylist(), strict=True):
            referenced.add(path)
            if kind == _TRACKED_DATA_FILE:
                referenced.add(f"{path.removesuffix('.lance')}/")
    return referenced, versions


def _unscannable_reason(ds: lance.LanceDataset, *, fs: pafs.FileSystem, prefix: str) -> str | None:
    """Why subtracting the referenced files from the listing would name live files as orphans here, or `None`.

    That is so for a manifest with a feature flag this code does not know, for branches, and for MemWAL shards: the main
    branch's manifests reference no file of either. Branches set no flag, so the directory is looked for.

    Maintenance's own store session may read no data, deletion or index file, so nothing here asks about one by key.
    """
    if (refusal := unsupported_features(ds)) is not None:
        return f"{prefix}: {refusal}"

    try:
        branches = fs.get_file_info(f"{prefix}/{_TREE_DIR}").type == pafs.FileType.Directory
        mem_wal = next(
            (
                info.base_name
                for info in fs.get_file_info(pafs.FileSelector(prefix, allow_not_found=True))
                if info.type == pafs.FileType.Directory and branch_layout.is_mem_wal_dir(info.base_name)
            ),
            None,
        )
    except Exception as exc:
        # An absent directory does not raise, so this is a store that failed: the layout is unknown, which is not safe.
        log.warning("orphan_layout_probe_failed", extra={"prefix": prefix}, exc_info=exc)
        return f"{prefix}: layout probe failed ({type(exc).__name__}: {exc}) — cannot certify the dataset is scannable"
    if branches:
        return (
            f"{prefix}: has branches (`tree/`), whose files are unreferenced by the main branch BY CONSTRUCTION — scanning would report every branch as garbage"
        )
    if mem_wal is not None:
        return f"{prefix}: {_MEM_WAL_WHY} (`{mem_wal}/`)"
    return None


def _classify_against_floor(orphans: list[OrphanFile], ds: lance.LanceDataset, dataset_uri: str) -> None:
    """Set `reclaimable_by_lance` on each orphan.

    The floor is the commit time of the earliest retained manifest: Lance's cleanup lists no transaction or deletion file
    modified after it. Both sides are compared as epochs, since `versions()` gives naive local times and a listing gives
    UTC. When the floor cannot be read, those files keep `None`.
    """
    floor_bound = [orphan for orphan in orphans if orphan.kind not in _LISTED_PAST_THE_FLOOR_KINDS]
    for orphan in orphans:
        if orphan.kind in _LISTED_PAST_THE_FLOOR_KINDS:
            orphan.reclaimable_by_lance = True
    if not floor_bound:
        return
    try:
        floor = min(committed_at(v).timestamp() for v in ds.versions())
    except Exception as exc:  # noqa: BLE001 — an unread floor leaves the class unknown
        log.warning("orphan_floor_unreadable", extra={"dataset": dataset_uri, "error": str(exc)})
        return
    for orphan in floor_bound:
        orphan.reclaimable_by_lance = listed_at_or_below(orphan.mtime_epoch, floor)


def listed_at_or_below(mtime_epoch: float, floor: float) -> bool:
    """Whether a file listed at `mtime_epoch` was surely modified at or before `floor`.

    An S3 listing can drop the fraction of a second (pyarrow does on RustFS 1.0.3), so a whole-second time stands for any
    moment of that second.
    """
    latest = mtime_epoch + 1 if mtime_epoch.is_integer() else mtime_epoch
    return latest <= floor


def surely_before(mtime_epoch: float, instant: float) -> bool:
    """Whether a file listed at `mtime_epoch` was surely modified before `instant`, by the rule of `listed_at_or_below`."""
    return mtime_epoch + 1 <= instant if mtime_epoch.is_integer() else mtime_epoch < instant


def scan_dataset(fs: pafs.FileSystem, dataset_uri: str, *, prefix: str, storage_options: StorageOptions | None = None) -> DatasetOrphanScan:
    """List one dataset's files and name those no live version references. Never raises.

    A dataset that cannot be read comes back `checked=False` with no orphans. A file modified after the scan began is no
    orphan: it may belong to a commit that landed while the scan read.

    Args:
        fs: The filesystem the dataset is on.
        dataset_uri: The URI Lance opens.
        prefix: The same place as `fs` spells it, without a scheme.
        storage_options: What the read is signed with.
    """
    read_at = time.time()
    try:
        ds = open_dataset(dataset_uri, storage_options)
        referenced, versions = referenced_paths_of(ds, dataset_uri)
        if (files := sum(1 for rel in referenced if not rel.endswith("/"))) > _MAX_REFERENCED_FILES:
            raise _FilesPastTheCeiling(dataset_uri, files)
    except (_HistoryPastTheCeiling, _FilesPastTheCeiling) as exc:
        log.warning("orphan_scan_skipped", extra={"dataset": dataset_uri, "reason": str(exc)})
        return DatasetOrphanScan(dataset=dataset_uri, checked=False, reason=str(exc), excluded=True)
    except Exception as exc:
        # pylance refuses to open a manifest with a flag it does not know. No later scan would do better, so that is an
        # exclusion; any other failure may pass.
        refusal = unsupported_features_from_open_error(exc)
        reason = f"{prefix}: {refusal}" if refusal is not None else f"{type(exc).__name__}: {exc}"
        log.warning("orphan_scan_unreadable", extra={"dataset": dataset_uri, "error": str(exc)}, exc_info=exc)
        return DatasetOrphanScan(dataset=dataset_uri, checked=False, reason=reason, excluded=refusal is not None)

    if (unscannable := _unscannable_reason(ds, fs=fs, prefix=prefix)) is not None:
        log.warning("orphan_scan_skipped", extra={"dataset": dataset_uri, "reason": unscannable})
        return DatasetOrphanScan(dataset=dataset_uri, checked=False, versions_scanned=versions, reason=unscannable, excluded=True)

    try:
        orphans = _unreferenced(_listed(ds), referenced, dataset_uri, read_at=read_at)
    except (_ListingPastTheCeiling, _ReferencedElsewhere) as exc:
        log.warning("orphan_scan_skipped", extra={"dataset": dataset_uri, "reason": str(exc)})
        return DatasetOrphanScan(dataset=dataset_uri, checked=False, versions_scanned=versions, reason=str(exc), excluded=True)
    except Exception as exc:
        log.warning("orphan_listing_failed", extra={"dataset": dataset_uri, "error": str(exc)}, exc_info=exc)
        return DatasetOrphanScan(dataset=dataset_uri, checked=False, versions_scanned=versions, reason=f"listing failed: {exc}")
    _classify_against_floor(orphans, ds, dataset_uri)
    return DatasetOrphanScan(dataset=dataset_uri, checked=True, orphans=orphans, versions_scanned=versions)


def _listed(ds: lance.LanceDataset) -> Iterator[tuple[str, int, float]]:
    """Every file under the dataset as its relative path, size and mtime epoch, read a batch at a time."""
    for batch in ds.all_files():
        paths, sizes, modified = (batch.column(name).to_pylist() for name in ("path", "size_bytes", "last_modified"))
        for path, size, at in zip(paths, sizes, modified, strict=True):
            yield str(path), int(size or 0), float(at.timestamp()) if at is not None else 0.0


def _unreferenced(listed: Iterator[tuple[str, int, float]], referenced: set[str], dataset_uri: str, *, read_at: float) -> list[OrphanFile]:
    """The listed files that no live version references and that were surely modified before `read_at`.

    Raises:
        _ListingPastTheCeiling: More than `_MAX_LISTED_FILES` files were listed.
        _ReferencedElsewhere: A referenced file was not listed.
    """
    orphans: list[OrphanFile] = []
    listed_referenced: set[str] = set()

    referenced_dirs = tuple(d for d in referenced if d.endswith("/"))

    for count, (rel, size, mtime) in enumerate(listed, start=1):
        if count > _MAX_LISTED_FILES:
            raise _ListingPastTheCeiling(dataset_uri)
        if rel in referenced:
            listed_referenced.add(rel)
            continue
        if rel.startswith(referenced_dirs):
            continue
        # A manifest is what makes a version live, and a ref keeps one: neither is ever garbage.
        if rel.startswith((f"{_VERSIONS_DIR}/", f"{_REFS_DIR}/")) or rel == _RESERVED_MARKER:
            continue
        if not surely_before(mtime, read_at):
            continue
        orphans.append(OrphanFile(dataset=dataset_uri, path=rel, kind=_kind_of(rel), size_bytes=size, mtime_epoch=mtime))
    if missing := {rel for rel in referenced if not rel.endswith("/")} - listed_referenced:
        raise _ReferencedElsewhere(dataset_uri, missing)
    return orphans
