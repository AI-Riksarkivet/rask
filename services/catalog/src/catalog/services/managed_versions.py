"""`CreateTableVersion`: judges the manifest a client staged for its commit, then makes it the table's next version.

The client has already written its files and a staged manifest, `_versions/<n>.manifest-<uuid>`. A refusal changes nothing
of the table.

pylance cannot open a staged manifest, but it opens a detached one, `_versions/d<id>.manifest`, which never becomes the
latest version. So `stage` writes the manifest there with its `version` field set to `<id>`, because Lance refuses a
manifest that states another version than the one asked for. Judge that copy, then delete it with `discard`.
"""

import json
import logging
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING, Final

import lance
import numpy as np
import pyarrow as pa
import pyarrow.fs as pafs
from lance.fragment import DataFile, RowIdMeta
from lance_namespace import (
    ConcurrentModificationError,
    CreateTableVersionRequest,
    CreateTableVersionResponse,
    InternalError,
    InvalidInputError,
    LanceNamespaceError,
    ServiceUnavailableError,
    TableBranchNotFoundError,
    UnsupportedOperationError,
)
from pydantic import BaseModel, InstanceOf

from catalog.core import encoding, formats, lineage_emit, manifest_bytes, primary_keys, provenance_guard, table_objects
from catalog.core.base_judge import BaseJudge, require_sanctioned_bases
from catalog.core.config import shared_lance_session
from catalog.core.namespace import overlapping_segments
from catalog.core.scan_bounds import rows_a_batch_reading
from catalog.core.vending import labelled_fields
from catalog.services import (
    client_fragments,
    commit_attempts,
    commit_rows,
    commit_turns,
    committed_files,
    contracts,
    held_indices,
    maintenance,
    row_digests,
    row_versions,
    table_claims,
)
from catalog.services.commit_attempts import Ending, WrittenBy
from catalog.services.tables import commits, versions
from lakehouse.lancekit import features, manifest_names
from lakehouse.lancekit.auto_cleanup import AUTO_CLEANUP_PREFIX
from lakehouse.lancekit.branch_layout import BRANCH_CONTAINER
from lakehouse.lancekit.features import CREATE_FORMAT, table_file_format
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.naming import PLATFORM_PREFIX, is_canonical_uuid
from lakehouse.problems.ns_errors import TransactionRolledBackError
from lakehouse.records import base_registry
from lakehouse.records.committed_files import CommittedFiles
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.outage import reads_as_store_outage


if TYPE_CHECKING:
    from lance.lance.indices import IndexDescription


log = logging.getLogger(__name__)


class CommitRef(BaseModel):
    """The ref a commit continues: main, or a branch of the table."""

    #: The table's root, for a branch too.
    table_location: str
    #: `None` for main.
    branch: str | None = None
    #: pylance's `branch_identifier`, which differs for a branch created again under the same name. `None` for main.
    identifier: str | None = None

    @property
    def key(self) -> str:
        """The ref's key in the catalog's commit rows."""
        return commit_rows.ref_key(self.branch, self.identifier)

    @property
    def location(self) -> str:
        """Where the ref's own versions and files are: the table's root, or `tree/<branch>` beneath it."""
        root = self.table_location.rstrip("/")
        return root if self.branch is None else f"{root}/{BRANCH_CONTAINER}/{self.branch}"


def commit_ref(table_location: str, so: StorageOptions, branch: str | None) -> CommitRef:
    """The ref that `branch` names on a table: main for `None`.

    Raises:
        TableBranchNotFoundError: The table has no such branch. A commit cannot create one.
        ServiceUnavailableError: The object store did not answer.
    """
    if branch is None:
        return CommitRef(table_location=table_location)
    listed = _listed_branches(table_location, so)
    if branch not in listed:
        raise TableBranchNotFoundError(
            f"branch {branch!r} does not exist: a branch is created through CreateTableBranch (POST /v1/table/{{id}}/branches/create), "
            "and each later version of it is committed here"
        )
    return CommitRef(table_location=table_location, branch=branch, identifier=versions.identifier_of(listed[branch]))


def _listed_branches(table_location: str, so: StorageOptions) -> dict[str, object]:
    """The table's branches by name, or none when it has no readable dataset.

    pylance raises the same error types for an absent dataset and a store that did not answer, so the two are told apart.
    """
    try:
        return dict(open_dataset(table_location, storage_options=so.in_clear() or None, session=shared_lance_session()).branches.list() or {})
    except (OSError, ValueError) as exc:
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError("the object store did not answer listing the table's branches") from exc
        return {}


class StagedVersion(BaseModel):
    """A staged manifest, copied so that it can be judged and finalized, with what it states."""

    #: The ref's own location, where its versions and the files it adds are.
    location: str
    #: The table's root.
    table_location: str
    #: `None` for main.
    branch: str | None = None
    #: The detached copy to judge.
    detached_id: int
    #: The unchanged copy to finalize. The writer can overwrite its own staged manifest at any time, but its credential is
    #: denied a put of `_versions/*.manifest`, so what is finalized is what was judged.
    finalize_id: int
    #: The writer's own staged manifest.
    staged_uri: str
    version: int
    #: The name of the Lance operation.
    operation: str
    #: The properties of the staged transaction, where a writer names its run.
    properties: dict[str, str] = {}
    #: The staged transaction, under whose uuid the commit's author is recorded.
    transaction: InstanceOf[lance.Transaction]
    #: The `commit_rows.manifest_digest` of the finalize copy.
    manifest_digest: str = ""
    #: `None` when the manifest states none.
    max_fragment_id: int | None = None
    #: `None` when the manifest states none.
    next_row_id: int | None = None
    #: The bytes that list its indices. `None` when it has none.
    index_section: bytes | None = None
    #: The result of `updates_existing_indices`.
    updates_existing_indices: bool = False

    @property
    def creates(self) -> bool:
        """Whether this is the table's first version."""
        return self.branch is None and self.version == 1


def _staged_uri(location: str, manifest_path: str) -> str:
    """The URI of a staged manifest; refuses a path that is not a staged name directly under the ref's `_versions/`.

    pylance sends the path without a scheme and without a leading slash.
    """
    root = location.rstrip("/")
    prefix = f"{table_objects.object_store_path(root)}/_versions/"
    name = manifest_path.removeprefix(prefix) if manifest_path.startswith(prefix) else ""
    if "/" in name or manifest_names.staged_version(name) is None:
        raise InvalidInputError(f"manifest_path {manifest_path!r} is not a staged manifest under the ref's _versions/")
    return f"{root}/_versions/{name}"


def _latest_version(location: str, so: StorageOptions) -> int:
    """The ref's latest committed version, or 0 when it has none.

    Raises:
        ServiceUnavailableError: The object store did not answer.
        InternalError: The ref has a committed version that does not open. Answering 0 would let a commit take version 1
            again on a table whose old versions were cleaned up.
    """
    try:
        return int(open_dataset(location, storage_options=so.in_clear() or None, session=shared_lance_session()).version)
    except (OSError, ValueError) as exc:
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError("the object store did not answer reading the table's latest version") from exc
        if table_objects.holds_a_version(location, so):
            raise InternalError("commit refused: the table's latest committed version cannot be opened, so no commit can follow it") from exc
        return 0


def _write(location: str, so: StorageOptions, name: str, *, body: bytes) -> None:
    fs, base = table_objects.dataset_fs(location, so)
    with fs.open_output_stream(f"{base.rstrip('/')}/_versions/{name}") as sink:
        sink.write(body)


def _plant_or_discard(location: str, so: StorageOptions, bodies: dict[int, bytes]) -> None:
    """Write each manifest of `bodies` as a detached one under its id. Deletes all of them before it raises.

    One left behind could stay for good, because Lance's cleanup keeps detached manifests.
    """
    try:
        for planted, body in bodies.items():
            _write(location, so, manifest_names.detached_name(planted), body=body)
    except BaseException:
        _discard(location, so, *bodies)
        raise


class VersionTakenError(ConcurrentModificationError):
    """Another writer committed the version first. The transaction and operation are kept so its writer can get the next turn."""

    def __init__(self, message: str, *, transaction_uuid: str, operation: str) -> None:
        super().__init__(message)
        self.transaction_uuid = transaction_uuid
        self.operation = operation


def writer_turn(caller: str | None, transaction_uuid: str, operation: str) -> commit_turns.Writer | None:
    """The writer that gets the ref's next commit turn if this commit loses its race. pylance retries under the same uuid.

    `None` for a `Merge`, which pylance does not retry: a turn kept for it would only make the ref's other writers wait.
    """
    if operation == "Merge":
        return None
    return commit_turns.Writer(caller=caller or "", transaction=transaction_uuid)


def stage(ref: CommitRef, so: StorageOptions, request: CreateTableVersionRequest) -> StagedVersion:
    """Copy the staged manifest that a request names, once to judge and once to finalize, and read what it states.

    The version must be the one after the ref's latest. An older number may be free because a cleanup removed that
    version, and filling it would rewrite history.

    Call `discard` once the version is judged, and `refuse` too if it does not go on to `finalize`. When this raises, it has
    deleted both copies.

    Raises:
        InvalidInputError: The path names no staged manifest of the ref, the manifest is too large or cannot be opened, or
            its version does not follow the latest one.
        VersionTakenError: The ref already has this version.
        ServiceUnavailableError: The object store did not answer.
        InternalError: The ref's latest version does not open, so no commit can follow it.
    """
    location = ref.location
    staged = _staged_uri(location, request.manifest_path)
    latest = _latest_version(location, so)
    if request.version > latest + 1:
        raise InvalidInputError(f"commit refused: version {request.version} does not follow the latest version {latest}")
    if request.naming_scheme not in (None, "V2"):
        raise InvalidInputError(f"commit refused: the table's manifests are named V2, not {request.naming_scheme}")
    manifest = _staged_manifest(location, so, staged, manifest_path=request.manifest_path)
    stated = manifest_bytes.varint_field(manifest_bytes.manifest_message(manifest), manifest_bytes.VERSION_FIELD)
    indices = manifest_bytes.index_section(manifest)
    detached_id, finalize_id = manifest_bytes.detached_id(), manifest_bytes.detached_id()
    _plant_or_discard(location, so, {detached_id: manifest_bytes.with_manifest_version(manifest, detached_id), finalize_id: manifest})
    transaction = _planted_transaction_or_discard(location, so, detached_id=detached_id, finalize_id=finalize_id)
    operation = type(transaction.operation).__name__
    if operation == lance.LanceOperation.BaseOperation.__name__:
        operation = _unmodelled_operation(manifest) or operation
    # Checked only now, because the error names the transaction, which had to be read first.
    if request.version <= latest:
        _discard(location, so, detached_id, finalize_id)
        commit_attempts.record(WrittenBy.CLIENT, _counted_as(operation, creates=ref.branch is None and request.version == 1), Ending.LOST)
        raise VersionTakenError(
            f"commit refused: version {request.version} is taken, the latest version is {latest}; stage the commit again on it",
            transaction_uuid=transaction.uuid,
            operation=operation,
        )
    if stated != request.version:
        _discard(location, so, detached_id, finalize_id)
        raise InvalidInputError(f"commit refused: the staged manifest is version {stated}, the request names {request.version}")
    properties = dict(transaction.transaction_properties or {})
    updates = (
        operation == "CreateIndex"
        and latest >= 1
        and updates_existing_indices(transaction.operation, _indices_at(location, so, latest, discard=(detached_id, finalize_id)))
    )
    return StagedVersion(
        location=location,
        table_location=ref.table_location,
        branch=ref.branch,
        detached_id=detached_id,
        finalize_id=finalize_id,
        staged_uri=staged,
        version=request.version,
        operation=operation,
        properties=properties,
        transaction=transaction,
        manifest_digest=commit_rows.manifest_digest(manifest),
        max_fragment_id=manifest_bytes.varint_field(manifest_bytes.manifest_message(manifest), manifest_bytes.MAX_FRAGMENT_ID_FIELD),
        next_row_id=manifest_bytes.varint_field(manifest_bytes.manifest_message(manifest), manifest_bytes.NEXT_ROW_ID_FIELD),
        index_section=indices,
        updates_existing_indices=updates,
    )


def updates_existing_indices(operation: lance.LanceOperation.BaseOperation, existing: Sequence[IndexDescription]) -> bool:
    """Whether a commit only updates indices the table already has, as pylance's `optimize_indices` does.

    A maintainer may commit that; creating, dropping or replacing an index takes a writer. So every index it adds must have
    the name, fields and type of one in `existing`, and it may remove segments of those indices only.

    Args:
        operation: The operation of the staged transaction.
        existing: The indices of the version the commit follows.
    """
    if not isinstance(operation, lance.LanceOperation.CreateIndex) or not operation.new_indices:
        return False
    added, removed = operation.new_indices, operation.removed_indices
    kept = {(index.name, tuple(index.fields), index.type_url): {segment.uuid for segment in index.segments} for index in existing}
    named: set[str] = set()
    for index in added:
        details = index.index_details
        key = (index.name, tuple(index.fields), details[0] if details else None)
        if key not in kept:
            return False
        named.add(index.name)
    segments = {uuid for (name, _, _), uuids in kept.items() if name in named for uuid in uuids}
    return all(index.uuid in segments for index in removed)


def _indices_at(location: str, so: StorageOptions, version: int, *, discard: tuple[int, int]) -> list[IndexDescription]:
    """The ref's indices at `version`. Deletes the two copies in `discard` before it raises."""
    try:
        return list(open_dataset(location, version=version, storage_options=so.in_clear() or None, session=shared_lance_session()).describe_indices())
    except (OSError, ValueError) as exc:
        _discard(location, so, *discard)
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError("the object store did not answer reading the indices of the version a commit follows") from exc
        raise InternalError(f"commit refused: the table's version {version} does not open: {exc}") from exc
    except BaseException:
        _discard(location, so, *discard)
        raise


#: The most bytes a staged manifest may hold, since it is read and copied in memory. An append of 100,000 fragments of
#: 20 columns takes 26 MiB (pylance 15.0.0).
MAX_STAGED_MANIFEST_BYTES: Final = 64 * 1024 * 1024


def _staged_manifest(location: str, so: StorageOptions, staged: str, *, manifest_path: str) -> bytes:
    """The bytes of the staged manifest; refuses one that is absent or over `MAX_STAGED_MANIFEST_BYTES`."""
    fs, _ = table_objects.dataset_fs(location, so)
    try:
        with fs.open_input_file(table_objects.dataset_fs(staged, so)[1]) as source:
            size = source.size()
            if size > MAX_STAGED_MANIFEST_BYTES:
                raise InvalidInputError(
                    f"commit refused: the staged manifest at {manifest_path} is {size:,} bytes, over the {MAX_STAGED_MANIFEST_BYTES:,} bytes "
                    "a staged manifest may hold; compact the table, or commit fewer fragments at once"
                )
            return bytes(source.read(size))
    except FileNotFoundError as exc:
        raise InvalidInputError(f"commit refused: no staged manifest is at {manifest_path}") from exc


def _planted_transaction_or_discard(location: str, so: StorageOptions, *, detached_id: int, finalize_id: int) -> lance.Transaction:
    """The transaction of the copy `detached_id`. Deletes both copies before it raises."""
    try:
        transaction = open_dataset(location, version=detached_id, storage_options=so.in_clear() or None, session=shared_lance_session()).read_transaction(
            detached_id
        )
    except (OSError, ValueError) as exc:
        _discard(location, so, detached_id, finalize_id)
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError("the object store did not answer opening the staged version") from exc
        # The client wrote the manifest, so one that Lance cannot open is the client's error. Lance's own words can name the
        # catalog's copy of it.
        raise InvalidInputError(
            f"commit refused: the staged manifest cannot be opened: it is damaged, or uses a feature that pylance {lance.__version__}, which the "
            "catalog runs, does not read"
        ) from exc
    except BaseException:
        _discard(location, so, detached_id, finalize_id)
        raise
    if transaction is None or not is_canonical_uuid(transaction.uuid):
        _discard(location, so, detached_id, finalize_id)
        raise InvalidInputError("commit refused: the staged manifest names no transaction with a canonical uuid, which the catalog records its author under")
    return transaction


def _unmodelled_operation(manifest: bytes) -> str | None:
    """The name of an operation that pylance has no class for, read from the manifest's bytes. `None` when unknown.

    A compaction commits such an operation, `ReserveFragments`, before its `Rewrite`.
    """
    inline = manifest_bytes.transaction_section(manifest)
    if inline is None:
        return None
    return manifest_bytes.operation_name(inline)


def _open(staged: StagedVersion, so: StorageOptions) -> lance.LanceDataset:
    return open_dataset(staged.location, version=staged.detached_id, storage_options=so.in_clear() or None, session=shared_lance_session())


class _Fragments(BaseModel):
    """What a staged version adds to the one it follows."""

    new: list[InstanceOf[lance.FragmentMetadata]]
    #: The fragments of the version it follows that it keeps, each as that version has it and as this one does.
    kept: list[tuple[InstanceOf[lance.FragmentMetadata], InstanceOf[lance.FragmentMetadata]]]
    #: The data files it adds, to new fragments and to those it keeps, each with its fragment.
    added_files: list[tuple[InstanceOf[lance.FragmentMetadata], InstanceOf[DataFile]]]


def _split(proposed: lance.LanceDataset, current: lance.LanceDataset | None) -> _Fragments:
    """The fragments and data files that `proposed` adds.

    Raises:
        InvalidInputError: A new fragment names a data file the table already has, which would bring back deleted rows.
    """
    held = {fragment.fragment_id: fragment.metadata for fragment in current.get_fragments()} if current is not None else {}
    held_paths = {data_file.path for metadata in held.values() for data_file in metadata.files}
    fragments = [fragment.metadata for fragment in proposed.get_fragments()]
    new = [metadata for metadata in fragments if metadata.id not in held]
    kept = [(held[metadata.id], metadata) for metadata in fragments if metadata.id in held]
    for metadata in new:
        resurrected = [data_file.path for data_file in metadata.files if data_file.path in held_paths]
        if resurrected:
            raise InvalidInputError(f"commit refused: new fragment {metadata.id} names data file(s) the table already holds: {resurrected[:5]}")
    added = [(metadata, data_file) for metadata in [*new, *(after for _, after in kept)] for data_file in metadata.files if data_file.path not in held_paths]
    return _Fragments(new=new, kept=kept, added_files=added)


class _HeldManifest(BaseModel):
    """What the manifest of the version that a commit follows holds and pylance does not expose."""

    #: The first stable row id not yet given out.
    next_row_id: int
    #: `None` when no fragment id has been given out.
    max_fragment_id: int | None
    #: The section that lists its indices.
    index_section: bytes | None


class _Judged(BaseModel):
    """What the rules of `judge` read: a staged version and the version it follows."""

    staged: StagedVersion
    so: StorageOptions
    proposed: InstanceOf[lance.LanceDataset]
    #: The version it follows. `None` for the table's first version.
    current: InstanceOf[lance.LanceDataset] | None
    split: _Fragments
    #: Of `current`.
    held: _HeldManifest | None

    @property
    def followed(self) -> lance.LanceDataset:
        """The version this one follows; raises `InvalidInputError` when this is the table's first."""
        if self.current is None:
            raise InvalidInputError(f"commit refused: a {self.staged.operation} needs a version to follow, and this is the table's first")
        return self.current

    @property
    def adds_data(self) -> bool:
        """Whether it adds data files with rows the table did not have before."""
        return bool(self.split.added_files) and self.staged.operation not in _CARRIES_HELD_ROWS

    @property
    def new_ids(self) -> set[int]:
        return {metadata.id for metadata in self.split.new}

    @property
    def redeleted(self) -> set[int]:
        """The fragments it keeps with another deletion file."""
        return {after.id for before, after in self.split.kept if _deletions(before) != _deletions(after)}

    @property
    def taken_from(self) -> set[int]:
        """The fragments of the followed version that it takes rows out of, whole or by a deletion file."""
        kept = {metadata.id for metadata, _ in self.split.kept}
        return self.redeleted | {fragment.fragment_id for fragment in self.followed.get_fragments() if fragment.fragment_id not in kept}


def _refuse_changed_invariants(proposed: lance.LanceDataset, current: lance.LanceDataset | None) -> None:
    """A table is created with the file version and stable row ids of `CREATE_FORMAT`, and no commit changes them."""
    if current is None:
        chosen = table_file_format(proposed)
        missing = [
            *([f'data_storage_version="{CREATE_FORMAT.data_storage_version}"'] if chosen.data_storage_version != CREATE_FORMAT.data_storage_version else []),
            *(["enable_stable_row_ids=True"] if chosen.stable_row_ids != CREATE_FORMAT.stable_row_ids else []),
        ]
        if missing:
            raise InvalidInputError(
                f"commit refused: a table's first write needs {' and '.join(missing)}. The table's name is declared now, so "
                'write again with mode="append" or mode="overwrite"; mode="create" is refused.'
            )
        return
    if table_file_format(proposed) != table_file_format(current):
        raise InvalidInputError("commit refused: a commit may not change the table's data_storage_version or its stable row ids")


def _refuse_changed_schema_governance(proposed: lance.LanceDataset, current: lance.LanceDataset | None, *, operation: str) -> None:
    """Reserved schema metadata, provenance and key columns, and `rask.*` field metadata stay as they were.

    Each is changed through an endpoint that asks for its own permission, which a commit would get around.

    Field metadata is compared by field id, so that a renamed field keeps its own. An `Overwrite` is compared by path,
    because Lance numbers the fields of its new schema by position.
    """
    after = proposed.schema
    reserved_after = {key: value for key, value in (after.metadata or {}).items() if provenance_guard.is_reserved_key(key)}
    if current is None:
        provenance_guard.refuse_reserved_keys(reserved_after, door="version/create")
        return
    before = current.schema
    reserved_before = {key: value for key, value in (before.metadata or {}).items() if provenance_guard.is_reserved_key(key)}
    if reserved_after != reserved_before:
        raise InvalidInputError("commit refused: reserved schema metadata (lineage.*, rask.*) is changed only through schema_metadata/update")
    for path in provenance_guard.protected_paths(before):
        kept, was = _field_at(after, path), _field_at(before, path)
        if kept is None or was is None or not kept.equals(was, check_metadata=True):
            raise InvalidInputError(f"commit refused: provenance or key column {path!r} is changed or dropped; it is kept by every commit")
    if operation == "Overwrite":
        relabelled = provenance_guard.field_labels(after) != provenance_guard.field_labels(before)
    else:
        relabelled = _labels_by_field_id(proposed) != _labels_by_field_id(current)
    if relabelled:
        raise InvalidInputError("commit refused: field metadata under rask.* is changed only through update_field_metadata")


def _labels_by_field_id(dataset: lance.LanceDataset) -> dict[int, dict[str, str]]:
    return {field_id: governed for field_id, (_path, governed) in labelled_fields(dataset).items()}


def _field_at(schema: pa.Schema, path: str) -> pa.Field | None:
    head, _, rest = path.partition(".")
    if head not in schema.names:
        return None
    field = schema.field(head)
    for part in rest.split(".") if rest else []:
        if not pa.types.is_struct(field.type) or field.type.get_field_index(part) < 0:
            return None
        field = field.type.field(part)
    return field


def _refuse_config(proposed: lance.LanceDataset, current: lance.LanceDataset | None) -> None:
    """Refuse config that sets a feature flag, turns on auto-cleanup, steers compaction or changes a `rask.*` key."""
    after = dict(proposed.config())
    formats.refuse_flag_locking_keys([*after, *(proposed.schema.metadata or {})], door="commit refused")
    # With auto-cleanup on, Lance deletes old versions inside the next commit.
    armed = sorted(key for key in after if key.startswith(AUTO_CLEANUP_PREFIX))
    if armed:
        raise InvalidInputError(f"commit refused: manifest config arms Lance auto-cleanup ({armed}), which deletes versions inside a commit")
    if steering := formats.compaction_config_keys(after):
        raise InvalidInputError(
            f"commit refused: manifest config carries {steering}, which Lance would plan a compaction from in place of the table's maintenance policy"
        )
    before = dict(current.config()) if current is not None else {}
    if {k: v for k, v in after.items() if k.startswith(PLATFORM_PREFIX)} != {k: v for k, v in before.items() if k.startswith(PLATFORM_PREFIX)}:
        raise InvalidInputError("commit refused: rask.* table config is the catalog's own and is not changed by a commit")


def _bases_by_id(dataset: lance.LanceDataset) -> dict[int, tuple[str, bool, str | None]]:
    """The table's bases by the id a file names one with: two bases that trade ids send every such file to the other."""
    return {base_id: (base.path, base.is_dataset_root, base.name) for base_id, base in dataset.base_paths().items()}


def _refuse_bases(version: _Judged, judge: BaseJudge) -> None:
    """The table's bases are unchanged and permitted, and every added data file is under the table's own location."""
    refs = features.manifest_base_path_refs(version.proposed)
    if version.current is not None and _bases_by_id(version.proposed) != _bases_by_id(version.current):
        raise InvalidInputError("commit refused: a commit may not add, remove or repoint the table's bases")
    require_sanctioned_bases(version.staged.table_location, refs, judge=judge)
    if version.staged.operation == "Restore":
        # Its files are those of an older version of the table, which `_refuse_a_restore_of_something_else` compares.
        return
    based = [data_file.path for _, data_file in version.split.added_files if data_file.base_id is not None]
    if based:
        raise InvalidInputError(
            f"commit refused: {len(based)} added data file(s) resolve through a base, e.g. {based[:5]}; write them under the table's own data/"
        )


def _refuse_foreign_file_versions(version: _Judged) -> None:
    """Every added data file has the table's file version; another would set reader flag 256, which nothing removes."""
    added = [data_file for _, data_file in version.split.added_files]
    reason = features.describe_foreign_data_file_versions(version.proposed.data_storage_version, added)
    if reason is not None:
        raise InvalidInputError(f"commit refused: {reason}")


#: The field id Lance puts over a column of a data file that a newer file of the fragment replaced
#: (`lance_docs/lance/format/table/index.md` § Data Evolution).
_REPLACED: Final = -2


def _refuse_changed_held_files(version: _Judged) -> None:
    """A fragment the commit keeps names the files it had, described as they were, and those the commit adds.

    A footer cannot settle this, since it names the columns as they were when the file was written. So a held file is
    compared with what the followed version says of it, and the columns read from held files are judged by field id.
    """
    if version.current is None or version.staged.operation == "Restore":
        return
    added = {data_file.path for _, data_file in version.split.added_files}
    for before, after in version.split.kept:
        if after.physical_rows != before.physical_rows:
            raise InvalidInputError(f"commit refused: fragment {after.id} has physical_rows={before.physical_rows}, and the commit says {after.physical_rows}")
        # No Lance operation renumbers the rows of a fragment it keeps (pylance 15.0.0), and an index finds rows by these ids.
        if _json_of(after.row_id_meta) != _json_of(before.row_id_meta):
            raise InvalidInputError(f"commit refused: the commit gives the rows of held fragment {after.id} other stable row ids; a row keeps its id")
        held = {data_file.path: data_file for data_file in before.files}
        for data_file in after.files:
            if (was := held.get(data_file.path)) is not None:
                _refuse_a_changed_description(after.id, was, data_file)
            elif data_file.path not in added:
                raise InvalidInputError(f"commit refused: fragment {after.id} names data file {data_file.path!r}, which the table holds in another fragment")
        if len({data_file.path for data_file in after.files}) < len(after.files):
            raise InvalidInputError(f"commit refused: fragment {after.id} names one data file twice")
    _refuse_false_sizes(version, version.split.kept)
    if version.split.kept:
        before_shapes, after_shapes = client_fragments.field_shapes(version.followed), client_fragments.field_shapes(version.proposed)
        _refuse_changed_types(before_shapes, after_shapes)
        _refuse_a_dropped_field_id(version, brought=after_shapes.keys() - before_shapes.keys())
        _refuse_an_emptied_column(version, after_shapes)
        _refuse_not_null_over_nulls(version, before_shapes, after_shapes)


def _json_of(row_ids: RowIdMeta | None) -> str | None:
    return None if row_ids is None else row_ids.json()


def _refuse_a_changed_description(fragment_id: int, held: DataFile, named: DataFile) -> None:
    """The commit describes a held data file as the table does, but for a replaced column. `_refuse_false_sizes` judges its size."""
    where = f"commit refused: fragment {fragment_id} holds data file {held.path!r}"
    if len(named.fields) != len(held.fields) or any(now not in (was, _REPLACED) for was, now in zip(held.fields, named.fields, strict=False)):
        raise InvalidInputError(
            f"{where} with field ids {held.fields}, and the commit says {named.fields}; a held file's field id may only become {_REPLACED}, for a column "
            "that another file of the fragment now holds"
        )
    for name in ("column_indices", "file_major_version", "file_minor_version", "base_id"):
        was, now = getattr(held, name), getattr(named, name)
        if now != was:
            raise InvalidInputError(f"{where} with {name}={was}, and the commit says {now}")
    if named.file_metadata_size_bytes != held.file_metadata_size_bytes:
        raise InvalidInputError(f"{where} with file_metadata_size_bytes={held.file_metadata_size_bytes}, and the commit says {named.file_metadata_size_bytes}")


def _refuse_false_sizes(version: _Judged, kept: Sequence[tuple[lance.FragmentMetadata, lance.FragmentMetadata]]) -> None:
    """A held file keeps the size the table knew, and a size given to one that had none is the object's own.

    Lance fills such a size in with any commit (pylance 15.0.0), and finds the file's footer by it from then on.
    """
    learned: list[DataFile] = []
    for before, after in kept:
        known = {data_file.path: data_file.file_size_bytes for data_file in before.files}
        for data_file in after.files:
            if data_file.path not in known or data_file.file_size_bytes == (size := known[data_file.path]):
                continue
            if size is not None:
                raise InvalidInputError(
                    f"commit refused: fragment {after.id} holds data file {data_file.path!r} with file_size_bytes={size}, and the commit says "
                    f"{data_file.file_size_bytes}"
                )
            learned.append(data_file)
    if not learned:
        return
    bases = version.proposed.base_paths()
    own = f"{version.staged.location.rstrip('/')}/data"

    def directory(base_id: int | None) -> str:
        if base_id is None:
            return own
        base = bases[base_id]
        return f"{base.path.rstrip('/')}/data" if base.is_dataset_root else base.path.rstrip("/")

    sizes = table_objects.object_sizes([f"{directory(data_file.base_id)}/{data_file.path}" for data_file in learned], so=version.so)
    for data_file, size in zip(learned, sizes, strict=True):
        if data_file.file_size_bytes != size:
            raise InvalidInputError(
                f"commit refused: the commit says file_size_bytes={data_file.file_size_bytes} of held data file {data_file.path!r}, which has {size}"
            )


type _Shapes = dict[int, client_fragments.FieldShape]


def _refuse_changed_types(before: _Shapes, after: _Shapes) -> None:
    """A field id that both versions have stands for the same type in the same place, since held files are read by it.

    Lance gives a column a new id when its type changes, and writes it to a new file.
    """
    for field_id, now in after.items():
        was = before.get(field_id)
        if was is not None and (was.type, was.parent) != (now.type, now.parent):
            raise InvalidInputError(
                f"commit refused: field id {field_id} is {was.path!r} of type {was.type}, and the commit makes it {now.path!r} of type {now.type} while the "
                "table keeps files written under it; change a type with alter_columns, which writes the column again under a new id"
            )


def _refuse_a_dropped_field_id(version: _Judged, *, brought: set[int]) -> None:
    """No field id that the commit brings into the schema is one a held file still carries.

    A dropped column stays in its files, and its type is no longer known. Lance gives an added column an id above every one
    the fragments carry (pylance 15.0.0).
    """
    for before, after in version.split.kept:
        held = {data_file.path for data_file in before.files}
        carried = sorted(brought & {field_id for data_file in after.files if data_file.path in held for field_id in data_file.fields})
        if carried:
            raise InvalidInputError(
                f"commit refused: field id(s) {carried[:5]} belong to a column that was dropped, and fragment {after.id} still holds its values; add the "
                "column under a new id, or restore a version that has it"
            )


def _refuse_an_emptied_column(version: _Judged, shapes: _Shapes) -> None:
    """Every column the version has that a kept fragment's files held is still in one of them. Lance reads a missing one as null."""
    for before, after in version.split.kept:
        left = {field_id for data_file in after.files for field_id in data_file.fields}
        emptied = sorted({field_id for data_file in before.files for field_id in data_file.fields if field_id in shapes} - left)
        if emptied:
            raise InvalidInputError(
                f"commit refused: fragment {after.id} held a value for field id(s) {emptied[:5]} ({shapes[emptied[0]].path!r}), and no data file of it does "
                "after the commit; keep the file that holds the column, or write the column to a new one"
            )


def _refuse_not_null_over_nulls(version: _Judged, before: _Shapes, after: _Shapes) -> None:
    """A field that turns not nullable has no null in the rows the table holds, as Lance's own `alter_columns` checks.

    Lance does not reach a field inside a list or a map, so that one stays nullable (pylance 15.0.0).
    """
    closed = [shape for field_id, shape in before.items() if shape.nullable and field_id in after and not after[field_id].nullable]
    if not closed:
        return
    kept = {metadata.id for metadata, _ in version.split.kept}
    fragments = [fragment for fragment in version.followed.get_fragments() if fragment.fragment_id in kept]
    for shape in closed:
        if shape.sql is None:
            raise InvalidInputError(f"commit refused: the commit makes {shape.path!r} not nullable, and a field inside a list or a map stays nullable")
        # Asked of the version it follows, since a scan of the new one takes it at its word that there is no null.
        batch_rows = rows_a_batch_reading(version.followed, shape.sql)
        nulls = version.followed.scanner(columns=[], with_row_id=True, filter=f"{shape.sql} IS NULL", limit=1, fragments=fragments, batch_size=batch_rows)
        if nulls.to_table().num_rows:
            raise InvalidInputError(f"commit refused: the commit makes {shape.path!r} not nullable, and the table holds a null there; fill it first")


def _deletions(fragment: lance.FragmentMetadata) -> str | None:
    """All a fragment says of its deletion file. `str` of one leaves out which file it is (pylance 15.0.0)."""
    return None if fragment.deletion_file is None else fragment.deletion_file.json()


@contextmanager
def _reading_deletion_files(fragment_ids: set[int]) -> Generator[None]:
    """Refuse the commit when its fragments `fragment_ids` cannot be scanned beside the deletion files it gives them.

    Lance's own words are left out of the refusal, since they can hold the store's address.
    """
    try:
        yield
    except (OSError, ValueError) as exc:
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError("the object store did not answer reading the commit's deletion files, so nothing was committed") from exc
        raise InvalidInputError(
            f"commit refused: a deletion file of fragment(s) {sorted(fragment_ids)[:5]} cannot be applied: it does not open, or it deletes a row past the "
            "fragment's physical_rows"
        ) from exc


def _refuse_a_false_count_of_deleted_rows(version: _Judged) -> None:
    """A fragment whose deletion file the commit writes or describes anew says how many rows that file deletes.

    Lance counts a table's rows by this number and does not check it (pylance 15.0.0).
    """
    if version.staged.operation == "Restore":
        return
    held = {before.id: _deletions(before) for before, _ in version.split.kept}
    fragments = []
    said: dict[int, int] = {}
    for fragment in version.proposed.get_fragments():
        metadata = fragment.metadata
        if metadata.deletion_file is None or _deletions(metadata) == held.get(metadata.id):
            continue
        fragments.append(fragment)
        # A count of 0 reads back as `None` (pylance 15.0.0), which its type does not say.
        said[metadata.id] = (metadata.physical_rows or 0) - (metadata.deletion_file.num_deleted_rows or 0)
    if not fragments:
        return
    live = dict.fromkeys(said, 0)
    with _reading_deletion_files(set(said)):
        for batch in version.proposed.scanner(columns=[], with_row_address=True, fragments=fragments).to_batches():
            # A row address is the fragment's id in its upper 32 bits.
            ids, counts = np.unique(batch.column("_rowaddr").to_numpy(zero_copy_only=False).astype(np.uint64) >> np.uint64(32), return_counts=True)
            for fragment_id, count in zip(ids.tolist(), counts.tolist(), strict=True):
                live[fragment_id] += count
    wrong = sorted(fragment_id for fragment_id, count in said.items() if live[fragment_id] != count)
    if wrong:
        raise InvalidInputError(f"commit refused: fragment(s) {wrong[:5]} state another number of deleted rows than their deletion files hold")


def _refuse_forged_files(version: _Judged) -> None:
    """Every added data file is named once, exists with its declared size, and has a footer that agrees with its fragment.

    A `Restore` is left out: it brings back files of an older version, and `_refuse_a_restore_of_something_else` compares
    them with that version.
    """
    added = version.split.added_files
    if not added or version.staged.operation == "Restore":
        return
    for metadata, data_file in added:
        client_fragments.refuse_a_malformed_data_file(metadata.id, data_file)
    paths = [data_file.path for _, data_file in added]
    if len(set(paths)) < len(paths):
        raise InvalidInputError("commit refused: one data file is named twice; every field id it carries would be minted again")
    location, so = version.staged.location, version.so
    table_objects.verify_fragment_data_files(
        location, so, [{"files": [{"path": data_file.path, "file_size_bytes": data_file.file_size_bytes}]} for _, data_file in added]
    )
    client_fragments.verify_against_footers(location, so, added, table=version.proposed, earlier=_versions_a_late_writer_opened(version))


#: Operations that add files and leave the columns as they are, so that another writer may have changed those meanwhile.
_KEEPS_THE_COLUMNS: Final = frozenset({"Append", "Update", "DataReplacement", "DataOverlay", "Rewrite"})

#: How many versions back a writer's files may have been written. Each is one manifest to read.
_MOST_VERSIONS_LATE: Final = 100


def _versions_a_late_writer_opened(version: _Judged) -> Iterator[lance.LanceDataset]:
    """The versions whose columns the commit's files may have been written under, newest first.

    An `Append` states the version its writer opened, which comes first. An `Update` states the one it was rebased onto, and
    nothing in it says which one its writer opened (pylance 15.0.0), so the ones before are tried too.
    """
    if version.staged.operation not in _KEEPS_THE_COLUMNS:
        return
    newest = min(version.staged.transaction.read_version, version.staged.version - 1)
    for number in range(newest, max(newest - _MOST_VERSIONS_LATE, 0), -1):
        if (opened := _version_named(version, number)) is not None:
            yield opened


def _refuse_unverified_blobs(version: _Judged, external_bases: Sequence[base_registry.RecordedBase]) -> None:
    """Every blob that an added data file points to exists, under the table's location or one of `external_bases`.

    A `Restore` is left out as in `_refuse_forged_files`.
    """
    columns = client_fragments.blob_columns(version.proposed)
    if not columns or not version.split.added_files or version.staged.operation == "Restore":
        return
    client_fragments.verify_blob_sidecars(
        version.proposed,
        version.split.added_files,
        columns,
        external_bases=external_bases,
        object_sizes=partial(table_objects.object_sizes, so=version.so),
        sidecar_sizes=partial(table_objects.data_object_sizes, version.staged.location, so=version.so),
    )


def _refuse_added_feature_flags(proposed: lance.LanceDataset, current: lance.LanceDataset | None) -> None:
    """Refuse a commit that sets a feature flag the catalog does not support. A flag the table already has is accepted.

    `_refuse_foreign_file_versions` runs before this one, because its error names the files that set flag 256.
    """
    reader, writer = features.manifest_feature_flags(proposed)
    if current is not None:
        held_reader, held_writer = features.manifest_feature_flags(current)
        reader, writer = reader & ~held_reader, writer & ~held_writer
    reason = features.describe_unsupported_flags(reader, writer)
    if reason is not None:
        raise UnsupportedOperationError(f"commit refused: {reason}")


def _committed_manifest(location: str, so: StorageOptions, version: int) -> bytes:
    """The manifest file of a committed version, for what pylance does not expose of it."""
    fs, base = table_objects.dataset_fs(location, so)
    for name in manifest_names.committed_names(version):
        try:
            with fs.open_input_stream(f"{base.rstrip('/')}/_versions/{name}") as source:
                return bytes(source.read())
        except FileNotFoundError:
            continue
    raise InvalidInputError(f"commit refused: the table's version {version}, which the commit follows or names, has no committed manifest")


def _held_manifest(location: str, so: StorageOptions, version: int) -> _HeldManifest:
    manifest = _committed_manifest(location, so, version)
    message = manifest_bytes.manifest_message(manifest)
    return _HeldManifest(
        next_row_id=manifest_bytes.varint_field(message, manifest_bytes.NEXT_ROW_ID_FIELD) or 0,
        max_fragment_id=manifest_bytes.varint_field(message, manifest_bytes.MAX_FRAGMENT_ID_FIELD),
        index_section=manifest_bytes.index_section(manifest),
    )


def _refuse_malformed_new_fragments(version: _Judged) -> None:
    """Every new fragment names a data file, and an appended one has no overlay or deletion file.

    Lance commits such fragments without an error, and an overlay can leave a table that does not open (pylance 12).
    """
    empty = [metadata.id for metadata in version.split.new if not metadata.files]
    if empty:
        raise InvalidInputError(f"commit refused: fragment(s) {empty[:5]} name no data file")
    if version.staged.operation != "Append" or version.current is None:
        return
    carrying = [metadata.id for metadata in version.split.new if metadata.overlays or metadata.deletion_file is not None]
    if carrying:
        raise InvalidInputError(f"commit refused: appended fragment(s) {carrying[:5]} carry an overlay or a deletion file, which an append never writes")


#: Operations whose files hold only rows the table already had at some version.
_CARRIES_HELD_ROWS = frozenset({"Rewrite", "Restore"})


@contextmanager
def _reading_row_metadata(fragment_ids: set[int]) -> Generator[None]:
    """Refuse the commit when the row ids or row versions it gives its fragments `fragment_ids` do not decode."""
    try:
        yield
    except (OSError, ValueError) as exc:
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError("the object store did not answer reading the commit's rows, so nothing was committed") from exc
        raise InvalidInputError(
            f"commit refused: the stable row ids or row versions of fragment(s) {sorted(fragment_ids)[:5]} cannot be read; leave the row metadata out of a "
            "fragment you describe yourself, and Lance fills it in"
        ) from exc


def _refuse_false_rows(version: _Judged) -> None:
    """No deleted row comes back, and a new row has a new id or the id of a row this commit takes out, as an update does.

    A row keeps the version it was created at, and its last updated one stays or becomes the version this commit makes. This
    compares the fragments and does not trust the operation's name, which the writer chooses: a restore could call itself an
    `Append` and so need only a writer's permission. An `Overwrite` needs more, and may write rows of an older version again.

    It must run after the added files are verified, since it holds a bit for each row they are said to have. A `Restore` is
    compared with the version it names, and a `Rewrite` with the rows it replaces.
    """
    operation, proposed = version.staged.operation, version.proposed
    if operation == "Restore" or not proposed.has_stable_row_ids:
        return
    if operation == "Rewrite":
        with _reading_row_metadata(version.new_ids):
            for _ in row_versions.read(proposed, version.new_ids):
                pass
        return
    if operation == "Overwrite" and version.split.kept:
        # Lance gives every fragment of an `Overwrite` a new id. The rows of one that is kept could share their ids with new rows.
        kept = [metadata.id for metadata, _ in version.split.kept]
        raise InvalidInputError(f"commit refused: an Overwrite replaces every fragment, and this one keeps fragment(s) {kept[:5]}")
    floor = version.held.next_row_id if version.held is not None else 0
    with _reading_row_metadata(version.new_ids):
        moved = row_versions.refuse_false_new_rows(
            proposed, version.new_ids, version=version.staged.version, floor=floor, ceiling=version.staged.next_row_id or 0
        )
    if version.current is None:
        return
    restated = {after.id for before, after in version.split.kept if row_versions.stated(before) != row_versions.stated(after)}
    # Only rows that moved must be looked for in the fragments they came from.
    sources = version.taken_from if len(moved.row_ids) else version.redeleted
    for gone in _rows_gone(version, sources | restated, restated=restated):
        moved.take(gone)
    if operation == "Overwrite":
        moved.refuse_unfound_created_before(version.staged.version)
    else:
        moved.refuse_unfound(floor=floor)


def _rows_gone(version: _Judged, fragment_ids: set[int], *, restated: set[int]) -> Iterator[row_versions.RowVersions]:
    """The rows the commit takes out of the fragments. One it keeps gains no row and, if `restated`, no false version.

    Rows are compared by address, since a row deleted from a fragment by an update is live in another under the same id. A
    fragment that is kept keeps the id of each address, which `_refuse_changed_held_files` has found.
    """
    stated_anew = np.array(sorted(restated), np.uint64)
    kept_fragments = fragment_ids & (version.redeleted | restated)
    for before, after in row_versions.side_by_side(row_versions.read(version.followed, fragment_ids), _read_again(version, kept_fragments)):
        if not row_versions.among(after.addresses, before.addresses).all():
            raise InvalidInputError("commit refused: rows a delete removed come back; restore a version through the restore door")
        kept = row_versions.among(before.addresses, after.addresses)
        if restated:
            was, now = (rows.where(row_versions.among(rows.fragment_ids, stated_anew)) for rows in (before.where(kept), after))
            row_versions.refuse_restated(was, now, version=version.staged.version)
        yield before.where(~kept)


def _read_again(version: _Judged, fragment_ids: set[int]) -> Iterator[row_versions.RowVersions]:
    """The rows the commit leaves in the fragments `fragment_ids`, read beside the deletion files and row metadata it gives them."""
    with _reading_deletion_files(fragment_ids), _reading_row_metadata(fragment_ids):
        yield from row_versions.read(version.proposed, fragment_ids)


#: Operations whose new fragments have ids given out before: by an earlier version, or by a `ReserveFragments`.
_IDS_FROM_THE_PAST = frozenset({"Restore", "Rewrite"})


def _refuse_false_counters(version: _Judged) -> None:
    """The id counters never go down and rise by no more ids than the commit gives out, and a new fragment has a new id.

    The writer sets the counters in its manifest. One set too low would make a later write give two rows, or two
    fragments, the same id. One set too high leaves later writes no ids: fragment ids end at 2^32 - 1.
    """
    staged = version.staged
    # An unset counter means that no fragment id has been given out, so any fragment is beyond it.
    max_fragment_id = -1 if staged.max_fragment_id is None else staged.max_fragment_id
    beyond = sorted(fragment.fragment_id for fragment in version.proposed.get_fragments() if fragment.fragment_id > max_fragment_id)
    if beyond:
        raise InvalidInputError(f"commit refused: fragment(s) {beyond[:5]} have ids beyond the version's max_fragment_id {staged.max_fragment_id}")
    held_rows, held_fragments = (version.held.next_row_id, version.held.max_fragment_id) if version.held is not None else (0, None)
    if (staged.next_row_id or 0) < held_rows:
        raise InvalidInputError(f"commit refused: next_row_id falls from {held_rows} to {staged.next_row_id or 0}; it never falls")
    rows = sum(metadata.physical_rows or 0 for metadata in version.split.new)
    if (staged.next_row_id or 0) - held_rows > rows:
        raise InvalidInputError(f"commit refused: next_row_id rises from {held_rows} to {staged.next_row_id}, and the commit adds {rows} row(s)")
    given_out = held_fragments
    if given_out is None:
        given_out = max((metadata.id for metadata, _ in version.split.kept), default=-1)
    if staged.operation != "ReserveFragments" and max_fragment_id - given_out > len(version.split.new):
        raise InvalidInputError(
            f"commit refused: max_fragment_id rises from {held_fragments} to {max_fragment_id}, and the commit adds {len(version.split.new)} fragment(s)"
        )
    if held_fragments is None:
        return
    if max_fragment_id < held_fragments:
        raise InvalidInputError(f"commit refused: max_fragment_id falls from {held_fragments} to {staged.max_fragment_id}; it never falls")
    if staged.operation in _IDS_FROM_THE_PAST:
        return
    reused = sorted(metadata.id for metadata in version.split.new if metadata.id <= held_fragments)
    if reused:
        raise InvalidInputError(f"commit refused: new fragment(s) {reused[:5]} take ids the table has given out (up to {held_fragments})")


def _fragment_json(fragment: lance.FragmentMetadata, *, without: frozenset[str] = frozenset()) -> str:
    """A fragment's metadata as text, to compare two versions of it.

    Its files' sizes are left out, since Lance fills in one the table did not know with any commit. `_refuse_false_sizes` judges
    the sizes of held files, and this function's callers do not.
    """
    held = {key: value for key, value in fragment.to_json().items() if key not in without}
    if "files" in held:
        held["files"] = [{key: value for key, value in data_file.items() if key != "file_size_bytes"} for data_file in held["files"]]
    return json.dumps(held, sort_keys=True)


def _fragments_by_id(dataset: lance.LanceDataset) -> dict[int, str]:
    return {fragment.fragment_id: _fragment_json(fragment.metadata) for fragment in dataset.get_fragments()}


def _index_uuids(dataset: lance.LanceDataset) -> set[str]:
    """The uuid of every index segment."""
    return {str(segment.uuid) for index in dataset.describe_indices() for segment in index.segments}


def _refuse_changed_data(version: _Judged) -> None:
    """The commit changes no fragment, no column and no schema metadata."""
    before, after = _fragments_by_id(version.followed), _fragments_by_id(version.proposed)
    changed = sorted(fid for fid in before.keys() | after.keys() if before.get(fid) != after.get(fid))
    if changed:
        raise InvalidInputError(f"commit refused: a {version.staged.operation} changes no fragment, and this one changes fragment(s) {changed[:5]}")
    _refuse_a_changed_schema(version, version.followed)


def _refuse_a_changed_schema(version: _Judged, before: lance.LanceDataset) -> None:
    """The columns, their field ids and the schema metadata are those of `before`.

    The ids are compared too: two columns of one type that trade ids trade their values, and Arrow's schema shows none.
    """
    after = version.proposed
    if not after.schema.equals(before.schema, check_metadata=True) or client_fragments.field_shapes(after) != client_fragments.field_shapes(before):
        raise InvalidInputError(f"commit refused: a {version.staged.operation} changes no column and no schema metadata")


def _version_named(version: _Judged, number: int) -> lance.LanceDataset | None:
    """The version `number` of the ref, which a client's transaction names; `None` for one that does not open.

    Only a version before the staged one is opened, since a detached manifest, which has a far higher number, is not one the
    table ever had.

    Raises:
        ServiceUnavailableError: The object store did not answer.
    """
    if not 1 <= number < version.staged.version:
        return None
    try:
        return open_dataset(version.staged.location, version=number, storage_options=version.so.in_clear() or None, session=shared_lance_session())
    except (OSError, ValueError) as exc:
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError(f"the object store did not answer reading the table's version {number}, which the commit names") from exc
        return None


def _refuse_a_restore_of_something_else(version: _Judged) -> None:
    """A `Restore` holds the fragments, the schema and the indices of the version it names.

    Its files are not compared with their footers: they may name a column as it was called when they were written. Its
    indices were judged when that version was committed, and Lance writes their section again byte for byte (pylance 15.0.0).
    """
    operation = version.staged.transaction.operation
    if not isinstance(operation, lance.LanceOperation.Restore):
        raise InvalidInputError("commit refused: the transaction is not the Restore it says it is")
    restored = _version_named(version, operation.version)
    if restored is None:
        raise InvalidInputError(f"commit refused: the Restore names version {operation.version}, which the table does not have")
    before, after = _fragments_by_id(restored), _fragments_by_id(version.proposed)
    changed = sorted(fid for fid in before.keys() | after.keys() if before.get(fid) != after.get(fid))
    if changed:
        raise InvalidInputError(
            f"commit refused: a Restore holds the fragments of the version it names, {operation.version}, and fragment(s) {changed[:5]} are not as it has them"
        )
    _refuse_a_changed_schema(version, restored)
    held = {fragment.fragment_id: fragment.metadata for fragment in restored.get_fragments()}
    _refuse_false_sizes(version, [(held[fragment.fragment_id], fragment.metadata) for fragment in version.proposed.get_fragments()])
    if version.staged.index_section != manifest_bytes.index_section(_committed_manifest(version.staged.location, version.so, operation.version)):
        raise InvalidInputError(f"commit refused: a Restore holds the indices of the version it names, {operation.version}, and this one lists others")


def _refuse_a_reservation_beyond_the_table(version: _Judged) -> None:
    """A `ReserveFragments` changes nothing but `max_fragment_id`, and reserves at most one id for each row of the table.

    A rewrite cannot need more ids than there are rows. Without the limit one commit could use up all fragment ids, which
    end at 2^32 - 1, and leave a table nobody can write to.
    """
    _refuse_changed_data(version)
    if _index_uuids(version.proposed) != _index_uuids(version.followed):
        raise InvalidInputError("commit refused: a ReserveFragments adds or removes no index")
    held = (version.held.max_fragment_id if version.held is not None else None) or 0
    reserved = (version.staged.max_fragment_id or 0) - held
    rows = sum(fragment.metadata.physical_rows or 0 for fragment in version.followed.get_fragments())
    if not 1 <= reserved <= rows:
        raise InvalidInputError(f"commit refused: a ReserveFragments reserves between 1 and the table's {rows} rows of fragment ids, not {reserved}")


def _refuse_a_rewrite_that_changes_rows(version: _Judged) -> None:
    """A `Rewrite` replaces whole fragments with new ones that hold exactly their live rows.

    Lance does not check this: it commits a rewrite that loses rows or writes them twice (pylance 13).
    """
    before, after = _fragments_by_id(version.followed), _fragments_by_id(version.proposed)
    in_place = sorted(fid for fid in before.keys() & after.keys() if before[fid] != after[fid])
    if in_place:
        raise InvalidInputError(f"commit refused: a Rewrite replaces fragments whole, and this one changes fragment(s) {in_place[:5]} in place")
    reused = [metadata.id for metadata in version.split.new if metadata.deletion_file is not None or metadata.overlays]
    if reused:
        raise InvalidInputError(f"commit refused: a Rewrite writes its fragments afresh, and new fragment(s) {reused[:5]} carry a deletion file or an overlay")
    _refuse_a_changed_schema(version, version.followed)
    _refuse_rows_not_carried(version, replaced=before.keys() - after.keys(), written=after.keys() - before.keys(), columns=version.followed.schema.names)
    maintenance.require_compactable(version.followed, version.staged.table_location, version.so)


def _refuse_a_replacement_that_changes_values(version: _Judged) -> None:
    """A `DataReplacement` that says `data_change=False` replaces files and changes no value.

    Lance takes its word: it keeps the replaced columns' indices and the rows' last-updated versions, so an index would
    answer with the old values (`lance_docs/lance/format/table/transaction.md` § DataReplacement). pylance reads a
    transaction that leaves the field out as `True` (15.0.0), as the format does.
    """
    if not _says_it_changes_no_value(version):
        return
    _refuse_a_changed_schema(version, version.followed)
    without_files = frozenset({"files"})
    beyond = sorted(
        after.id for before, after in version.split.kept if _fragment_json(before, without=without_files) != _fragment_json(after, without=without_files)
    )
    if beyond or version.split.new or len(version.split.kept) != len(version.followed.get_fragments()):
        raise InvalidInputError(
            f"commit refused: a DataReplacement with data_change=False replaces data files alone, and this one changes the table's fragments {beyond[:5]}"
        )
    replaced: set[int] = set()
    field_ids: set[int] = set()
    for before, after in version.split.kept:
        if moved := _fields_by_file(before) ^ _fields_by_file(after):
            replaced.add(after.id)
            field_ids |= {field_id for _, field_id in moved}
    shapes = client_fragments.field_shapes(version.followed)
    touched = {shapes[field_id].path.partition(".")[0] for field_id in field_ids if field_id in shapes}
    columns = [name for name in version.followed.schema.names if name in touched]
    _refuse_rows_not_carried(version, replaced=replaced, written=replaced, columns=columns)


def _says_it_changes_no_value(version: _Judged) -> bool:
    operation = version.staged.transaction.operation
    return isinstance(operation, lance.LanceOperation.DataReplacement) and not operation.data_change


def _fields_by_file(fragment: lance.FragmentMetadata) -> set[tuple[str, int]]:
    """Which data file holds which field."""
    return {(data_file.path, field_id) for data_file in fragment.files for field_id in data_file.fields}


def _refuse_rows_not_carried(version: _Judged, *, replaced: set[int], written: set[int], columns: list[str]) -> None:
    """The `written` fragments hold the live rows of the `replaced` ones with the same values in `columns`. Reads all of both.

    A `Rewrite` keeps both versions of each row too. Only a refused commit is read again, to say what is wrong with it.
    """
    stable, rewrites = version.proposed.has_stable_row_ids, version.staged.operation == "Rewrite"
    operation = version.staged.operation if rewrites else "DataReplacement with data_change=False"

    def rows(names: list[str]) -> row_digests.Comparison:
        return row_digests.compared(
            row_digests.Rows(dataset=version.followed, fragment_ids=replaced, columns=names),
            row_digests.Rows(dataset=version.proposed, fragment_ids=written, columns=names),
        )

    versions = [row_versions.CREATED, row_versions.LAST_UPDATED] if stable and rewrites else []
    found = rows([*columns, *versions])
    if found.same:
        return
    if found.before != found.after or (stable and not rows([]).same):
        raise InvalidInputError(
            f"commit refused: a {operation} carries exactly the live rows of the fragments it replaces; they hold {found.before} row(s) and the "
            f"fragments it writes {found.after}{', not all of them the same' if found.before == found.after else ''}"
        )
    if versions and rows(columns).same:
        raise InvalidInputError(
            f"commit refused: a {operation} keeps the versions each row was created and last updated at, and this one states others; leave the row version "
            "metadata out of a fragment you describe yourself, and Lance fills it in"
        )
    raise InvalidInputError(f"commit refused: a {operation} keeps the values of every row it carries, and this one changes some of its {found.after} row(s)")


#: The extra rule of an operation, applied once the added files are known to be sound.
_OPERATION_RULES: Final[frozendict[str, Callable[[_Judged], None]]] = frozendict(
    {
        "ReserveFragments": _refuse_a_reservation_beyond_the_table,
        "CreateIndex": _refuse_changed_data,
        "Rewrite": _refuse_a_rewrite_that_changes_rows,
        "DataReplacement": _refuse_a_replacement_that_changes_values,
        "Restore": _refuse_a_restore_of_something_else,
    }
)


def _refuse_beyond_the_operation(version: _Judged) -> None:
    if (rule := _OPERATION_RULES.get(version.staged.operation)) is not None:
        rule(version)


class _AddedIndex(BaseModel):
    """One index segment that a version adds."""

    uuid: str
    name: str
    base_id: int | None = None
    fragment_ids: set[int]
    of_vectors: bool


def _added_indices(version: _Judged) -> list[_AddedIndex]:
    held = _index_uuids(version.current) if version.current is not None else set()
    return [
        _AddedIndex(
            uuid=str(segment.uuid),
            name=str(index.name),
            base_id=segment.base_id,
            fragment_ids=set(segment.fragment_ids),
            of_vectors=index.type_url.endswith(".VectorIndexDetails"),
        )
        for index in version.proposed.describe_indices()
        for segment in index.segments
        if str(segment.uuid) not in held
    ]


def _declared_index_files(version: _Judged) -> dict[str, dict[str, int]]:
    """The files that each added index says it has: uuid to file name to size."""
    transaction = version.proposed.read_transaction(version.staged.detached_id)
    new_indices = getattr(transaction.operation, "new_indices", None) if transaction is not None else None
    return {index.uuid: {file.path: file.size_bytes for file in index.files or []} for index in new_indices or []}


def _refuse_changed_held_indices(version: _Judged) -> None:
    """The segments the table holds are described as they were. `_refuse_a_restore_of_something_else` compares a Restore's."""
    if version.held is None or version.staged.operation == "Restore" or version.staged.index_section in (None, version.held.index_section):
        return
    held_indices.refuse_changed(
        held_indices.HeldIndices(
            before=manifest_bytes.index_entries(version.held.index_section or b""),
            after=manifest_bytes.index_entries(version.staged.index_section),
            followed=version.followed,
            proposed=version.proposed,
            new=version.new_ids,
            taken_from=version.taken_from,
            values_compared=version.staged.operation == "Rewrite",
            next_row_id=version.held.next_row_id,
        ),
        files_of=lambda entry: _index_directory(version, entry.uuid, base_id=entry.base_id),
    )


def _refuse_stale_indices(version: _Judged) -> None:
    """No index covers a fragment where the commit writes the index's column anew.

    A `Restore` brings back the files with the indices of its version, and a commit that says it changes no value has had its
    values compared.
    """
    if version.staged.operation == "Restore" or _says_it_changes_no_value(version):
        return
    rewritten = {after.id: {field_id for _, field_id in _fields_by_file(after) - _fields_by_file(before)} for before, after in version.split.kept}
    if any(rewritten.values()):
        held_indices.refuse_stale(version.proposed, rewritten)


def _index_directory(version: _Judged, uuid: str, *, base_id: int | None = None) -> dict[str, int]:
    """The files in the store under `_indices/<uuid>/`, by name, with their sizes: the ref's own, or those of a base."""
    location = version.staged.location if base_id is None else version.followed.base_paths()[base_id].path
    fs, base = table_objects.dataset_fs(location, version.so)
    selector = pafs.FileSelector(f"{base.rstrip('/')}/_indices/{uuid}", allow_not_found=True)
    return {info.path.rsplit("/", 1)[-1]: info.size or 0 for info in fs.get_file_info(selector) if info.is_file}


def _refuse_a_mem_wal(version: _Judged) -> None:
    """Refuse a MemWAL. It is an index without files, so the later index rules would refuse it with a misleading error."""
    if version.proposed.mem_wal_index_details() is not None:
        raise UnsupportedOperationError(f"commit refused: {formats.MEM_WAL_NOT_SERVED}")


def _refuse_overlapping_segments(version: _Judged) -> None:
    """No two segments of an index that the version adds to cover the same fragment.

    This must run before any rule that reads index statistics: on such an index, that read makes Lance write a migration
    to the table, unless `LANCE_AUTO_MIGRATION` is `false`. A `Restore` adds to no index
    (`_refuse_a_restore_of_something_else`).
    """
    if version.staged.operation == "Restore":
        return
    held = _index_uuids(version.current) if version.current is not None else set()
    if (overlap := overlapping_segments(version.proposed.describe_indices(), judged=held)) is not None:
        raise InvalidInputError(f"commit refused: {overlap.describe()}")


def _refuse_an_index_outside_its_directory(version: _Judged) -> None:
    """Every added index is in the table's own `_indices/<uuid>/`, has the files it needs there, and opens.

    Lance commits an index without its files, and every query that uses it then fails (pylance 13). A `Restore` adds no index
    (`_refuse_a_restore_of_something_else`).
    """
    if version.staged.operation == "Restore" or not (added := _added_indices(version)):
        return
    declared = _declared_index_files(version)
    fragments = {fragment.fragment_id for fragment in version.proposed.get_fragments()}
    for index in added:
        _refuse_an_index_read_through_a_base(index)
        if not index.fragment_ids <= fragments:
            _refuse_an_index_over_unknown_fragments(version, index, unheld=index.fragment_ids - fragments)
        _refuse_an_index_without_its_files(index, declared=declared.get(index.uuid, {}), present=_index_directory(version, index.uuid))
        _refuse_an_index_that_does_not_open(version.proposed, index)


def _refuse_an_index_read_through_a_base(index: _AddedIndex) -> None:
    if index.base_id is not None:
        raise InvalidInputError(
            f"commit refused: index {index.name!r} is read through base {index.base_id}; an index lives under the table's own _indices/{index.uuid}/"
        )


def _refuse_an_index_over_unknown_fragments(version: _Judged, index: _AddedIndex, *, unheld: set[int]) -> None:
    """A fragment the index covers and the version does not hold is one the table is known to have held.

    Lance leaves a fragment in the bitmap when every row of it is deleted (`lance_docs/lance/format/index/index.md`
    § Handling deleted and invalidated rows). It is known from the version the transaction read, for a build that a delete
    overtook, or from a segment of the same index, for a merge. The highest id given out settles nothing: a compaction
    reserves ids no fragment has yet, and an index claiming one would hide the rows of the fragment that takes it.
    """
    if version.current is not None:
        unheld -= {
            fragment_id
            for held in version.current.describe_indices()
            if str(held.name) == index.name
            for segment in held.segments
            for fragment_id in segment.fragment_ids
        }
    if unheld and (read := _version_named(version, version.staged.transaction.read_version)) is not None:
        unheld -= {fragment.fragment_id for fragment in read.get_fragments()}
    if unheld:
        raise InvalidInputError(f"commit refused: index {index.name!r} covers fragment(s) {sorted(unheld)[:5]}, which the table is not known to have held")


def _refuse_an_index_without_its_files(index: _AddedIndex, *, declared: dict[str, int], present: dict[str, int]) -> None:
    """An index has the files it names, and one that names none is a vector index that covers no fragment.

    Lance writes a vector index so while there are too few vectors to train it on, and queries scan the rows instead. It
    writes files for every other kind, and `optimize_indices` fails on one without them (pylance 15.0.0).
    """
    if index.of_vectors and not (declared or index.fragment_ids):
        return
    missing = sorted(path for path, size in declared.items() if present.get(path) != size)
    if missing or not present:
        raise InvalidInputError(
            f"commit refused: _indices/{index.uuid}/ does not hold index {index.name!r}'s file(s) {missing[:5] or '(none present)'} at their sizes"
        )


def _refuse_an_index_that_does_not_open(proposed: lance.LanceDataset, index: _AddedIndex) -> None:
    """The index opens when its statistics are read.

    Lance's own words are left out of the refusal, since they can hold the store's address.
    """
    try:
        proposed.stats.index_stats(index.name)
    except OSError as exc:
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError(f"the object store did not answer opening index {index.name!r}, so nothing was committed") from exc
        raise InvalidInputError(f"commit refused: index {index.name!r} does not open; its files are not an index Lance can read, so build it again") from exc


class Verdict(BaseModel):
    """What `judge` found out about a version it accepted."""

    #: Whether it adds rows the table did not have before. A compaction or a restore does not.
    adds_data: bool
    #: The files it adds, as they were before they were judged, so that a file replaced since then can be found out.
    files: CommittedFiles


def judge(
    staged: StagedVersion,
    so: StorageOptions,
    *,
    base_judge: BaseJudge,
    external_bases: Sequence[base_registry.RecordedBase],
    contract: contracts.Contract | None,
) -> Verdict:
    """Check a staged version against the version it follows, by the rules the catalog's own writes keep.

    The client wrote the manifest itself, so nothing in it is trusted. Only what the version adds or changes is checked.

    Args:
        staged: The version from `stage`.
        so: Storage options that can read the table.
        base_judge: Decides which base paths the table may have.
        external_bases: The bases outside the table where its blobs may be.
        contract: The table's data contract, if it has one.

    Raises:
        InvalidInputError: The version breaks a rule.
        InvalidTableStateError: The version breaks the table's data contract.
        UnsupportedOperationError: The version needs a Lance feature the catalog does not support.
    """
    proposed = _open(staged, so)
    current = (
        None
        if staged.creates
        else open_dataset(staged.location, version=staged.version - 1, storage_options=so.in_clear() or None, session=shared_lance_session())
    )
    _refuse_changed_invariants(proposed, current)
    _refuse_changed_schema_governance(proposed, current, operation=staged.operation)
    contracts.require_kept(contract, current.schema if current is not None else None, proposed.schema, door="version/create")
    encoding.require_no_new_invalid_encoding(current, proposed)
    _refuse_config(proposed, current)
    held = None if current is None else _held_manifest(staged.location, so, staged.version - 1)
    version = _Judged(staged=staged, so=so, proposed=proposed, current=current, split=_split(proposed, current), held=held)
    files = committed_files.added(
        current,
        proposed,
        table_location=staged.table_location,
        branch=staged.branch,
        so=so,
        transaction=staged.transaction,
    )
    _refuse_bases(version, base_judge)
    _refuse_foreign_file_versions(version)
    _refuse_added_feature_flags(proposed, current)
    _refuse_malformed_new_fragments(version)
    _refuse_false_counters(version)
    _refuse_changed_held_files(version)
    _refuse_forged_files(version)
    _refuse_a_false_count_of_deleted_rows(version)
    _refuse_false_rows(version)
    _refuse_unverified_blobs(version, external_bases)
    if staged.operation != "Rewrite":
        # The rule of a Rewrite finds the rows it writes to be those it replaces, so they repeat no key.
        primary_keys.refuse_repeats_in_version(proposed, current, door="version/create")
    _refuse_beyond_the_operation(version)
    _refuse_a_mem_wal(version)
    _refuse_changed_held_indices(version)
    _refuse_stale_indices(version)
    _refuse_overlapping_segments(version)
    _refuse_an_index_outside_its_directory(version)
    return Verdict(adds_data=version.adds_data, files=files)


#: The operation each staged Lance operation is announced as. pylance commits `merge_insert` as an `Update` and
#: `add_columns` as a `Merge`.
LINEAGE_OPERATION: Final[frozendict[str, str]] = frozendict(
    {
        "Append": lineage_emit.INSERT,
        "Delete": lineage_emit.DELETE,
        "Update": lineage_emit.UPDATE,
        "DataReplacement": lineage_emit.UPDATE,
        "DataOverlay": lineage_emit.UPDATE,
        "Merge": lineage_emit.ADD_COLUMNS,
        "Project": lineage_emit.DROP_COLUMNS,
        "CreateIndex": lineage_emit.CREATE_INDEX,
        "UpdateConfig": lineage_emit.UPDATE_SCHEMA_METADATA,
        "Restore": lineage_emit.RESTORE_TABLE,
        "Rewrite": lineage_emit.COMPACT_TABLE,
        "ReserveFragments": lineage_emit.COMPACT_TABLE,
        "Overwrite": lineage_emit.OVERWRITE_TABLE,
    }
)


def staged_field_labels(staged: StagedVersion, so: StorageOptions) -> dict[str, dict[str, str]]:
    """The `rask.*` metadata of the staged version's fields, by the field's dotted path. Call it before `discard`."""
    return provenance_guard.field_labels(_open(staged, so).schema)


def lineage_operation(staged: StagedVersion) -> str:
    """The operation the version is announced as. A table's first version is its create, whatever the client called it."""
    return lineage_emit.CREATE_TABLE if staged.creates else LINEAGE_OPERATION[staged.operation]


def _counted_as(operation: str, *, creates: bool) -> str:
    """The operation an attempt is counted under. A lost race is counted before `operation` is judged, so it may be any text."""
    return lineage_emit.CREATE_TABLE if creates else LINEAGE_OPERATION.get(operation, commit_attempts.OTHER)


def _discard(location: str, so: StorageOptions, *ids: int) -> None:
    for planted in ids:
        table_objects.discard_detached_manifest(location, so, planted)


def discard(staged: StagedVersion, so: StorageOptions) -> None:
    """Delete the copy that `stage` made to be judged."""
    _discard(staged.location, so, staged.detached_id)


def refuse(staged: StagedVersion, so: StorageOptions) -> None:
    """Delete the copy that `stage` made to be finalized. The client's own staged manifest stays."""
    _discard(staged.location, so, staged.finalize_id)


def finalize(
    table: table_claims.DoorTable,
    staged: StagedVersion,
    request: CreateTableVersionRequest,
    *,
    so: StorageOptions,
    writer: commit_turns.Writer | None,
    kept: bool,
) -> CreateTableVersionResponse:
    """Make a judged version the table's next one. The store lets one of two racing commits win; the other gets a 409.

    Wait for the ref's commit turn before this call, and do not answer 409 while another commit holds the turn: when
    pylance gets a 409 and then finds no such version, it reports the commit's outcome as unknown.

    On failure the copy to finalize is deleted, and the client's own staged manifest stays.

    The bytes must stay exactly as the client staged them. A client that lost the answer compares the transaction in the
    version with its own to find out whether its commit went through.

    Args:
        table: The table, resolved for this request.
        staged: The version from `stage`, accepted by `judge`.
        request: The client's request.
        so: Storage options that can write the table's `_versions/`.
        writer: The result of `writer_turn`, which gets the next turn if this commit loses.
        kept: Whether a turn was already kept for `writer`.
    """
    path = f"{table_objects.object_store_path(staged.location.rstrip('/'))}/_versions/{manifest_names.detached_name(staged.finalize_id)}"
    judged = request.model_copy(update={"manifest_path": path})
    try:
        table.file_pending_commit()
        response = CreateTableVersionResponse.model_validate(table.finalize_staged_version(judged, writer=writer, kept=kept))
    except BaseException:
        refuse(staged, so)
        raise
    _count(staged, Ending.LANDED)
    _delete_staged(staged, so)
    return response


def settle_failure(table: table_claims.DoorTable, staged: StagedVersion, so: StorageOptions, *, failure: Exception) -> None:
    """Delete the author recorded for a commit whose finalize failed, and count the commit if it landed or lost the race.

    The commit went through when the table has exactly the judged manifest at that version: only its answer was lost, or the
    store answered a conflict for a put it had already taken. The record stays then. The digest is compared because another
    writer can read the transaction's uuid and use it. When the store or the database fails, the record stays, with a
    warning in the log, and nothing is counted.
    """
    try:
        landed = commits.committed_manifest_digest(staged.location, so, staged.version) == staged.manifest_digest
        if not landed:
            table.forget_author(staged.transaction.uuid, version=staged.version)
    except (OSError, LanceNamespaceError) as exc:
        log.warning(
            "commit_author_unforgotten",
            extra={"table": table.segments, "transaction": staged.transaction.uuid, "version": staged.version, "error": str(exc)[:300]},
        )
        return
    if landed:
        _count(staged, Ending.LANDED)
    elif isinstance(failure, ConcurrentModificationError) and not isinstance(failure, (table_claims.TableChangedError, TransactionRolledBackError)):
        _count(staged, Ending.LOST)


def _count(staged: StagedVersion, ending: Ending) -> None:
    commit_attempts.record(WrittenBy.CLIENT, _counted_as(staged.operation, creates=staged.creates), ending)


def _delete_staged(staged: StagedVersion, so: StorageOptions) -> None:
    """Delete the writer's staged manifest."""
    table_objects.delete_table_object(staged.location, so, f"_versions/{staged.staged_uri.rsplit('/', 1)[-1]}")
