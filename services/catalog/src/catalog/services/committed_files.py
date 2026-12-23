"""Lists the files a commit adds under its table's root, with the ETag and size the store holds for each.

A vended write credential can overwrite any of them later, so the catalog records them at the commit and maintenance
compares them again on each pass. Files on another base are left out: no vended credential can write there.
"""

import logging
from collections.abc import Callable, Iterator
from typing import Final

import lance
import pyarrow.fs as pafs
from lance import Transaction
from opentelemetry import metrics

from catalog.services import client_fragments
from lakehouse.lancekit.branch_layout import BRANCH_CONTAINER
from lakehouse.process.supervision import is_fault
from lakehouse.records.committed_files import CommittedFiles, as_stored
from lakehouse.storage.objectfs import fs_and_base
from lakehouse.storage.options import StorageOptions
from lakehouse.table_paths import store_place


log = logging.getLogger(__name__)

#: Zero is added on success, so that the series exists before the first miss and the alert's `increase()` sees that miss.
_unrecorded = metrics.get_meter("lance.catalog").create_counter(
    "catalog.committed_files.unrecorded",
    unit="{commit}",
    description="Commits a write door landed whose added files the catalog could not record, so maintenance never checks them.",
)


def added(
    before: lance.LanceDataset | None,
    after: lance.LanceDataset,
    *,
    table_location: str,
    branch: str | None,
    so: StorageOptions,
    transaction: Transaction,
) -> CommittedFiles:
    """The files `after` holds and `before` does not.

    Args:
        before: The version `after` follows on its branch, or `None` for a table's first version.
        after: The version committed.
        table_location: The table's root.
        branch: The branch committed to, or `None` for main.
        so: The storage options to read with.
        transaction: The commit's transaction, whose uuid the record is kept under.

    Raises:
        OSError: The store refused a read or could not be reached.
    """
    root = store_place(table_location)
    ref = _ref_prefix(branch)
    data = list(_data_files(before, after))
    listed = [f"{ref}data/{name.removesuffix('.lance')}" for name in data]
    if isinstance(transaction.operation, lance.LanceOperation.Restore):
        # The files brought back may be written under another schema than the version's own.
        held = _directories_in(root, so, f"{ref}data") if listed else set()
        listed = [directory for directory in listed if directory in held]
    elif not client_fragments.blob_columns(after):
        listed = []
    listed += [f"{ref}_indices/{uuid}" for uuid in _indices(before, after)]
    paths = [
        *(f"{ref}data/{name}" for name in data),
        *(f"{ref}{path}" for path in _deletion_files(before, after)),
        *_listed(root, so, listed),
        transaction_file(branch, transaction.read_version, transaction.uuid),
    ]
    return as_stored(root, so, transaction.uuid, paths=paths)


def transaction_file(branch: str | None, read_version: int, transaction_uuid: str) -> str:
    """The path under the table of a commit's transaction file."""
    return f"{_ref_prefix(branch)}_transactions/{read_version}-{transaction_uuid}.txn"


#: The operations whose commit wrote the files it adds. A `Restore` adds files an older version still holds, so those must
#: never be deleted when it fails.
_WRITES_ITS_OWN_FILES: Final = (
    lance.LanceOperation.Append,
    lance.LanceOperation.DataReplacement,
    lance.LanceOperation.Delete,
    lance.LanceOperation.Merge,
    lance.LanceOperation.Overwrite,
    lance.LanceOperation.Update,
)


def written_by(transaction: Transaction, committed: CommittedFiles | None, *, branch: str | None) -> list[str]:
    """The files that a commit which never landed wrote itself, and that can be deleted.

    That is its transaction file and, for an operation that writes the files it adds, those `committed` names.
    """
    own = [transaction_file(branch, transaction.read_version, transaction.uuid)]
    if committed is not None and isinstance(transaction.operation, _WRITES_ITS_OWN_FILES):
        own += [file.path for file in committed.files if file.path not in own]
    return own


def _ref_prefix(branch: str | None) -> str:
    return "" if branch is None else f"{BRANCH_CONTAINER}/{branch}/"


def record_landed(
    record: Callable[[CommittedFiles], None], after: lance.LanceDataset, *, table_location: str, branch: str | None, so: StorageOptions
) -> Transaction | None:
    """Record the files of a version that Lance wrote and committed in one call, after it landed.

    A failure, a panic in a native library included, is logged and counted and never raised: the write landed, and an
    error would make the caller write it again. A request to stop the process passes through.

    Returns:
        The version's transaction, or `None` when none could be read.
    """
    try:
        transaction = after.read_transaction(after.version)
    except BaseException as exc:
        if not is_fault(exc):
            raise
        count_unrecorded(table_location, after.version, f"{type(exc).__name__}: {exc}")
        return None
    if transaction is None:
        count_unrecorded(table_location, after.version, "the version names no transaction")
        return None
    try:
        before = None if branch is None and after.version == 1 else after.checkout_version(after.version - 1 if branch is None else (branch, after.version - 1))
        record(added(before, after, table_location=table_location, branch=branch, so=so, transaction=transaction))
    except BaseException as exc:
        if not is_fault(exc):
            raise
        count_unrecorded(table_location, after.version, f"{type(exc).__name__}: {exc}")
        return transaction
    _unrecorded.add(0)
    return transaction


def count_unrecorded(table_location: str, version: int, reason: str) -> None:
    """Log and count a version whose added files were not recorded."""
    _unrecorded.add(1)
    log.error("committed_files_unrecorded", extra={"location": table_location, "version": version, "error": reason[:300]})


def _data_files(before: lance.LanceDataset | None, after: lance.LanceDataset) -> Iterator[str]:
    held = {data_file.path for fragment in before.get_fragments() for data_file in fragment.data_files()} if before is not None else set()
    for fragment in after.get_fragments():
        for data_file in fragment.data_files():
            if data_file.base_id is None and data_file.path not in held:
                yield data_file.path


def _deletion_files(before: lance.LanceDataset | None, after: lance.LanceDataset) -> Iterator[str]:
    held = {_deletion_path(fragment) for fragment in before.get_fragments()} if before is not None else set()
    for fragment in after.get_fragments():
        if (path := _deletion_path(fragment)) is not None and path not in held:
            yield path


def _deletion_path(fragment: lance.LanceFragment) -> str | None:
    deletion = fragment.metadata.deletion_file
    if deletion is None or deletion.base_id is not None:
        return None
    return deletion.path(fragment.fragment_id)


def _indices(before: lance.LanceDataset | None, after: lance.LanceDataset) -> Iterator[str]:
    held = {str(segment.uuid) for index in before.describe_indices() for segment in index.segments} if before is not None else set()
    for index in after.describe_indices():
        for segment in index.segments:
            if str(segment.uuid) not in held and segment.base_id is None:
                yield str(segment.uuid)


def _directories_in(root: str, so: StorageOptions, directory: str) -> set[str]:
    """The directories right under `directory`, relative to `root`."""
    fs, base = fs_and_base(root, so)
    found = fs.get_file_info(pafs.FileSelector(f"{base}/{directory}", allow_not_found=True))
    return {str(info.path).removeprefix(f"{base}/") for info in found if info.type == pafs.FileType.Directory}


def _listed(root: str, so: StorageOptions, directories: list[str]) -> Iterator[str]:
    """Every file under `directories`, relative to `root`."""
    if not directories:
        return
    fs, base = fs_and_base(root, so)
    for directory in directories:
        for info in fs.get_file_info(pafs.FileSelector(f"{base}/{directory}", allow_not_found=True, recursive=True)):
            if info.type == pafs.FileType.File:
                yield str(info.path).removeprefix(f"{base}/")
