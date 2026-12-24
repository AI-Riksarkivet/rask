"""Reads of a table's committed versions and refs, for the events that announce a commit and for the table's history.

Most of these run after the write has committed. They log a failure and answer without the value, because an error would
make the caller repeat a write that succeeded.
"""

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final, Literal, cast

import lance
import pyarrow as pa
from lance_namespace import DescribeTransactionRequest, InvalidInputError, ServiceUnavailableError, TableBranchNotFoundError
from pydantic import BaseModel, ConfigDict

from catalog.core import manifest_bytes
from catalog.core.base_judge import BaseJudge
from catalog.core.namespace import open_resolved_dataset, open_resolved_dataset_unchecked
from catalog.core.schema_facet import SchemaFields, facet_fields
from catalog.core.table_objects import dataset_fs
from catalog.core.version_retention import recorded_branch
from catalog.services import commit_rows, committed_files, table_claims
from lakehouse.lancekit.versions import committed_at
from lakehouse.problems.outage import store_refusal
from lakehouse.process.supervision import is_fault
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.outage import reads_as_store_outage


__all__ = [
    "BRANCH_IDENTIFIER_KEY",
    "CommitReadback",
    "branch_identifier",
    "commit_ref_key",
    "commit_time",
    "committed_version",
    "identifier_of",
    "payload_schema_fields",
    "read_version_and_schema",
    "table_history",
    "tag_event_ref",
    "tag_incarnation",
]


log = logging.getLogger(__name__)


class CommitReadback(BaseModel):
    """What a write's event says about the commit. `None` or empty stands for what could not be read."""

    version: int | None
    schema_fields: SchemaFields
    #: The dataset's location.
    uri: str | None
    #: The manifest's own time, ISO 8601 in UTC, so that every event about the commit has the same one.
    committed_at: str | None = None
    #: Tells this commit from another that had the same version number.
    transaction_uuid: str | None = None


def read_version_and_schema(
    location: str,
    so: StorageOptions,
    table_id: list[str],
    *,
    judge: BaseJudge,
    pin_version: int | None,
    branch: str | None,
) -> CommitReadback:
    """Read back what the event of a committed write says about the commit. A failure is logged and does not raise.

    Args:
        location: Where the write committed. Do not resolve the name again, since it may lead to another table by now.
        so: The options that reach the store.
        table_id: The table's name, for messages.
        judge: Judges the dataset's bases when it is opened.
        pin_version: The version the write reported. When it is `None`, no version and no schema are returned: the latest
            version may be another writer's.
        branch: The branch the write committed to. Each branch numbers its own versions.
    """
    try:
        dataset = open_resolved_dataset(location, so, table_id, judge=judge, version=pin_version, branch=branch)
        uri = str(getattr(dataset, "uri", "") or "") or None
    except BaseException as exc:
        if not is_fault(exc):
            raise
        log.warning("lineage_readback_failed", extra={"table": table_id, "error": str(exc)}, exc_info=exc)
        return CommitReadback(version=pin_version, schema_fields=[], uri=None)
    if pin_version is None:
        return CommitReadback(version=None, schema_fields=[], uri=uri)
    when, transaction = commit_time(dataset), _transaction_uuid(dataset, pin_version)
    try:
        return CommitReadback(version=pin_version, schema_fields=facet_fields(dataset.schema), uri=uri, committed_at=when, transaction_uuid=transaction)
    except BaseException as exc:
        if not is_fault(exc):
            raise
        log.warning("schema_facet_read_failed", extra={"table": table_id, "error": str(exc)}, exc_info=exc)
        return CommitReadback(version=pin_version, schema_fields=[], uri=uri, committed_at=when, transaction_uuid=transaction)


def _transaction_uuid(dataset: lance.LanceDataset, version: int) -> str | None:
    """The uuid of the version's transaction, or `None` when it has none or it could not be read.

    pylance 15.0.0 reads it from the manifest, so it is found even after a cleanup deleted the transaction file.
    """
    try:
        transaction = dataset.read_transaction(version)
    except BaseException as exc:
        if not is_fault(exc):
            raise
        log.warning("transaction_unread", extra={"uri": str(getattr(dataset, "uri", "")), "version": version, "error": str(exc)}, exc_info=exc)
        return None
    return transaction.uuid if transaction is not None else None


def commit_time(dataset: lance.LanceDataset) -> str | None:
    """When the open version was committed, ISO 8601 in UTC, or `None` when that could not be read."""
    try:
        when = manifest_bytes.commit_time(dataset._ds.serialized_manifest())  # noqa: SLF001 — pylance exposes the manifest only here
    except BaseException as exc:
        if not is_fault(exc):
            raise
        log.warning("commit_time_unread", extra={"uri": str(getattr(dataset, "uri", "")), "error": str(exc)}, exc_info=exc)
        return None
    return when.isoformat() if when is not None else None


#: How many versions of a branch to search for a transaction, from the latest back. The one searched for has just committed.
_TRANSACTION_SEARCH_DEPTH: Final = 64


def committed_version(table: table_claims.DoorTable, so: StorageOptions, transaction_id: str | None, *, branch: str | None) -> int | None:
    """The version a transaction committed, for operations that return a transaction id and no version.

    `None` when it is not found. A failure is logged and does not raise.

    The backend's `describe_transaction` searches main only (pylance 12.0.0), so a branch's versions are searched here.
    """
    if not transaction_id:
        return None
    table_id = table.segments
    try:
        if recorded_branch(branch) is None:
            described = table.namespace.describe_transaction(DescribeTransactionRequest(id=[*table_id, transaction_id]))
            raw = (described.properties or {}).get("version")
            return int(raw) if raw is not None else None
        dataset = open_resolved_dataset_unchecked(table.location, so, table_id, branch=branch)
        head = int(dataset.version)
        # A branch's own commits start after `parent_version`. Reading a version before it raises OSError (pylance 13.0.0).
        listed = dataset.branches.list().get(cast(str, recorded_branch(branch))) or {}
        parent = listed.get("parent_version")
        floor = max(head - _TRANSACTION_SEARCH_DEPTH, int(parent) if isinstance(parent, int) else 0)
        for version in range(head, floor, -1):
            transaction = dataset.read_transaction(version)
            if transaction is not None and transaction.uuid == transaction_id:
                return version
    except BaseException as exc:
        # The write has committed. An error here would skip the request's idempotency record, and a retry would write twice.
        if not is_fault(exc):
            raise
        log.warning(
            "committed_version_unreadable", extra={"table": table_id, "branch": branch, "error": str(exc), "error_type": type(exc).__name__}, exc_info=exc
        )
    return None


def branch_identifier(location: str, so: StorageOptions, table_id: list[str], *, branch: str | None) -> str | None:
    """The identifier Lance gave the branch when it was created. A branch created again under the name has another.

    `None` for main, or when it could not be read. A failure is logged and does not raise.
    """
    name = recorded_branch(branch)
    if name is None:
        return None
    try:
        entry = open_resolved_dataset_unchecked(location, so, table_id).branches.list().get(name)
    except BaseException as exc:
        if not is_fault(exc):
            raise
        log.warning("branch_identifier_unreadable", extra={"table": table_id, "branch": name, "error": str(exc)}, exc_info=exc)
        return None
    return identifier_of(entry)


def live_incarnation(location: str, so: StorageOptions, table_id: list[str], *, branch: str) -> str:
    """The branch's identifier, or `""` when Lance lists none. Unlike `branch_identifier`, it raises. Blocking.

    Raises:
        TableBranchNotFoundError: The table has no such branch.
        ServiceUnavailableError: The store did not answer the listing.
        InternalError: The listing could not be read for any other reason.
    """
    try:
        listed = open_resolved_dataset_unchecked(location, so, table_id).branches.list() or {}
    except (OSError, ValueError) as exc:
        raise store_refusal(exc, reading=f"listing the branches of {location!r}", so="no commit of a branch was answered") from exc
    if branch not in listed:
        raise TableBranchNotFoundError(f"branch {branch!r} not found")
    return identifier_of(listed[branch]) or ""


#: The key of a branch's identifier in branch listings and in events. Callers read it, so do not rename it.
BRANCH_IDENTIFIER_KEY: Final = "branch_identifier"


def tag_event_ref(location: str, so: StorageOptions, table_id: list[str], *, branch: str | None) -> dict[str, str]:
    """The branch and its identifier, for the event of a tag on it. Each branch numbers its own versions.

    Empty for main. The identifier is left out when it could not be read.
    """
    ref = recorded_branch(branch)
    if ref is None:
        return {}
    identifier = branch_identifier(location, so, table_id, branch=ref)
    return {"branch": ref, **({BRANCH_IDENTIFIER_KEY: identifier} if identifier is not None else {})}


def tag_incarnation(entry: object) -> str | None:
    """When a listed tag was created, which tells it from one created later under the same name.

    Lance keeps the time when the tag is moved (pylance 15.0.0).
    """
    created = entry.get("created_at") if isinstance(entry, dict) else None
    return created.isoformat() if isinstance(created, datetime) else None


def identifier_of(entry: object) -> str | None:
    """The identifier of a listed branch, or `None` when it has none.

    Lance lists one pair of version and uuid for each branch from main down to this one. The last uuid is this branch's.
    """
    chain = entry.get("branch_identifier") if isinstance(entry, dict) else None
    if not isinstance(chain, list) or not chain:
        return None
    last = chain[-1]
    return str(last[1]) if isinstance(last, tuple | list) and len(last) == 2 else None


def payload_schema_fields(schema: pa.Schema, table_id: list[str]) -> SchemaFields:
    """The columns of a new table for its event, taken from the data it was created with. Empty when that fails.

    Do not use it for a create in mode `ExistOk`, which may keep a table with other columns.
    """
    try:
        return facet_fields(schema)
    except BaseException as exc:
        if not is_fault(exc):
            raise
        log.warning("schema_facet_parse_failed", extra={"table": table_id, "error": str(exc)}, exc_info=exc)
        return []


def commit_ref_key(location: str, so: StorageOptions, table_id: list[str], *, branch: str | None) -> str:
    """The key under which the catalog records commits to a branch: `""` for main, else its name and identifier.

    Raises:
        ServiceUnavailableError: The store did not answer.
        TableChangedError: There is no readable dataset at the location any more.
    """
    if branch is None:
        return ""
    try:
        listed = open_resolved_dataset_unchecked(location, so, table_id).branches.list() or {}
    except (OSError, ValueError) as exc:
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError("the object store did not answer listing the table's branches") from exc
        log.warning("commit_ref_unread", extra={"table": table_id, "location": location, "error": str(exc)[:300]})
        raise table_claims.TableChangedError("the table changed while the request was served: its branches could not be listed") from exc
    return commit_rows.ref_key(branch, identifier_of(listed.get(branch)))


#: The fields of a `lance.LanceOperation` class that a history row shows when the operation has them.
_TXN_DETAIL_FIELDS = (
    "predicate",
    "update_mode",
    "fields_modified",
    "updated_fragments",
    "new_fragments",
    "removed_fragment_ids",
    "deleted_fragment_ids",
    "fragments",
    "new_indices",
    "removed_indices",
    "groups",
    "replacements",
    "data_change",
    "version",
)


#: A `Restore` has a `version` too, the one it restored. Under that name it would replace the row's own version.
_TXN_FIELD_RENAMES: Final = frozendict({"version": "restored_from"})


class HistoryPage(BaseModel):
    """One page of a table's history, newest version first."""

    model_config = ConfigDict(frozen=True)

    rows: list[dict[str, Any]]
    #: Pass it as `before` for the next page. `None` on the last page.
    before: int | None


#: What Lance counts in the summary it lists a version with: its rows without the deleted ones, and its data files.
type _Counted = Literal["total_rows", "total_data_files"]


def _held(entry: Mapping[str, Any] | None, counted: _Counted) -> int | None:
    """How many of `counted` a version holds. `None` where Lance recorded no count."""
    count = None if entry is None else entry["metadata"].get(counted)
    return None if count is None else int(count)


def _changed(by_number: Mapping[int, Mapping[str, Any]], version: int, counted: _Counted) -> int | None:
    """How many more of `counted` a version holds than the one before it, negative for fewer.

    `None` where either count is unknown, as after a cleanup removed the version before. Comparing with an older one would
    give this version the removed ones' changes.
    """
    held = _held(by_number[version], counted)
    earlier = 0 if version == 1 else _held(by_number.get(version - 1), counted)
    return None if held is None or earlier is None else held - earlier


def _unmodelled_operation(table: table_claims.DoorTable, so: StorageOptions, transaction: lance.Transaction) -> str | None:
    """The name of an operation of main that pylance has no class for, from the transaction's own file.

    `None`, with a log line, when that file cannot be read, and `None` for an operation the catalog has no name for.
    """
    try:
        fs, base = dataset_fs(table.location, so)
        name = committed_files.transaction_file(None, transaction.read_version, transaction.uuid)
        with fs.open_input_stream(f"{base.rstrip('/')}/{name}") as source:
            return manifest_bytes.operation_name(source.read())
    except (OSError, InvalidInputError) as exc:
        log.info("txn_unreadable", extra={"table": table.segments, "transaction": transaction.uuid, "error": str(exc), "error_type": type(exc).__name__})
        return None


def table_history(table: table_claims.DoorTable, so: StorageOptions, limit: int = 50, *, before: int | None = None) -> HistoryPage:
    """One page of the versions of main: when each was committed, what changed in it and how many rows and data files it holds.

    Who committed a version is not here, since Lance does not record it.

    Args:
        table: The table.
        so: The options that reach the store.
        limit: The most rows to return. Each costs a read of the store, but every version is listed for each page.
        before: Return only versions below this one.
    """
    dataset = table.open_unchecked(so)
    by_number = {int(entry["version"]): entry for entry in dataset.versions()}
    below = sorted((number for number in by_number if before is None or number < before), reverse=True)
    versions = [by_number[number] for number in below[:limit]]
    out: list[dict[str, Any]] = []
    for entry in versions:
        version = int(entry["version"])
        row: dict[str, Any] = {
            "version": version,
            "timestamp": committed_at(entry).isoformat(),
            "operation": None,
            "rows": _held(entry, "total_rows"),
            "rows_changed": _changed(by_number, version, "total_rows"),
            "files": _held(entry, "total_data_files"),
            "files_changed": _changed(by_number, version, "total_data_files"),
        }
        try:
            txn = dataset.read_transaction(version)
        except Exception as exc:  # noqa: BLE001 — one version's failure is that version's row, never the door's
            # The version is still listed, with a null operation. It is logged without a traceback, since many versions of
            # one table can fail alike.
            log.info("txn_unreadable", extra={"table": table.segments, "version": version, "error": str(exc), "error_type": type(exc).__name__})
            out.append(row)
            continue
        if txn is None:
            out.append(row)
            continue
        op = txn.operation
        # pylance gives an operation it has no class for as `BaseOperation`, which names nothing. `compact_files` commits one.
        if type(op) is lance.LanceOperation.BaseOperation:
            row["operation"] = _unmodelled_operation(table, so, txn)
            out.append(row)
            continue
        row["operation"] = type(op).__name__
        for field in _TXN_DETAIL_FIELDS:
            if not hasattr(op, field):
                continue
            value = getattr(op, field)
            row[_TXN_FIELD_RENAMES.get(field, field)] = len(value) if isinstance(value, (list, tuple)) else value
        # An `Overwrite` has `new_schema`. `Project` and `Merge`, which drop and add columns, have `schema`.
        row["schema_set"] = any(getattr(op, name, None) is not None for name in ("new_schema", "schema"))
        out.append(row)
    return HistoryPage(rows=out, before=int(versions[-1]["version"]) if len(below) > limit else None)
