"""Which versions a cleanup would remove, and which ones a tag or a branch pins."""

from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final, Protocol

from lakehouse.lancekit.manifest_names import committed_version


if TYPE_CHECKING:
    from lance.lance import CleanupExplanation


#: The default branch. Lance records it as null in tags and branches, and `branches.list()` never holds it, so a check for
#: a taken branch name must ask about it separately.
MAIN_BRANCH: Final = "main"


class VersionedDataset(Protocol):
    """What this module reads of a `LanceDataset`'s refs."""

    @property
    def version(self) -> int: ...

    def versions(self) -> Sequence[Mapping[str, Any]]: ...

    @property
    def tags(self) -> Any: ...  # noqa: ANN401 — pylance's Tags, no protocol

    @property
    def branches(self) -> Any: ...  # noqa: ANN401 — pylance's Branches, no protocol


class ExplainedDataset(Protocol):
    """What `reclaimable_versions` calls on a `LanceDataset`."""

    def explain_cleanup_old_versions(
        self,
        older_than: timedelta | None = None,
        retain_versions: int | None = None,
        *,
        error_if_tagged_old_versions: bool = True,
        versions: list[int] | None = None,
        include_files: bool = False,
        max_files: int = 1000,
    ) -> CleanupExplanation: ...


def recorded_branch(branch: object) -> str | None:
    """A branch as Lance records it: `None` for main, else its name. Compare branches through this."""
    if branch is None or branch == MAIN_BRANCH:
        return None
    if not isinstance(branch, str):
        raise TypeError(f"a branch is named by a str or None, got {type(branch).__name__}")
    return branch


def tag_versions(ds: VersionedDataset, branch: str | None) -> dict[str, int]:
    """The version each tag of `branch` pins, by tag.

    Each branch numbers its versions on its own, so a tag on version 3 of another branch does not pin version 3 of this.
    """
    ref = recorded_branch(branch)
    return {
        name: int(version)
        for name, tag in ds.tags.list().items()
        if recorded_branch(tag.get("branch")) == ref and isinstance(version := tag.get("version"), int)
    }


def fork_versions(ds: VersionedDataset, branch: str | None) -> dict[str, int]:
    """The version each direct child of `branch` was created from, by child. Lance's cleanup keeps those versions."""
    ref = recorded_branch(branch)
    return {
        name: int(version)
        for name, meta in ds.branches.list().items()
        if recorded_branch(meta.get("parent_branch")) == ref and isinstance(version := meta.get("parent_version"), int)
    }


#: The most files one explanation lists, those of every kind counted. Past it Lance truncates the list.
EXPLAIN_FILE_LIMIT: Final = 100_000


def reclaimable_versions(ds: ExplainedDataset, *, older_than: timedelta, retain_versions: int | None, candidates: list[int]) -> list[int]:
    """The versions a cleanup with these arguments would remove from the branch `ds` is opened on, newest first.

    They are read from the manifests Lance says it would delete. When Lance truncated that list, each candidate is asked
    about on its own.
    """
    explained = ds.explain_cleanup_old_versions(
        older_than=older_than,
        retain_versions=retain_versions,
        error_if_tagged_old_versions=False,
        versions=candidates,
        include_files=True,
        max_files=EXPLAIN_FILE_LIMIT,
    )
    if not explained.candidate_files_truncated:
        named = (committed_version(candidate.path) for candidate in explained.candidate_files if candidate.kind == "manifest")
        return sorted((version for version in named if version is not None), reverse=True)
    return sorted((version for version in candidates if _removes(ds, version, older_than=older_than, retain_versions=retain_versions)), reverse=True)


def _removes(ds: ExplainedDataset, version: int, *, older_than: timedelta, retain_versions: int | None) -> bool:
    explained = ds.explain_cleanup_old_versions(older_than=older_than, retain_versions=retain_versions, error_if_tagged_old_versions=False, versions=[version])
    return explained.stats.old_versions > 0
