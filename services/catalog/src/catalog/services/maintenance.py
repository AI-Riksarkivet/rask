"""Removes a table's old versions on request, and refuses to compact or clean a layout that is unsafe to rewrite.

The current version, a tagged version and one a branch was cut from are never removed. `run_gc` skips a pinned version,
and `delete_versions`, whose caller names the versions, refuses it.
"""

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Protocol

from lance_namespace import InvalidInputError, InvalidTableStateError, UnsupportedOperationError

from catalog.core.version_retention import ExplainedDataset, fork_versions, reclaimable_versions, recorded_branch, tag_versions
from catalog.schemas import GcPreview, GcRunResult
from lakehouse.compaction_gate import compaction_refusal
from lakehouse.lancekit import branch_layout
from lakehouse.lancekit.features import FragmentCarrier, ManifestCarrier, describe_gc_unsupported_flags, manifest_feature_flags
from lakehouse.lancekit.versions import cleanup_candidates


if TYPE_CHECKING:
    from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


class TagIndex(Protocol):
    """A dataset's tags. It lists the tags of every branch, whichever branch the handle is on."""

    def list(self) -> Mapping[str, Mapping[str, object]]: ...


class BranchIndex(Protocol):
    """A dataset's branches, each with the version it was cut from."""

    def list(self) -> Mapping[str, Mapping[str, object]]: ...


class VersionedDataset(Protocol):
    """A dataset's versions, and the tags and branches that pin them."""

    @property
    def version(self) -> int: ...

    @property
    def tags(self) -> TagIndex: ...

    @property
    def branches(self) -> BranchIndex: ...

    def versions(self) -> Sequence[Mapping[str, Any]]: ...


class PreviewedDataset(VersionedDataset, ExplainedDataset, Protocol):
    """A dataset that can also say what a cleanup would remove."""


class ReclaimableDataset(VersionedDataset, ManifestCarrier, Protocol):
    """A dataset whose old versions can be removed by age."""

    def cleanup_old_versions(self, *, older_than: timedelta, retain_versions: int | None, versions: list[int], error_if_tagged_old_versions: bool) -> Any: ...  # noqa: ANN401 — pylance returns an untyped stats object


class VersionDeletableDataset(VersionedDataset, ManifestCarrier, Protocol):
    """A dataset whose versions can be removed by number."""

    def cleanup_old_versions(self, *, versions: list[int], error_if_tagged_old_versions: bool) -> Any: ...  # noqa: ANN401 — pylance returns an untyped stats object


def require_compactable(ds: FragmentCarrier, table_location: str, storage_options: StorageOptions) -> None:
    """Refuse to compact a dataset where that would copy data it shares with another table, as in a shallow clone.

    Args:
        ds: The dataset, which may be on a branch.
        table_location: The root of the table, for a branch too. A base inside it is the table's own.
        storage_options: The options of the table's store. Without them a base on S3 is looked for on the local disk and
            not found, and a real clone would pass.

    Raises:
        UnsupportedOperationError: The dataset must not be compacted, or its layout could not be read.
    """
    if (reason := compaction_refusal(ds, table_location, storage_options)) is not None:
        raise UnsupportedOperationError(f"compaction refused: {reason}. Compacting here could rewrite bytes this dataset does not own.")


def require_reclaimable(ds: ManifestCarrier) -> None:
    """Refuse to remove versions of a dataset that sets a feature flag this code does not support.

    A shallow clone is allowed, since a cleanup removes only files under the dataset's own root. So is a table that has
    a registered clone: the clone's tag pins the version it reads.

    Raises:
        UnsupportedOperationError: The dataset sets such a flag.
    """
    reader, writer = manifest_feature_flags(ds)
    if (reason := describe_gc_unsupported_flags(reader, writer)) is not None:
        raise UnsupportedOperationError(
            f"maintenance refused: {reason}. Reclaiming versions here would act on a layout this pass cannot correctly rewrite — "
            "maintenance's version-reclamation gate refuses it too."
        )


def preview_gc(ds: PreviewedDataset, *, branch: str | None, retention_days: int | None, retain_versions: int | None, readable_for: timedelta) -> GcPreview:
    """The versions `run_gc` would remove with the same arguments, and the tags that protect others.

    Args:
        ds: The dataset, on the branch to clean.
        branch: That branch, or `None` for main. pylance does not say which branch a handle is on.
        retention_days: The age a version must exceed.
        retain_versions: The number of latest versions to keep.
        readable_for: The lifetime of a vended credential. A version replaced more recently is not offered, since such a
            credential may still read it.
    """
    current = int(ds.version)
    held = ds.versions()
    # The same arguments as in `run_gc`, or the preview would differ from the run.
    candidates = cleanup_candidates(held, readable_for=readable_for, now=datetime.now(UTC))
    eligible = reclaimable_versions(ds, older_than=_age_bound(retention_days), retain_versions=retain_versions, candidates=candidates)
    return GcPreview(
        current_version=current,
        total_versions=len(held),
        eligible_versions=eligible,
        protected_tags=tag_versions(ds, branch),
        retention_days=retention_days,
        retain_versions=retain_versions,
    )


def refuse_a_reclaim_over_nested_branches(ds: VersionedDataset, branch: str | None) -> None:
    """Refuse to clean a branch that has another branch inside its directory.

    Lance reads everything under `tree/<branch>/_versions/` as that branch's versions. A cleanup of `a` would delete the
    manifests of a branch named `a/_versions`. The catalog refuses to create such a name, but another client can.

    Raises:
        InvalidTableStateError: There is such a branch.
    """
    ref = recorded_branch(branch)
    if ref is not None and (nested := branch_layout.branches_inside(ref, ds.branches.list())):
        raise InvalidTableStateError(
            f"refused: branches {nested} lie inside branch {ref!r}'s directory, and a reclaim of {ref!r} would delete their files. Nothing was deleted"
        )


def _age_bound(retention_days: int | None) -> timedelta:
    return timedelta(days=retention_days) if retention_days else timedelta(0)


def run_gc(
    ds: ReclaimableDataset, *, retention_days: int | None, retain_versions: int | None, readable_for: timedelta, branch: str | None = None
) -> GcRunResult:
    """Delete old versions and the data only they use. The arguments are those of `preview_gc`.

    Raises:
        UnsupportedOperationError: The dataset sets a feature flag this code does not support.
        InvalidTableStateError: Another branch lies inside the branch's directory.
    """
    require_reclaimable(ds)
    refuse_a_reclaim_over_nested_branches(ds, branch)
    stats: Any = ds.cleanup_old_versions(
        older_than=_age_bound(retention_days),
        retain_versions=retain_versions,
        versions=cleanup_candidates(ds.versions(), readable_for=readable_for, now=datetime.now(UTC)),
        error_if_tagged_old_versions=False,
    )
    return GcRunResult(
        ok=True,
        old_versions_removed=int(getattr(stats, "old_versions", 0) or 0),
        bytes_removed=int(getattr(stats, "bytes_removed", 0) or 0),
    )


#: The `end_version` that means "through the latest version" in the namespace spec.
THROUGH_LATEST: Final = -1


def versions_in_ranges(ranges: Sequence[tuple[int, int]], *, current: int) -> list[int]:
    """The versions named by `ranges`, each a start (inclusive) and an end (exclusive).

    Raises:
        InvalidInputError: There is no range, a range is empty, or a range reaches the current version. Deleting the
            current version would roll the table back, and the next write would use its number again.
    """
    if not ranges:
        raise InvalidInputError("version/delete names no version range")
    named: set[int] = set()
    for start, end in ranges:
        if end == THROUGH_LATEST or end > current:
            raise InvalidInputError(
                f"range [{start}, {end}) reaches version {current}, the current version: deleting it lets the next write mint that "
                "number again, so this door never does. end_version is exclusive; nothing was deleted"
            )
        if start < 0 or end <= start:
            raise InvalidInputError(f"range [{start}, {end}) names no version: start_version is inclusive, end_version exclusive; nothing was deleted")
        named.update(range(start, end))
    return sorted(named)


def _refuse_pinned_versions(ds: VersionedDataset, branch: str | None, targets: Sequence[int]) -> None:
    """Refuse, naming every pin, where a tag or a branch pins one of `targets`."""
    wanted = set(targets)
    pins = [f"tag {name!r} at version {version}" for name, version in tag_versions(ds, branch).items() if version in wanted]
    pins += [f"branch {name!r} cut at version {version}" for name, version in fork_versions(ds, branch).items() if version in wanted]
    if pins:
        raise InvalidTableStateError(f"refused: {', '.join(sorted(pins))} pins a version in the range; delete the pin first. Nothing was deleted")


def delete_versions(ds: VersionDeletableDataset, *, ranges: Sequence[tuple[int, int]], branch: str | None) -> int:
    """Delete the named versions and the data only they use, and return how many were removed.

    Lance reads the tags and branches once, so the caller must hold the table's history
    (`lakehouse.records.history_holds.HistoryWork.RECLAIM`) to keep one from being added meanwhile.

    Raises:
        InvalidInputError: A range is empty or reaches the current version.
        InvalidTableStateError: A tag or a branch pins one of the versions, or another branch lies inside the branch's
            directory.
        UnsupportedOperationError: The dataset sets a feature flag this code does not support.
    """
    targets = versions_in_ranges(ranges, current=int(ds.version))
    require_reclaimable(ds)
    refuse_a_reclaim_over_nested_branches(ds, branch)
    _refuse_pinned_versions(ds, branch, targets)
    try:
        stats: Any = ds.cleanup_old_versions(versions=targets, error_if_tagged_old_versions=True)
    except OSError:
        # A tag may have been added after the first check. This names it where Lance only refuses.
        _refuse_pinned_versions(ds, branch, targets)
        raise
    return int(getattr(stats, "old_versions", 0) or 0)
