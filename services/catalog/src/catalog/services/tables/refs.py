"""A table's branches and tags: list, create, update, delete and restore them, and refuse names that do harm."""

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from functools import partial
from typing import Any, Final, override

import lance
from lance_namespace import (
    ConcurrentModificationError,
    CreateTableBranchRequest,
    CreateTableBranchResponse,
    CreateTableTagRequest,
    CreateTableTagResponse,
    DeleteTableBranchRequest,
    DeleteTableTagRequest,
    DeleteTableTagResponse,
    GetTableTagVersionRequest,
    GetTableTagVersionResponse,
    InternalError,
    InvalidInputError,
    InvalidTableStateError,
    ListTableBranchesRequest,
    ListTableBranchesResponse,
    ListTableTagsRequest,
    ListTableTagsResponse,
    ServiceUnavailableError,
    TableBranchAlreadyExistsError,
    TableBranchNotFoundError,
    TableTagNotFoundError,
    UpdateTableTagRequest,
    UpdateTableTagResponse,
)
from pydantic import BaseModel, ConfigDict

from catalog.core.lance_refusals import ref_errors
from catalog.core.pagination import paginate
from catalog.core.version_retention import MAIN_BRANCH, recorded_branch
from catalog.services import hidden_branch_rows, table_claims
from catalog.services.hidden_branch_rows import HiddenBranch
from catalog.services.tables import hidden_branches
from catalog.services.tables.versions import BRANCH_IDENTIFIER_KEY, identifier_of
from lakehouse.lancekit import branch_layout
from lakehouse.problems.ns_errors import TransactionRolledBackError
from lakehouse.records.history_holds import HistoryWork
from lakehouse.storage.options import StorageOptions


__all__ = [
    "BranchDeleteStoppedError",
    "RemovedBranch",
    "TagReference",
    "create_branch",
    "create_tag",
    "delete_branch",
    "delete_tag",
    "get_tag_version",
    "list_branches",
    "list_tags",
    "listed_tag",
    "refuse_a_branch_name_that_nests_with_another",
    "refuse_a_branch_name_that_shadows_the_layout",
    "tag_reference",
    "update_tag",
]


#: The longest file name a store takes, in bytes. RustFS 1.0.3 refuses one of 256.
_KEY_SEGMENT_BYTES: Final = 255


def _ref_file_bytes_past_a_key_segment(tag: str) -> int | None:
    """The length of the file name of the tag's ref, when it is too long for a store. Otherwise `None`."""
    size = len(branch_layout.ref_file_name(tag).encode())
    return size if size > _KEY_SEGMENT_BYTES else None


def _refuse_a_tag_no_key_segment_holds(tag: str) -> None:
    """Refuse a tag whose reference file would have too long a name.

    The file name is the tag URL-encoded, so each non-ASCII byte counts as three. The store's own refusal does not say
    what is wrong.
    """
    if (size := _ref_file_bytes_past_a_key_segment(tag)) is not None:
        raise InvalidInputError(
            f"invalid tag name {tag!r}: its ref file, the name URL-encoded plus '.json', would be {size} bytes, longer than the "
            f"{_KEY_SEGMENT_BYTES} an object-store key segment holds"
        )


def _require_a_tag_a_key_segment_can_hold(tag: str) -> None:
    """Answer that a tag is not found when its name is too long for one to exist.

    pylance would ask the store for the tag's file, and the store's refusal would become an internal error.
    """
    if _ref_file_bytes_past_a_key_segment(tag) is not None:
        raise TableTagNotFoundError(f"tag {tag!r} not found: no tag's ref file can be longer than {_KEY_SEGMENT_BYTES} bytes")


def refuse_a_branch_name_that_shadows_the_layout(name: str) -> None:
    """Refuse a branch name with a segment that Lance uses as a directory name.

    The files of a branch `a/_versions` would be in `tree/a/_versions/`, which is where branch `a` keeps its versions. The
    name is refused even when there is no branch `a` yet.
    """
    if (segment := branch_layout.reserved_segment(name)) is not None:
        raise InvalidInputError(
            f"invalid branch name {name!r}: the segment {segment!r} is a directory name in a Lance dataset's layout, so the branch's files would land "
            "inside another ref's"
        )


def refuse_a_branch_name_that_nests_with_another(name: str, branches: Iterable[str]) -> None:
    """Refuse a name whose directory would be inside another branch's directory, or contain one.

    The directory of `a/b` is inside that of `a`. A delete of `a` would then leave `a`'s files behind, and credentials or
    a reclaim for `a` would reach the files of `a/b`.
    """
    existing = list(branches)
    if clash := branch_layout.branches_enclosing(name, existing) or branch_layout.branches_inside(name, existing):
        raise InvalidTableStateError(
            f"branch {name!r} cannot be created: its directory would nest with branch {clash[0]!r}'s, and a branch's directory holds only its own "
            "files. Choose a name that is not a '/'-prefix of an existing branch and has none"
        )


def listed_tag(table: table_claims.DoorTable, so: StorageOptions, name: str) -> dict[str, object] | None:
    """The tag as Lance lists it now, or `None` when there is none."""
    return _standing_tag(table.open_unchecked(so), name)


def _standing_tag(dataset: lance.LanceDataset, name: str) -> dict[str, object] | None:
    """The tag, with the fields a listing gives it, or `None` when there is none. No tag has a name Lance refuses."""
    if _ref_file_bytes_past_a_key_segment(name) is not None:
        return None
    try:
        with ref_errors("tag", name):
            return dict(dataset.tags.get(name))
    except TableTagNotFoundError, InvalidInputError:
        return None


def list_tags(table: table_claims.DoorTable, so: StorageOptions, req: ListTableTagsRequest) -> ListTableTagsResponse:
    """One page of the table's tags, by name. Each page reads every tag, since pylance has no paging."""
    listed = table.open_unchecked(so).tags.list()
    page, next_token = paginate(sorted(listed), req.page_token, req.limit)
    tags: dict[str, dict[str, Any]] = {}
    for name, tag in ((name, listed[name]) for name in page):
        entry = tag if isinstance(tag, dict) else {"version": getattr(tag, "version", None)}
        tags[name] = {
            "version": entry.get("version"),
            "manifest_size": entry.get("manifest_size") or 0,
            "branch": entry.get("branch"),
        }
    return ListTableTagsResponse.model_validate({"tags": tags, "page_token": next_token})


def _open_with_branch(table: table_claims.DoorTable, so: StorageOptions, branch: str | None) -> lance.LanceDataset:
    """Open main, once the table is known to have `branch`. pylance reports a missing branch as a missing version.

    Raises:
        TableBranchNotFoundError: The table has no such branch.
    """
    dataset = table.open(so)
    if (named := recorded_branch(branch)) is not None and named not in dataset.branches.list():
        raise TableBranchNotFoundError(f"branch {named!r} not found")
    return dataset


def _tag_reference(branch: str | None, version: int | None) -> int | tuple[str | None, int | None] | None:
    """A tag's reference in the form pylance takes. It reads a version alone as one of main."""
    return (branch, version) if branch is not None else version


def create_tag(table: table_claims.DoorTable, so: StorageOptions, req: CreateTableTagRequest) -> CreateTableTagResponse:
    """Tag a version of the table, on the request's branch or on main.

    Raises:
        InvalidInputError: The name is malformed or too long.
        TableTagAlreadyExistsError: The table has a tag of that name.
        TableBranchNotFoundError: The table has no such branch.
        TableVersionNotFoundError: The branch has no such version.
        ConcurrentModificationError: Versions are being reclaimed. No tag was written.
    """
    _refuse_a_tag_no_key_segment_holds(req.tag)
    dataset = _open_with_branch(table, so, req.branch)
    with table.history_held(HistoryWork.REFS), ref_errors("tag", req.tag):
        dataset.tags.create(req.tag, _tag_reference(recorded_branch(req.branch), req.version))
    return CreateTableTagResponse()


class TagReference(BaseModel):
    """What a tag names. Each branch numbers its own versions, so the version says nothing without the branch."""

    model_config = {"frozen": True}

    tag: str
    #: `None` for main.
    branch: str | None
    version: int

    @override
    def __str__(self) -> str:
        return f"tag {self.tag!r} names version {self.version} of " + (f"branch {self.branch!r}" if self.branch is not None else "main")


def tag_reference(dataset: lance.LanceDataset, tag: str) -> TagReference:
    """The version and branch a tag names. `dataset` may be open at any ref of the table.

    pylance's `tags.get_version` leaves out the branch (15.0.0), so do not use it here.

    Raises:
        TableTagNotFoundError: The table has no such tag.
    """
    _require_a_tag_a_key_segment_can_hold(tag)
    entry = _standing_tag(dataset, tag)
    if entry is None:
        raise TableTagNotFoundError(f"tag {tag!r} not found")
    return TagReference.model_validate({"tag": tag, "branch": recorded_branch(entry["branch"]), "version": entry["version"]})


def get_tag_version(table: table_claims.DoorTable, so: StorageOptions, req: GetTableTagVersionRequest) -> GetTableTagVersionResponse:
    """The version a tag names and, for a tag on a branch, that branch.

    Raises:
        TableTagNotFoundError: The table has no such tag.
    """
    ref = tag_reference(table.open_unchecked(so), req.tag)
    return GetTableTagVersionResponse(version=ref.version, branch=ref.branch)


def update_tag(table: table_claims.DoorTable, so: StorageOptions, req: UpdateTableTagRequest) -> UpdateTableTagResponse:
    """Move a tag to another version, on the request's branch or on main.

    Raises:
        TableTagNotFoundError: The table has no such tag.
        TableBranchNotFoundError: The table has no such branch.
        TableVersionNotFoundError: The branch has no such version.
        ConcurrentModificationError: Versions are being reclaimed. The tag was not moved.
    """
    _require_a_tag_a_key_segment_can_hold(req.tag)
    dataset = _open_with_branch(table, so, req.branch)
    with table.history_held(HistoryWork.REFS), ref_errors("tag", req.tag):
        dataset.tags.update(req.tag, _tag_reference(recorded_branch(req.branch), req.version))
    return UpdateTableTagResponse()


def delete_tag(table: table_claims.DoorTable, so: StorageOptions, req: DeleteTableTagRequest) -> DeleteTableTagResponse:
    """Delete a tag from the table."""
    _require_a_tag_a_key_segment_can_hold(req.tag)
    with ref_errors("tag", req.tag):
        table.open_unchecked(so).tags.delete(req.tag)
    return DeleteTableTagResponse()


def _branch_reference(req: CreateTableBranchRequest) -> int | tuple[str | None, int | None] | None:
    """A new branch's source in the form pylance takes. Without a version it is the latest, without a branch it is main."""
    if req.from_branch is not None:
        return (req.from_branch, req.from_version)
    if req.from_version is not None:
        return req.from_version
    return None


def list_branches(table: table_claims.DoorTable, so: StorageOptions, req: ListTableBranchesRequest) -> ListTableBranchesResponse:
    """One page of the table's branches, by name. Each page reads every branch, since pylance has no paging."""
    listed = table.open_unchecked(so).branches.list()
    page, next_token = paginate(sorted(listed), req.page_token, req.limit)
    branches: dict[str, dict[str, Any]] = {}
    for name, branch in ((name, listed[name]) for name in page):
        entry = branch if isinstance(branch, dict) else {}
        metadata = dict(entry.get("metadata") or {})
        # A branch that is deleted and created again restarts its version numbers. The identifier tells the two apart. The
        # spec has no field for it, so it is put in the metadata, over any key a user gave that name.
        if (identifier := identifier_of(entry)) is not None:
            metadata[BRANCH_IDENTIFIER_KEY] = identifier
        branches[name] = {
            "parent_branch": entry.get("parent_branch"),
            "parent_version": entry.get("parent_version"),
            "create_at": entry.get("create_at"),
            "manifest_size": entry.get("manifest_size") or 0,
            "metadata": metadata,
        }
    return ListTableBranchesResponse.model_validate({"branches": branches, "page_token": next_token})


def create_branch(table: table_claims.DoorTable, so: StorageOptions, req: CreateTableBranchRequest) -> CreateTableBranchResponse:
    """Create a branch from main, or from the branch and version the request names.

    pylance does not say clearly that a branch exists or that a source branch is missing, so both are read from the
    table's branch list.

    Raises:
        InvalidInputError: The name is malformed, too long or uses one of Lance's directory names.
        TableBranchAlreadyExistsError: The table has a branch of that name, or the name is `main`.
        InvalidTableStateError: A deleted branch of that name is still kept, or the name nests with another branch's.
        TableBranchNotFoundError: The table does not have the source branch.
        TableVersionNotFoundError: The source has no such version.
        ConcurrentModificationError: Another branch is being created or deleted, or versions are being reclaimed.
    """
    # Every table has `main`, and its branch list does not name it. pylance would refuse the name as malformed.
    if req.name == MAIN_BRANCH:
        raise TableBranchAlreadyExistsError(f"branch {req.name!r} always exists and cannot be created")
    refuse_a_branch_name_that_shadows_the_layout(req.name)
    req.from_branch = recorded_branch(req.from_branch)
    # Any other failure is about the source, so the error names that.
    source = req.from_branch if req.from_branch is not None else MAIN_BRANCH
    # The names are compared under the hold. Without it, `a` and `a/b` could be created at once, each seeing no clash.
    with table.history_held(HistoryWork.BRANCH):
        dataset = table.open(so)
        branches = dataset.branches.list()
        if req.name in branches:
            raise TableBranchAlreadyExistsError(f"branch {req.name!r} already exists")
        # A deleted branch that is kept still has its commits in its directory. A new branch there would read them as its own.
        kept = {hidden.name: hidden for hidden in table.hidden_branches()} if table.resolved.uuid is not None else {}
        if req.name in kept:
            raise InvalidTableStateError(
                f"a deleted branch {req.name!r} is kept until {kept[req.name].deadline.isoformat()}: "
                "restore it at branches/restore, or create the name after that"
            )
        refuse_a_branch_name_that_nests_with_another(req.name, [*branches, *kept])
        if req.from_branch is not None and req.from_branch not in branches:
            raise TableBranchNotFoundError(f"source branch {req.from_branch!r} not found")
        try:
            with ref_errors("branch", source, invalid_name=req.name):
                dataset.create_branch(req.name, _branch_reference(req))
        except OSError:
            if req.name in table.open(so).branches.list():
                raise TableBranchAlreadyExistsError(f"branch {req.name!r} already exists") from None
            raise
    return CreateTableBranchResponse()


class RemovedBranch(BaseModel):
    """A branch that a delete removed or a restore brought back."""

    model_config = ConfigDict(frozen=True)

    name: str
    #: The identifier Lance gave the branch when it was created, or `None` when it was not listed.
    identifier: str | None
    #: Whether its event is already stored. When `False`, the caller must send it.
    announced: bool = False


class BranchDeleteStoppedError(InvalidTableStateError):
    """A delete stopped half-way, because a branch was forked or tagged after the check."""

    def __init__(self, message: str, removed: Sequence[RemovedBranch]) -> None:
        super().__init__(message)
        #: The branches that are already deleted.
        self.removed = list(removed)


class BranchHideStoppedError(ServiceUnavailableError):
    """A recoverable delete stopped half-way, because the store or the catalog's database refused a step."""

    def __init__(self, message: str, removed: Sequence[RemovedBranch]) -> None:
        super().__init__(message)
        #: The branches that are already hidden.
        self.removed = list(removed)


class BranchHideRefusedError(ConcurrentModificationError):
    """A recoverable delete stopped half-way at a branch that is being restored or deleted for good. That one was left alone."""

    def __init__(self, message: str, removed: Sequence[RemovedBranch]) -> None:
        super().__init__(message)
        #: The branches that are already hidden.
        self.removed = list(removed)


class BranchRestoreStoppedError(ServiceUnavailableError):
    """A restore stopped half-way, because the store or the catalog's database refused a step.

    The branches it had restored are back, and their events are stored.
    """


def branches_a_delete_removes(table: table_claims.DoorTable, so: StorageOptions, name: str) -> dict[str, str | None]:
    """The branches that a delete of `name` would remove now, inner ones first, each with its identifier.

    Empty when the table has no such branch. Pass the result to `delete_branch` as `expected`.
    """
    listed = table.open_unchecked(so).branches.list()
    if name not in listed:
        return {}
    return {each: identifier_of(listed[each]) for each in [*branch_layout.branches_inside(name, list(listed)), name]}


def delete_branch(
    table: table_claims.DoorTable,
    so: StorageOptions,
    req: DeleteTableBranchRequest,
    *,
    hiding: Callable[[], hidden_branches.Hiding | None] | None = None,
    expected: Mapping[str, str | None] | None = None,
) -> list[RemovedBranch]:
    """Delete a branch and every branch whose directory is inside its own.

    The inner branches go first. Lance keeps a directory that another branch is in, so deleting `a` before `a/b` would
    remove only the reference of `a` and leave its files for ever (pylance 12.0.0).

    A delete does not run beside a branch create, a restore, another delete or a reclaim. A table without a row cannot be
    held, so its delete runs without that protection, and its branches are never hidden.

    Args:
        table: The table.
        so: The options that reach the store.
        req: Names the branch.
        hiding: Asked, once the table is held, whether to keep the branches. When it returns a `Hiding`, they are hidden and
            `restore_branch` can bring them back. Otherwise they are destroyed.
        expected: What `branches_a_delete_removes` returned. The delete is refused when it would remove anything else.

    Returns:
        The branches it removed, inner ones first.

    Raises:
        TableBranchNotFoundError: The table has no such branch.
        InvalidTableStateError: A fork, a tag or a deleted branch that is kept needs one of the branches, or the branch is
            inside another branch's files, which a delete would destroy too.
        ConcurrentModificationError: Other work holds the table's history, or the branches differ from `expected`.
        BranchDeleteStoppedError: A fork or a tag was made during the delete. Its `removed` lists what is gone.
        BranchHideStoppedError: The store or the catalog's database refused a step. Its `removed` lists what is hidden.
        BranchHideRefusedError: Another request is at work on one of the branches. Its `removed` lists what is hidden.
    """
    if table.resolved.uuid is None:
        return _delete_branch(table, so, req, hiding=None, expected=expected)
    with table.history_held(HistoryWork.BRANCH):
        return _delete_branch(table, so, req, hiding=None if hiding is None else hiding(), expected=expected)


def _delete_branch(
    table: table_claims.DoorTable,
    so: StorageOptions,
    req: DeleteTableBranchRequest,
    *,
    hiding: hidden_branches.Hiding | None,
    expected: Mapping[str, str | None] | None,
) -> list[RemovedBranch]:
    dataset = table.open_unchecked(so)
    listed = dataset.branches.list()
    branches = list(listed)
    # Every check comes before the first delete, so that a refusal leaves all the branches in place.
    if req.name not in branches:
        raise TableBranchNotFoundError(f"branch {req.name!r} not found")
    holders = [parent for parent in branch_layout.branches_enclosing(req.name, branches) if branch_layout.lies_in_files_of(req.name, parent)]
    if holders:
        raise InvalidTableStateError(
            f"branch {req.name!r} lies inside the files of branch {holders[0]!r}: deleting it would delete {holders[0]!r}'s files too. "
            f"Delete {holders[0]!r}, which deletes {req.name!r} with it. Nothing was deleted"
        )
    doomed = [*branch_layout.branches_inside(req.name, branches), req.name]
    if expected is not None and {name: identifier_of(listed[name]) for name in doomed} != dict(expected):
        raise ConcurrentModificationError(f"the branches a delete of {req.name!r} removes changed while it was being served; nothing was deleted, retry")
    # pylance refuses to delete a branch that another is forked from, or that a tag names.
    forks = sorted(child for child, meta in listed.items() if child not in doomed and (meta or {}).get("parent_branch") in doomed)
    if forks:
        raise _forked_from(req.name, forks)
    pins = sorted(tag for tag, meta in dataset.tags.list().items() if (meta or {}).get("branch") in doomed)
    if kept := [hidden for hidden in (table.hidden_branches() if pins else []) if hidden.tag in pins]:
        # The catalog's own tag on the version a deleted branch was cut from. No caller can move it.
        raise InvalidTableStateError(
            f"branch {req.name!r} cannot be deleted: the deleted branch {kept[0].name!r} was cut from it or from a branch inside it and is kept "
            f"until {kept[0].deadline.isoformat()}. Restore {kept[0].name!r} at branches/restore, or delete {req.name!r} after that. Nothing was deleted"
        )
    if pins:
        raise InvalidTableStateError(
            f"branch {req.name!r} cannot be deleted: tag {', '.join(repr(t) for t in pins)} names a version on it or on a branch inside it, and a "
            "tag pins its branch. Delete or move the tag first. Nothing was deleted"
        )
    if hiding is not None:
        return _hide_each(table, so, asked=req.name, doomed={name: listed[name] for name in doomed}, hiding=hiding)
    removed: list[RemovedBranch] = []
    for name in doomed:
        try:
            with ref_errors("branch", name):
                dataset.branches.delete(name)
        except TableBranchAlreadyExistsError as exc:
            # `ref_errors` gives this error for any ref conflict. Here it is a fork or a tag made after the checks.
            raise BranchDeleteStoppedError(
                f"deleting branch {req.name!r} stopped at {name!r}: a branch forked from it or a tag naming it since the check pins it. "
                f"Deleted before stopping: {[branch.name for branch in removed]}",
                removed,
            ) from exc
        removed.append(RemovedBranch(name=name, identifier=identifier_of(listed[name])))
    return removed


def _hide_each(table: table_claims.DoorTable, so: StorageOptions, *, asked: str, doomed: dict[str, Any], hiding: hidden_branches.Hiding) -> list[RemovedBranch]:
    """Hide each branch in `doomed`, which maps names to their listing entries, for a delete of `asked`."""
    removed: list[RemovedBranch] = []
    for name, listed in doomed.items():
        stopped = f"deleting branch {asked!r} stopped at {name!r}"
        hidden_before = f"Hidden before stopping: {[branch.name for branch in removed]}. Delete it again"
        try:
            hidden_branches.hide(table, so, name=name, listed=listed, hiding=hiding, telling=hiding.telling)
        except (OSError, ValueError, ServiceUnavailableError, InternalError, TransactionRolledBackError) as exc:
            # Lance raises ValueError, the store OSError, and the catalog's database the other three. The last of them is a
            # `ConcurrentModificationError`, so this clause must come before the next.
            raise BranchHideStoppedError(
                f"{stopped}, which the catalog finishes hiding, or leaves standing, and announces: {exc}. {hidden_before}", removed
            ) from exc
        except ConcurrentModificationError as exc:
            raise BranchHideRefusedError(f"{stopped}, which still stands: {exc}. {hidden_before}", removed) from exc
        removed.append(RemovedBranch(name=name, identifier=identifier_of(listed), announced=True))
    return removed


def restore_branch(table: table_claims.DoorTable, so: StorageOptions, name: str, *, now: datetime, telling: hidden_branches.Telling) -> list[RemovedBranch]:
    """Bring back a deleted branch that is kept, with all its commits, and the kept branches inside it.

    A branch inside it is left out when another request is at work on it or when its versions are gone.

    Returns:
        The branches it restored, the outer one first. Their events are already stored.

    Raises:
        TableBranchNotFoundError: No deleted branch of that name is kept, or its versions are gone.
        InvalidTableStateError: Its deadline has passed, so it is being deleted for good.
        ConcurrentModificationError: Other work holds the table's history, or a delete or restore of the branch is not
            finished.
        BranchRestoreStoppedError: The store or the catalog's database refused a step. What was restored stays, and the
            catalog finishes the rest.
    """
    restored: list[RemovedBranch] = []
    with table.history_held(HistoryWork.BRANCH):
        # Read under the hold, which keeps the catalog from deleting the branches for good meanwhile.
        kept = {hidden.name: hidden for hidden in table.hidden_branches()}
        if name not in kept:
            raise TableBranchNotFoundError(f"no deleted branch {name!r} is kept for this table")
        asked = kept[name]
        if asked.past_deadline(now) or asked.owed_step == "purge":
            raise InvalidTableStateError(f"branch {name!r} was kept until {asked.deadline.isoformat()} and is being deleted for good")
        by = hidden_branch_rows.new_request()
        claim = partial(hidden_branch_rows.claim_restore, table_uuid=asked.table_uuid, by=by, now=now)
        if not (outer := table.database.write_blocking(partial(claim, names=[name]))):
            raise ConcurrentModificationError(f"a delete or restore of branch {name!r} is still being finished; restore it again once it has")
        try:
            for branch in _restore_each(table, so, outer=outer[0], kept=list(kept), claim=claim, by=by, telling=telling):
                restored.append(branch)  # noqa: PERF402 — kept as each stands, so a restore that stops names those before it
        except (OSError, ValueError, ServiceUnavailableError, InternalError, TransactionRolledBackError) as exc:
            raise BranchRestoreStoppedError(
                f"restoring branch {name!r} stopped: {exc}. Restored before stopping: {[branch.name for branch in restored]}; the catalog finishes the rest"
            ) from exc
    return restored


def _restore_each(
    table: table_claims.DoorTable,
    so: StorageOptions,
    *,
    outer: HiddenBranch,
    kept: list[str],
    claim: Callable[..., Any],
    by: str,
    telling: hidden_branches.Telling,
) -> Iterator[RemovedBranch]:
    """Restore `outer`, which the caller has claimed under `by`, then the hidden branches inside it.

    Raises:
        TableBranchNotFoundError: The versions of `outer` are gone. Nothing is restored.
    """
    if not hidden_branches.restore(table, so, outer, by=by, telling=telling):
        raise TableBranchNotFoundError(f"deleted branch {outer.name!r} no longer holds its versions, so nothing is kept to restore")
    yield RemovedBranch(name=outer.name, identifier=outer.identifier, announced=True)
    # Claimed only now, so that when `outer` could not be restored, the inner ones stay kept and can be restored by name.
    inner_names = sorted(branch_layout.branches_inside(outer.name, kept), key=len)
    claimed = {hidden.name: hidden for hidden in table.database.write_blocking(partial(claim, names=inner_names))} if inner_names else {}
    for inner in (each for each in inner_names if each in claimed):
        if hidden_branches.restore(table, so, claimed[inner], by=by, telling=telling):
            yield RemovedBranch(name=inner, identifier=claimed[inner].identifier, announced=True)


def deleted_branches(table: table_claims.DoorTable, *, now: datetime) -> list[HiddenBranch]:
    """The deleted branches that `restore_branch` could bring back at `now`.

    Those with an unfinished delete or restore, or a deadline that has passed, are left out.
    """
    return [hidden for hidden in table.hidden_branches() if hidden.settled and not hidden.past_deadline(now)]


def _forked_from(name: str, forks: Sequence[str]) -> InvalidTableStateError:
    return InvalidTableStateError(
        f"branch {name!r} cannot be deleted: {', '.join(repr(f) for f in forks)} is forked from it or from a branch inside it, and a fork "
        "pins its parent. Delete the fork first. Nothing was deleted"
    )
