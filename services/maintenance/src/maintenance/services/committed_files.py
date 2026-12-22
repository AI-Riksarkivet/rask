"""Checks that a table's committed files are still the ones the catalog recorded when they were committed.

A vended write credential can overwrite any file of its table, and Lance serves a changed file without noticing. The
catalog records the ETag and size of each file a commit adds. No legitimate writer changes one, or deletes one a retained
version still names. The store's object versions can restore such a file.
"""

import logging
from collections.abc import Callable, Iterable
from functools import partial

import lance
from pydantic import BaseModel, ConfigDict, Field

from lakehouse.database import Database
from lakehouse.lancekit.base_refs import decoded_path
from lakehouse.lancekit.branch_layout import BRANCH_CONTAINER, hides_a_branch
from lakehouse.records import committed_files as recorded_files
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions
from lakehouse.table_paths import store_place
from maintenance.services import base_reclaim


log = logging.getLogger(__name__)


class FileCheck(BaseModel):
    """What one check of a table's recorded files found."""

    model_config = ConfigDict(frozen=True)

    #: The path under the table of each file that has another ETag or size, or is gone while a retained version names it.
    overwritten: list[str] = Field(default_factory=list)
    #: The transaction uuid of each commit whose files are all gone and named by no retained version. Its record can go.
    reclaimed: list[str] = Field(default_factory=list)


def check(
    table_root: str,
    table_uuid: str,
    *,
    open_table: Callable[[], lance.LanceDataset],
    data_options: StorageOptions,
    database: Database,
) -> FileCheck:
    """Compare every recorded file of the table with what the store holds now. It writes nothing.

    While the table hides a deleted branch, no record counts as reclaimed: a restore brings back versions that name files
    no listed branch does.

    Args:
        table_root: The table's location.
        table_uuid: The table's uuid, which its records are kept under.
        open_table: Opens the table's latest version. It is called only when a recorded file is gone.
        data_options: The storage options that read the table.
        database: The catalog's database.

    Raises:
        OSError: The store refused a read or could not be reached.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    committed = database.read_blocking(partial(recorded_files.of_table, table_uuid=table_uuid))
    held = stored_objects.listed_identities(store_place(table_root), data_options, sorted({file.path for commit in committed for file in commit.files}))
    absent = {file.path for commit in committed for file in commit.files if file.path not in held}
    table = open_table() if absent else None
    named = _named_by_a_retained_version(table, table_root, absent) if table is not None else set()
    overwritten: list[str] = []
    for commit in committed:
        for file in commit.files:
            now = held.get(file.path)
            if now == file.identity or (now is None and file.path not in named):
                continue
            overwritten.append(file.path)
            log.error(
                "committed_file_overwritten",
                extra={
                    "table_uuid": table_uuid,
                    "path": file.path,
                    "transaction_uuid": commit.transaction_uuid,
                    "recorded": file.identity.model_dump(),
                    "found": None if now is None else now.model_dump(),
                },
            )
    if table is not None and hides_a_branch(table.tags.list()):
        return FileCheck(overwritten=sorted(overwritten))
    reclaimed = [commit.transaction_uuid for commit in committed if all(file.path in absent and file.path not in named for file in commit.files)]
    return FileCheck(overwritten=sorted(overwritten), reclaimed=reclaimed)


def forget(database: Database, *, table_uuid: str, reclaimed: Iterable[str]) -> None:
    """Delete the records of the `reclaimed` commits of a table, in one transaction.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    database.write_blocking(partial(recorded_files.forget, table_uuid=table_uuid, transaction_uuids=list(reclaimed)))


def _named_by_a_retained_version(table: lance.LanceDataset, table_root: str, paths: Iterable[str]) -> set[str]:
    """Those of `paths`, relative to `table_root`, that a retained version of main or of a branch names."""
    named: set[str] = set()
    for branch, version in base_reclaim.every_retained_version(table):
        named |= _named_by(version, "" if branch is None else f"{BRANCH_CONTAINER}/{branch}/", decoded_path(table_root))
    return {path for path in paths if _is_named(path, named)}


def _named_by(version: lance.LanceDataset, ref: str, root: str) -> set[str]:
    """The files and the index directories (ending in `/`) one version names, relative to `root`.

    A branch's own files are under `ref`, and those it inherits are found through a base on its parent.
    """
    within = {base_id: where for base_id, base in version.base_paths().items() if base.is_dataset_root and (where := _within(root, base.path)) is not None}

    def at(base_id: int | None) -> str | None:
        return ref if base_id is None else within.get(base_id)

    named: set[str] = set()
    for fragment in version.get_fragments():
        for data_file in fragment.data_files():
            if (where := at(data_file.base_id)) is not None:
                named.add(f"{where}data/{data_file.path}")
        deletion = fragment.metadata.deletion_file
        # An inline deletion vector has no path, and names no file.
        if deletion is not None and (where := at(deletion.base_id)) is not None and (path := deletion.path(fragment.fragment_id)) is not None:
            named.add(f"{where}{path}")
    for index in version.describe_indices():
        for segment in index.segments:
            if (where := at(segment.base_id)) is not None:
                named.add(f"{where}_indices/{segment.uuid}/")
    transaction = version.read_transaction(version.version)
    if transaction is not None:
        named.add(f"{ref}_transactions/{transaction.read_version}-{transaction.uuid}.txn")
    return named


def _within(root: str, base_path: str) -> str | None:
    """The directory a base stands for, relative to `root` and ending in `/`, or `None` for one outside it."""
    path = decoded_path(base_path)
    if path == root:
        return ""
    return f"{path.removeprefix(f'{root}/')}/" if path.startswith(f"{root}/") else None


def _is_named(path: str, named: set[str]) -> bool:
    """Whether `path` is named itself, as a blob sidecar of a named data file, or by its index directory."""
    head = path.rpartition("/")[0]
    return path in named or f"{head}.lance" in named or any(path.startswith(directory) for directory in named if directory.endswith("/"))
