"""`CreateTableVersion`: judges the manifest a client staged for its commit, then makes it the table's next version.

The client has already written its files and a staged manifest, `_versions/<n>.manifest-<uuid>`. A refusal changes nothing
of the table.

pylance cannot open a staged manifest, but it opens a detached one, `_versions/d<id>.manifest`, which never becomes the
latest version. So `stage` writes the manifest there with its `version` field set to `<id>`, because Lance refuses a
manifest that states another version than the one asked for. Judge that copy, then delete it with `discard`.
"""

import json
import logging
from collections.abc import Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING, Final

import lance
import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.fs as pafs
from lance.fragment import DataFile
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
from catalog.core.vending import labelled_fields
from catalog.services import client_fragments, commit_rows, commit_turns, committed_files, contracts, maintenance, row_digests, table_claims
from catalog.services.tables import commits, versions
from lakehouse.lancekit import features, manifest_names
from lakehouse.lancekit.auto_cleanup import AUTO_CLEANUP_PREFIX
from lakehouse.lancekit.branch_layout import BRANCH_CONTAINER
from lakehouse.lancekit.features import CREATE_FORMAT, table_file_format
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.naming import PLATFORM_PREFIX, is_canonical_uuid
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
    #: The transaction's uuid, under which the commit's author is recorded.
    transaction_uuid: str = ""
    #: The `commit_rows.manifest_digest` of the finalize copy.
    manifest_digest: str = ""
    #: The version the transaction was planned on.
    read_version: int = 0
    #: `None` when the manifest states none.
    max_fragment_id: int | None = None
    #: `None` when the manifest states none.
    next_row_id: int | None = None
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
    detached_id, finalize_id = manifest_bytes.detached_id(), manifest_bytes.detached_id()
    _plant_or_discard(location, so, {detached_id: manifest_bytes.with_manifest_version(manifest, detached_id), finalize_id: manifest})
    transaction = _planted_transaction_or_discard(location, so, detached_id=detached_id, finalize_id=finalize_id)
    operation = type(transaction.operation).__name__
    if operation == lance.LanceOperation.BaseOperation.__name__:
        operation = _unmodelled_operation(manifest) or operation
    # Checked only now, because the error names the transaction, which had to be read first.
    if request.version <= latest:
        _discard(location, so, detached_id, finalize_id)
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
        transaction_uuid=transaction.uuid,
        manifest_digest=commit_rows.manifest_digest(manifest),
        read_version=transaction.read_version,
        max_fragment_id=manifest_bytes.varint_field(manifest_bytes.manifest_message(manifest), manifest_bytes.MAX_FRAGMENT_ID_FIELD),
        next_row_id=manifest_bytes.varint_field(manifest_bytes.manifest_message(manifest), manifest_bytes.NEXT_ROW_ID_FIELD),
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
        # The client wrote the manifest, so one that Lance cannot open is the client's error.
        raise InvalidInputError(f"commit refused: the staged manifest cannot be opened: {exc}") from exc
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
    #: The data files it adds, to new fragments and to those it keeps, each with its fragment.
    added_files: list[tuple[InstanceOf[lance.FragmentMetadata], InstanceOf[DataFile]]]


def _split(proposed: lance.LanceDataset, current: lance.LanceDataset | None) -> _Fragments:
    """The fragments and data files that `proposed` adds.

    Raises:
        InvalidInputError: A new fragment names a data file the table already has, which would bring back deleted rows.
    """
    held_paths = {data_file.path for fragment in current.get_fragments() for data_file in fragment.metadata.files} if current is not None else set()
    new, carried = primary_keys.fragments_since(proposed, current)
    for fragment in new:
        resurrected = [data_file.path for data_file in fragment.metadata.files if data_file.path in held_paths]
        if resurrected:
            raise InvalidInputError(f"commit refused: new fragment {fragment.fragment_id} names data file(s) the table already holds: {resurrected[:5]}")
    added = [(fragment.metadata, data_file) for fragment in [*new, *carried] for data_file in fragment.metadata.files if data_file.path not in held_paths]
    return _Fragments(new=[fragment.metadata for fragment in new], added_files=added)


class _HeldCounters(BaseModel):
    """The id counters of the version that a commit follows."""

    #: The first stable row id not yet given out.
    next_row_id: int
    #: `None` when no fragment id has been given out.
    max_fragment_id: int | None


class _Judged(BaseModel):
    """What the rules of `judge` read: a staged version and the version it follows."""

    staged: StagedVersion
    so: StorageOptions
    proposed: InstanceOf[lance.LanceDataset]
    #: The version it follows. `None` for the table's first version.
    current: InstanceOf[lance.LanceDataset] | None
    split: _Fragments
    #: The counters of `current`.
    held: _HeldCounters | None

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


def _refuse_bases(version: _Judged, judge: BaseJudge) -> None:
    """The table's bases are unchanged and permitted, and every added data file is under the table's own location."""
    refs = features.manifest_base_path_refs(version.proposed)
    if version.current is not None and sorted(ref.model_dump_json() for ref in refs) != sorted(
        ref.model_dump_json() for ref in features.manifest_base_path_refs(version.current)
    ):
        raise InvalidInputError("commit refused: a commit may not add, remove or repoint the table's bases")
    require_sanctioned_bases(version.staged.table_location, refs, judge=judge)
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


def _refuse_forged_files(version: _Judged) -> None:
    """Every added data file is named once, exists with its declared size, and has a footer that agrees with its fragment."""
    added = version.split.added_files
    if not added:
        return
    for index, (_, data_file) in enumerate(added):
        client_fragments.refuse_a_malformed_data_file(index, data_file)
    paths = [data_file.path for _, data_file in added]
    if len(set(paths)) < len(paths):
        raise InvalidInputError("commit refused: one data file is named twice; every field id it carries would be minted again")
    owners = {id(metadata): metadata for metadata, _ in added}
    location, so = version.staged.location, version.so
    table_objects.verify_fragment_data_files(
        location, so, [{"files": [{"path": data_file.path, "file_size_bytes": data_file.file_size_bytes}]} for _, data_file in added]
    )
    client_fragments.verify_against_footers(location, so, list(owners.values()), table=version.proposed)


def _refuse_unverified_blobs(version: _Judged, external_bases: Sequence[base_registry.RecordedBase]) -> None:
    """Every blob that an added data file points to exists, under the table's location or one of `external_bases`."""
    columns = client_fragments.blob_columns(version.proposed)
    if not columns or not version.split.added_files:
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


def _held_counters(location: str, so: StorageOptions, version: int) -> _HeldCounters:
    """The id counters of a committed version, read from its manifest because pylance does not expose them."""
    fs, base = table_objects.dataset_fs(location, so)
    for name in manifest_names.committed_names(version):
        try:
            with fs.open_input_stream(f"{base.rstrip('/')}/_versions/{name}") as source:
                message = manifest_bytes.manifest_message(source.read())
        except FileNotFoundError:
            continue
        return _HeldCounters(
            next_row_id=manifest_bytes.varint_field(message, manifest_bytes.NEXT_ROW_ID_FIELD) or 0,
            max_fragment_id=manifest_bytes.varint_field(message, manifest_bytes.MAX_FRAGMENT_ID_FIELD),
        )
    raise InvalidInputError(f"the version this commit follows, {version}, has no committed manifest")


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

#: Operations that may bring rows back or reuse their ids. They need more than a writer's permission.
_REWRITING_OPERATIONS = frozenset({"Restore", "Rewrite", "Overwrite"})


def _row_ids(dataset: lance.LanceDataset, fragment_ids: set[int]) -> npt.NDArray[np.uint64]:
    """The stable row ids of the live rows in the fragments `fragment_ids`, sorted.

    They stay in an array, at 8 bytes a row, because a commit may hold any number of rows.
    """
    fragments = [fragment for fragment in dataset.get_fragments() if fragment.fragment_id in fragment_ids]
    if not fragments:
        return np.empty(0, np.uint64)
    batches = dataset.scanner(columns=[], with_row_id=True, fragments=fragments).to_batches()
    ids = np.concatenate([np.empty(0, np.uint64), *(batch.column("_rowid").to_numpy(zero_copy_only=False).astype(np.uint64) for batch in batches)])
    ids.sort()
    return ids


def _among[T: np.generic](values: npt.NDArray[T], held: npt.NDArray[T]) -> npt.NDArray[np.bool_]:
    """For each of `values`, whether `held` contains it. `held` must be sorted."""
    at = np.searchsorted(held, values)
    found = at < len(held)
    found[found] = held[at[found]] == values[found]
    return found


def _not_matched[T: np.generic](rows: npt.NDArray[T], others: npt.NDArray[T]) -> npt.NDArray[T]:
    """The values `rows` holds more often than `others`, sorted, each repeated by the difference."""
    values, counts = np.unique(rows, return_counts=True)
    theirs, their_counts = np.unique(others, return_counts=True)
    shared = _among(values, theirs)
    counts[shared] -= np.minimum(counts[shared], their_counts[np.searchsorted(theirs, values[shared])])
    return np.repeat(values, counts)


def _refuse_rows_coming_back(version: _Judged) -> None:
    """No deleted row comes back, and a new row has a new id or the id of a row this commit deleted, as an update does.

    This compares the fragments and does not trust the operation's name, which the writer chooses: a restore could call
    itself an `Append` and so need only a writer's permission.
    """
    current, proposed, held_counters = version.current, version.proposed, version.held
    if current is None or held_counters is None or not proposed.has_stable_row_ids or version.staged.operation in _REWRITING_OPERATIONS:
        return
    held = {fragment.fragment_id: fragment.metadata for fragment in current.get_fragments()}
    kept = {fragment.fragment_id: fragment.metadata for fragment in proposed.get_fragments() if fragment.fragment_id in held}
    touched = {fid for fid, metadata in kept.items() if str(metadata.deletion_file) != str(held[fid].deletion_file)}
    before = _row_ids(current, touched | (set(held) - set(kept)))
    after = _row_ids(proposed, touched)
    if not _among(after, before).all():
        raise InvalidInputError("commit refused: rows a delete removed come back; restore a version through the restore door")
    added = _row_ids(proposed, {metadata.id for metadata in version.split.new})
    if (added[1:] == added[:-1]).any():
        raise InvalidInputError("commit refused: two new rows carry one stable row id")
    floor = held_counters.next_row_id
    given_out = added[added < floor]
    if not _among(given_out, before[~_among(before, after)]).all():
        raise InvalidInputError(f"commit refused: new rows reuse stable row ids below the table's next row id {floor} that this commit did not delete")
    ceiling = version.staged.next_row_id or 0
    if (added >= ceiling).any():
        raise InvalidInputError(
            f"commit refused: new rows carry stable row ids at or past the version's next_row_id {ceiling}, which a later write would give out again"
        )


#: Operations whose new fragments have ids given out before: by an earlier version, or by a `ReserveFragments`.
_IDS_FROM_THE_PAST = frozenset({"Restore", "Rewrite"})


def _refuse_counters_that_fall(version: _Judged) -> None:
    """The id counters never go down, every fragment id is within `max_fragment_id`, and a new fragment has a new id.

    The writer sets the counters in its manifest. One set too low would make a later write give two rows, or two
    fragments, the same id.
    """
    staged = version.staged
    # An unset counter means that no fragment id has been given out, so any fragment is beyond it.
    max_fragment_id = -1 if staged.max_fragment_id is None else staged.max_fragment_id
    beyond = sorted(fragment.fragment_id for fragment in version.proposed.get_fragments() if fragment.fragment_id > max_fragment_id)
    if beyond:
        raise InvalidInputError(f"commit refused: fragment(s) {beyond[:5]} have ids beyond the version's max_fragment_id {staged.max_fragment_id}")
    if version.held is None:
        return
    held_rows, held_fragments = version.held.next_row_id, version.held.max_fragment_id
    if (staged.next_row_id or 0) < held_rows:
        raise InvalidInputError(f"commit refused: next_row_id falls from {held_rows} to {staged.next_row_id or 0}; it never falls")
    if held_fragments is None:
        return
    if max_fragment_id < held_fragments:
        raise InvalidInputError(f"commit refused: max_fragment_id falls from {held_fragments} to {staged.max_fragment_id}; it never falls")
    if staged.operation in _IDS_FROM_THE_PAST:
        return
    reused = sorted(metadata.id for metadata in version.split.new if metadata.id <= held_fragments)
    if reused:
        raise InvalidInputError(f"commit refused: new fragment(s) {reused[:5]} take ids the table has given out (up to {held_fragments})")


def _fragment_json(fragment: lance.FragmentMetadata) -> str:
    """All of a fragment's metadata as text, to compare two versions of it."""
    return json.dumps(fragment.to_json(), sort_keys=True)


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
    if not version.proposed.schema.equals(version.followed.schema, check_metadata=True):
        raise InvalidInputError(f"commit refused: a {version.staged.operation} changes no column and no schema metadata")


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
    _refuse_rows_not_carried(version, replaced=before.keys() - after.keys(), written=after.keys() - before.keys())
    maintenance.require_compactable(version.followed, version.staged.table_location, version.so)


def _refuse_rows_not_carried(version: _Judged, *, replaced: set[int], written: set[int]) -> None:
    """The `written` fragments hold the live rows of the `replaced` ones with the same values. Reads all of both.

    Rows are matched by their stable row ids. In a table without them, both sides must hold the same rows equally often.
    """
    columns = version.followed.schema.names
    before = row_digests.of_fragments(version.followed, replaced, columns)
    after = row_digests.of_fragments(version.proposed, written, columns)
    if not version.proposed.has_stable_row_ids:
        lost, extra = _not_matched(before.digests, after.digests), _not_matched(after.digests, before.digests)
        if len(lost) or len(extra):
            raise InvalidInputError(
                f"commit refused: a Rewrite carries exactly the live rows of the fragments it replaces, with their values; "
                f"it loses {len(lost)} and writes {len(extra)} that none of them held"
            )
        return
    if not np.array_equal(before.row_ids, after.row_ids):
        lost, extra = _not_matched(before.row_ids, after.row_ids), _not_matched(after.row_ids, before.row_ids)
        raise InvalidInputError(
            f"commit refused: a Rewrite carries exactly the live rows of the fragments it replaces; it loses {len(lost)} "
            f"(stable row ids {lost[:5].tolist()}) and adds or repeats {len(extra)} (stable row ids {extra[:5].tolist()})"
        )
    changed = before.row_ids[before.digests != after.digests]
    if len(changed):
        raise InvalidInputError(
            f"commit refused: a Rewrite keeps the values of every row it carries; it changes {len(changed)} (stable row ids {changed[:5].tolist()})"
        )


#: The extra rule of an operation, applied once the added files are known to be sound.
_OPERATION_RULES: Final[frozendict[str, Callable[[_Judged], None]]] = frozendict(
    {
        "ReserveFragments": _refuse_a_reservation_beyond_the_table,
        "CreateIndex": _refuse_changed_data,
        "Rewrite": _refuse_a_rewrite_that_changes_rows,
    }
)


def _refuse_beyond_the_operation(version: _Judged) -> None:
    rule = _OPERATION_RULES.get(version.staged.operation)
    if version.current is None or rule is None:
        return
    rule(version)


class _AddedIndex(BaseModel):
    """One index segment that a version adds."""

    uuid: str
    name: str
    type: str = ""
    base_id: int | None = None
    fragment_ids: set[int]


#: Index types on which pylance's `index_stats` panics.
_INDEX_TYPES_WITHOUT_STATS = frozenset({"json"})


def _added_indices(version: _Judged) -> list[_AddedIndex]:
    held = _index_uuids(version.current) if version.current is not None else set()
    return [
        _AddedIndex(
            uuid=str(segment.uuid),
            name=str(index.name),
            type=str(index.index_type or ""),
            base_id=segment.base_id,
            fragment_ids=set(segment.fragment_ids),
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


def _index_directory(version: _Judged, uuid: str) -> dict[str, int]:
    """The files in the store under `_indices/<uuid>/`, by name, with their sizes."""
    fs, base = table_objects.dataset_fs(version.staged.location, version.so)
    selector = pafs.FileSelector(f"{base.rstrip('/')}/_indices/{uuid}", allow_not_found=True)
    return {info.path.rsplit("/", 1)[-1]: info.size or 0 for info in fs.get_file_info(selector) if info.is_file}


def _refuse_a_mem_wal(version: _Judged) -> None:
    """Refuse a MemWAL. It is an index without files, so the later index rules would refuse it with a misleading error."""
    if version.proposed.mem_wal_index_details() is not None:
        raise UnsupportedOperationError(f"commit refused: {formats.MEM_WAL_NOT_SERVED}")


def _refuse_overlapping_segments(version: _Judged) -> None:
    """No two segments of an index that the version adds to cover the same fragment.

    This must run before any rule that reads index statistics: on such an index, that read makes Lance write a migration
    to the table, unless `LANCE_AUTO_MIGRATION` is `false`.
    """
    held = _index_uuids(version.current) if version.current is not None else set()
    if (overlap := overlapping_segments(version.proposed.describe_indices(), judged=held)) is not None:
        raise InvalidInputError(f"commit refused: {overlap.describe()}")


def _refuse_an_index_outside_its_directory(version: _Judged) -> None:
    """Every added index is in the table's own `_indices/<uuid>/`, has its files there, and opens.

    Lance commits an index without its files, and every query that uses it then fails (pylance 13).
    """
    added = _added_indices(version)
    if not added:
        return
    declared = _declared_index_files(version)
    fragments = {fragment.fragment_id for fragment in version.proposed.get_fragments()}
    for index in added:
        _refuse_an_index_read_elsewhere(index, fragments=fragments)
        _refuse_an_index_without_its_files(index, declared=declared.get(index.uuid, {}), present=_index_directory(version, index.uuid))
        _refuse_an_index_that_does_not_open(version.proposed, index)


def _refuse_an_index_read_elsewhere(index: _AddedIndex, *, fragments: set[int]) -> None:
    if index.base_id is not None:
        raise InvalidInputError(
            f"commit refused: index {index.name!r} is read through base {index.base_id}; an index lives under the table's own _indices/{index.uuid}/"
        )
    uncovered = sorted(index.fragment_ids - fragments)
    if uncovered:
        raise InvalidInputError(f"commit refused: index {index.name!r} covers fragment(s) {uncovered[:5]} the version does not hold")


def _refuse_an_index_without_its_files(index: _AddedIndex, *, declared: dict[str, int], present: dict[str, int]) -> None:
    missing = sorted(path for path, size in declared.items() if present.get(path) != size)
    if missing or not present:
        raise InvalidInputError(
            f"commit refused: _indices/{index.uuid}/ does not hold index {index.name!r}'s file(s) {missing[:5] or '(none present)'} at their sizes"
        )


def _refuse_an_index_that_does_not_open(proposed: lance.LanceDataset, index: _AddedIndex) -> None:
    """The index opens when its statistics are read. A type in `_INDEX_TYPES_WITHOUT_STATS` is not checked."""
    if index.type.lower() in _INDEX_TYPES_WITHOUT_STATS:
        return
    try:
        proposed.stats.index_stats(index.name)
    except OSError as exc:
        raise InvalidInputError(f"commit refused: index {index.name!r} does not open: {exc}") from exc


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
    held = None if current is None else _held_counters(staged.location, so, staged.version - 1)
    version = _Judged(staged=staged, so=so, proposed=proposed, current=current, split=_split(proposed, current), held=held)
    files = committed_files.added(
        current,
        proposed,
        table_location=staged.table_location,
        branch=staged.branch,
        so=so,
        transaction_uuid=staged.transaction_uuid,
        read_version=staged.read_version,
    )
    _refuse_bases(version, base_judge)
    _refuse_foreign_file_versions(version)
    _refuse_added_feature_flags(proposed, current)
    _refuse_malformed_new_fragments(version)
    _refuse_counters_that_fall(version)
    _refuse_rows_coming_back(version)
    _refuse_forged_files(version)
    _refuse_unverified_blobs(version, external_bases)
    primary_keys.refuse_repeats_in_version(proposed, current, door="version/create")
    _refuse_beyond_the_operation(version)
    _refuse_a_mem_wal(version)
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
    _delete_staged(staged, so)
    return response


def forget_unlanded_author(table: table_claims.DoorTable, staged: StagedVersion, so: StorageOptions) -> None:
    """Delete the author recorded for a commit whose finalize failed.

    The record stays when the table has exactly the judged manifest at that version, since the commit then went through and
    only its answer was lost. The digest is compared because another writer can read the transaction's uuid and use it. The
    record also stays, with a warning in the log, when the store or the database fails.
    """
    try:
        if commits.committed_manifest_digest(staged.location, so, staged.version) == staged.manifest_digest:
            return
        table.forget_author(staged.transaction_uuid, version=staged.version)
    except (OSError, LanceNamespaceError) as exc:
        log.warning(
            "commit_author_unforgotten",
            extra={"table": table.segments, "transaction": staged.transaction_uuid, "version": staged.version, "error": str(exc)[:300]},
        )


def _delete_staged(staged: StagedVersion, so: StorageOptions) -> None:
    """Delete the writer's staged manifest."""
    table_objects.delete_table_object(staged.location, so, f"_versions/{staged.staged_uri.rsplit('/', 1)[-1]}")
