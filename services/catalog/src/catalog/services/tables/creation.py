"""Creates tables: reserves and registers a location, writes the first version, and overwrites a written table.

Every table is written at file format 2.2 with stable row ids. Stable row ids can only be turned on at create.
"""

import contextvars
import logging
import uuid
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from functools import partial
from typing import cast, override

import lance
import pyarrow as pa
from lance.fragment import write_fragments  # noqa: TID251 — an Overwrite is planned uncommitted, then committed stamped
from lance_namespace import (
    ConcurrentModificationError,
    CreateTableResponse,
    CreateTableVersionRequest,
    CreateTableVersionResponse,
    DeclareTableRequest,
    DeclareTableResponse,
    DeregisterTableRequest,
    DescribeTableRequest,
    DescribeTableVersionRequest,
    DescribeTableVersionResponse,
    DropTableRequest,
    InternalError,
    InvalidInputError,
    InvalidTableStateError,
    LanceNamespace,
    ListTableVersionsRequest,
    ListTableVersionsResponse,
    NamespaceExistsRequest,
    NamespaceNotFoundError,
    RegisterTableRequest,
    TableAlreadyExistsError,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict, SkipValidation

from catalog.core import encoding, lineage_emit, manifest_bytes, native, primary_keys, provenance_guard
from catalog.core.config import shared_lance_session
from catalog.core.lance_refusals import write_schema_errors
from catalog.core.modes import CreateMode
from catalog.core.namespace import disarm_commit_path_cleanup
from catalog.core.provenance_stamp import declare_dataset_id
from catalog.core.table_objects import RESERVED_MARKER, dataset_fs, delete_table_object, holds_a_version
from catalog.services import commit_attempts, commit_rows, committed_files, contracts, table_bases, table_claims, table_rows
from catalog.services.commit_attempts import Ending, WrittenBy
from catalog.services.tables.commits import commit_stamped, forget_unlanded_author, writing_data
from catalog.services.tables.versions import CommitReadback, readback_of
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import decoded_path
from lakehouse.lancekit.features import CREATE_FILE_VERSION, CREATE_FORMAT, manifest_base_path_refs
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError, PartiallyAppliedError
from lakehouse.process.supervision import is_fault
from lakehouse.records import base_registry, data_directories
from lakehouse.records import committed_files as recorded_files
from lakehouse.storage.errors import store_call
from lakehouse.storage.options import StorageOptions, object_client, on_s3
from lakehouse.storage.uri import s3_object


__all__ = [
    "CreatedTable",
    "DataBase",
    "create_table",
    "declare_table",
    "existing_location",
    "kept_table",
    "registered_data_bases",
    "stands_at",
    "table_data_bases",
]


log = logging.getLogger(__name__)


def _base_name(uri: str) -> str:
    """The name a data base is registered under, derived from its URI so that every later write finds the same base."""
    return uri.replace("s3://", "").strip("/").replace("/", "-") or "base"


class DataBase(BaseModel):
    """One table's own directory under an approved data base."""

    #: `<approved base>/<table directory>`, as the manifest records it.
    path: str
    #: The name writes choose the base by, derived from the approved base.
    name: str


def table_data_bases(approved: Sequence[str], directory: str) -> list[DataBase]:
    """The data bases a create registers: `directory` under each approved base.

    Each table has a directory of its own, so that credentials can be scoped to it. Registered at the approved base, a
    credential for one table would read the files of every table there.

    Raises:
        InvalidInputError: Two approved bases have the same base name.
    """
    approved = list(dict.fromkeys(approved))
    names = [_base_name(uri) for uri in approved]
    # `_base_name` maps `s3://b/a/c` and `s3://b/a-c` to one name.
    if len(set(names)) != len(names):
        raise InvalidInputError(f"data_base paths collide on base name {names}; use distinct base paths")
    return [DataBase(path=f"{uri.rstrip('/')}/{directory}", name=name) for uri, name in zip(approved, names, strict=True)]


def registered_data_bases(approved: Sequence[str], dataset: lance.LanceDataset) -> list[DataBase]:
    """The data bases an overwrite writes to: each approved base as the table's manifest registered it.

    Raises:
        InvalidInputError: The table did not register one of `approved` when it was created, the only time it can.
    """
    registered = {ref.name: ref.path for ref in manifest_base_path_refs(dataset) if ref.name}
    bases: list[DataBase] = []
    for uri in dict.fromkeys(approved):
        name = _base_name(uri)
        if name not in registered:
            raise InvalidInputError(f"data_base {uri!r} is not registered on this table; a table's data bases register when it is created")
        bases.append(DataBase(path=registered[name], name=name))
    return bases


class _FirstVersionNamespace(LanceNamespace):
    """The namespace a create commits through. It makes version 1 with a put that only one writer wins.

    Lance writes a create as an `Overwrite` of the version it finds when it commits. Given a location and no namespace, it
    puts the rows on top of a version that landed during the upload, and both writers are told theirs stand (measured on
    pylance 15.0.0).

    Lance settles a put whose answer was lost by itself: it reads version 1 back here and compares the transactions.
    """

    def __init__(self, ns: LanceNamespace, segments: list[str], *, location: str, so: StorageOptions, before_put: Callable[[str], None] | None) -> None:
        self._ns = ns
        self._segments = segments
        self._location = location
        self._so = so
        self._before_put = before_put
        # Lance calls from threads of its own, where the request's trace would be lost.
        self._context = contextvars.copy_context()
        #: Why no put was made. Lance's own error says only that the outcome is unknown.
        self.refused: Exception | None = None
        #: What the put raised. It does not tell whether the version was made: a put that landed can end in a 4xx, when its
        #: answer was lost and the store refuses the retry.
        self.put_error: Exception | None = None

    @override
    def namespace_id(self) -> str:
        return "rask-create"

    @override
    def declare_table(self, request: DeclareTableRequest) -> DeclareTableResponse:
        return DeclareTableResponse(location=self._location, managed_versioning=True, storage_options=self._so.in_clear() or None)

    @override
    def list_table_versions(self, request: ListTableVersionsRequest) -> ListTableVersionsResponse:
        # Told of no version, Lance lists the store itself.
        return ListTableVersionsResponse(versions=[])

    @override
    def describe_table_version(self, request: DescribeTableVersionRequest) -> DescribeTableVersionResponse:
        return cast(DescribeTableVersionResponse, self._context.run(native.call, self._ns, "describe_table_version", request))

    @override
    def create_table_version(self, request: CreateTableVersionRequest) -> CreateTableVersionResponse:
        try:
            asked = dict(request)
            if (version := int(asked["version"])) != 1:
                raise TableAlreadyExistsError(f"version {version - 1} of {'$'.join(self._segments)} landed while this create uploaded")
            if self._before_put is not None:
                self._context.run(self._before_put, str(asked["manifest_path"]))
        except Exception as exc:
            self.refused = exc
            raise
        try:
            return cast(CreateTableVersionResponse, self._context.run(native.call, self._ns, "create_table_version", request))
        except Exception as exc:
            self.put_error = exc
            raise


class _FirstVersionRecord:
    """What the catalog keeps of the first version of a table whose row `owed` is, from before its put.

    The author is recorded with the digest of the staged manifest. A version whose put got no answer, or whose door died
    after it, then still has an author, and the digest shows whether version 1 is this create's.
    """

    def __init__(self, database: Database, owed: table_claims.Marked, *, location: str, so: StorageOptions, author: commit_rows.CommitCaller | None) -> None:
        self._database = database
        self._owed = owed
        self._location = location
        self._so = so
        self._author = author
        #: The transaction and the manifest digest the author is recorded under.
        self._recorded: tuple[str, str] | None = None
        #: Whether `before_put` returned. The author's own commit can end in an unknown outcome too, and then no put was made.
        self._put_allowed = False

    def before_put(self, manifest_path: str) -> None:
        """Record the author from the manifest staged at `manifest_path`, then check that the table still has its name."""
        if self._author is not None:
            self._record(self._author, manifest_path)
        table_claims.require_still_named(self._database, self._owed)
        self._put_allowed = True

    def _record(self, author: commit_rows.CommitCaller, manifest_path: str) -> None:
        fs, base = dataset_fs(self._location, self._so)
        with fs.open_input_stream(f"{base.rstrip('/')}/_versions/{manifest_path.rsplit('/', 1)[-1]}") as source:
            staged = source.read()
        transaction_uuid, digest = manifest_bytes.transaction_uuid(staged), commit_rows.manifest_digest(staged)
        # Set first: a database whose answer is lost may have kept the record.
        self._recorded = (transaction_uuid, digest)
        self._database.file_blocking(
            partial(
                commit_rows.record_author,
                table_uuid=self._owed.row.uuid,
                transaction_uuid=transaction_uuid,
                version=1,
                ref="",
                author=author.author,
                originator=author.originator,
                manifest=digest,
            )
        )

    def settle_failure(self, exc: BaseException) -> None:
        """Forget the author of a create that made no version. After an unknown outcome, count its files as unrecorded."""
        if self._put_allowed and isinstance(exc, CommitOutcomeUnknownError):
            committed_files.count_unrecorded(self._location, 1, str(exc))
        elif self._recorded is not None:
            transaction_uuid, digest = self._recorded
            forget = partial(commit_rows.forget_authors, table_uuid=self._owed.row.uuid, commits=[(transaction_uuid, 1)])
            forget_unlanded_author(partial(self._database.file_blocking, forget), self._so, location=self._location, version=1, judged=digest)


def _write_blob(
    table: pa.Table,
    uri: str,
    so: StorageOptions,
    *,
    ns: LanceNamespace,
    segments: list[str],
    external_blob_bases: list[str],
    data_bases: list[DataBase] | None = None,
    properties: dict[str, str] | None = None,
    transaction_properties: dict[str, str] | None = None,
    before_put: Callable[[str], None] | None = None,
) -> lance.LanceDataset:
    """Write the first version of the table `segments`, declared in `ns` at `uri`.

    Blob pointers must lie under one of `external_blob_bases`. The fragments are spread over `data_bases`, while the
    manifest stays at `uri`. `before_put` is given the path of the staged manifest right before the version is made, and no
    version is made when it raises.

    Raises:
        TableAlreadyExistsError: Another write made the table's first version.
        InvalidInputError: The rows hold a blob the table cannot store.
        CommitOutcomeUnknownError: The put of the version failed and Lance could not settle it, so the version may stand.
        Exception: What `before_put` raised. No version was made.
    """
    table = encoding.stamp_encoding(table, properties)
    data_bases = data_bases or []
    external_paths = [lance.DatasetBasePath(b, is_dataset_root=False) for b in external_blob_bases]
    data_paths = [lance.DatasetBasePath(base.path, is_dataset_root=False, name=base.name) for base in data_bases]
    # `initial_bases` registers the bases in the manifest. `target_bases` is where this write puts its fragments, and a
    # later write that names none puts them at the table's root.
    initial_bases = external_paths + data_paths or None
    target_bases = [base.name for base in data_bases] or None
    committing = _FirstVersionNamespace(ns, segments, location=uri, so=so, before_put=before_put)
    try:
        with _refusing_unstorable_blobs():
            return lance.write_dataset(  # noqa: TID251
                table,
                namespace_client=committing,
                table_id=segments,
                mode="create",
                data_storage_version=CREATE_FILE_VERSION,
                # A later write cannot turn this on, and the change feed needs it.
                enable_stable_row_ids=CREATE_FORMAT.stable_row_ids,
                initial_bases=initial_bases,
                target_bases=target_bases,
                # Security: the catalog reads blobs with its own identity, so a free pointer would let a writer read any
                # object the catalog can reach.
                allow_external_blob_outside_bases=False,
                transaction_properties=transaction_properties,
            )
    except OSError as exc:
        # Lance's exact phrases, so that an outage of the store stays a server error.
        if any(phrase in str(exc).lower() for phrase in _ALREADY_WRITTEN):
            raise TableAlreadyExistsError(f"another write made the first version of {'$'.join(segments)} while this create ran") from exc
        if committing.refused is not None:
            raise committing.refused from exc
        if committing.put_error is not None:
            raise CommitOutcomeUnknownError(f"the first version of {'$'.join(segments)} was not confirmed, and it may stand") from committing.put_error
        raise


def declare_table(
    ns: LanceNamespace,
    so: StorageOptions,
    segments: list[str],
    *,
    root: str,
    claims: table_claims.TableClaims | None,
    holder: str,
    table_uuid: str | None = None,
    before_register: Callable[[str, str], None] | None = None,
    after_register: Callable[[], None] | None = None,
) -> Declared:
    """Register a table with no data at `<root>/<table uuid>` (ADR 0173 §5).

    The backend's own `declare_table` puts the table's name in the path, so the steps are taken here. Their order matters:

    1. The table's row claims the location, before anything can resolve to it.
    2. `before_register(uuid, location)` runs. A governed create writes the grants there, so they exist before the table.
       The row comes first because the drift repair revokes grants no row accounts for.
    3. The `.lance-reserved` marker is written.
    4. The name is recorded in `__manifest`.
    5. `after_register` runs. A check of the namespace belongs here, because a drop of it that starts later finds the
       table and is refused.

    The row owes the create until the caller settles it (`table_claims.settle`). If the request stops before that, the
    catalog settles it from what `__manifest` shows. A failure here undoes the steps in reverse, except what
    `before_register` wrote. Where `__manifest` does not answer, everything stays for the catalog to settle.

    `claims` is `None` for a caller outside governance, which gets no row.

    Raises:
        InvalidInputError: `segments` names no namespace. The backend cannot find such a table by its row.
        ConcurrentModificationError: Another table holds the location.
        TableAlreadyExistsError: A table or a namespace already has the name.
        PartiallyAppliedError: The table was recorded, then refused, and could not be removed.
    """
    if len(segments) < 2:
        raise InvalidInputError(f"table {segments!r} names no namespace; a table the catalog makes lives in one")
    minted = table_uuid or str(uuid.uuid4())
    location = f"{root.rstrip('/')}/{minted}"
    owed: table_claims.Marked | None = None
    if claims is not None:
        try:
            owed = table_claims.claim(claims.database, location, table_uuid=minted, table=holder, laid_out=True, step="create")
        except table_rows.LocationHeldError:
            raise ConcurrentModificationError(f"the location minted for table {holder} is held by another table; retry to be given another") from None
    recorded = False
    try:
        if before_register is not None:
            before_register(minted, location)
        _reserve(location, so)
        native.call(ns, "register_table", RegisterTableRequest(id=segments, location=minted))
        recorded = True
        if after_register is not None:
            after_register()
    except Exception as exc:
        if (recorded := recorded or _registered_or_handed_over(ns, segments, claims=claims, owed=owed)) is None:
            raise
        if recorded and not _row_removed(ns, segments, claims=claims, owed=owed, refused=exc):
            raise
        _unreserve(location, so, claims=claims, owed=owed, holder=holder)
        # The backend reports a namespace with this id as either error, depending on the store. A retry would not help, so
        # the answer says what holds the id.
        if isinstance(exc, TableAlreadyExistsError | ConcurrentModificationError) and _namespace_holds(ns, segments):
            raise TableAlreadyExistsError(f"a namespace already holds the id {'$'.join(segments)}; a table cannot be created there") from exc
        raise
    return Declared(location=_described_location(ns, segments, fallback=location), owed=owed)


def _registered_or_handed_over(
    ns: LanceNamespace, segments: list[str], *, claims: table_claims.TableClaims | None, owed: table_claims.Marked | None
) -> bool | None:
    """Whether a declaration that raised still recorded its name, as it does when only the answer was lost.

    `None` when `__manifest` does not answer. The create is then handed to the catalog.
    """
    if claims is None or owed is None:
        return False
    landed = table_claims.resolves_at(ns, segments, owed.path)
    if landed is None:
        table_claims.leave_to_the_catalog(claims.database, owed)
    return landed


def _row_removed(
    ns: LanceNamespace, segments: list[str], *, claims: table_claims.TableClaims | None, owed: table_claims.Marked | None, refused: Exception
) -> bool:
    """Remove the name a failing declaration recorded. `False` when another request took the create over and owns it now.

    Raises:
        PartiallyAppliedError: The name could not be removed, or the database did not say whose the create is. The table's
            row and marker stay, and the catalog settles the create.
    """
    name = "$".join(segments)
    try:
        if claims is not None and owed is not None and not table_claims.withdraw(claims.database, owed):
            log.warning("create_taken_over", extra={"table": name, "location": owed.path})
            return False
        native.call(ns, "deregister_table", DeregisterTableRequest(id=segments))
    except Exception as exc:  # noqa: BLE001 — the declaration's own failure is what its caller is told
        log.error("declaration_row_not_removed", extra={"table": name, "error": str(exc)[:300]})
        if claims is not None and owed is not None:
            table_claims.leave_to_the_catalog(claims.database, owed)
        raise PartiallyAppliedError(
            f"the table {name} was recorded, its declaration was then refused ({refused}), and its row could not be removed",
            extensions={"table": name, "recorded": True, "remedy": "the catalog settles it within minutes; then drop it if it still stands, and retry"},
        ) from refused
    return True


def take_back_the_declaration(ns: LanceNamespace, so: StorageOptions, segments: list[str], *, claims: table_claims.TableClaims, declared: Declared) -> None:
    """Undo a declaration after a later step of its request failed.

    Raises:
        ConcurrentModificationError: The table may still exist, so its grants must stay: another request or the catalog
            has taken the create over.
    """
    owed, location = declared.owed, declared.location
    if not _withdrawn(claims, owed, location=location) or not _name_and_row_ended(ns, segments, claims=claims, owed=owed, location=location, so=so):
        raise ConcurrentModificationError(f"the table {'$'.join(segments)} is no longer this declaration's to drop")


def stands_at(ns: LanceNamespace, segments: list[str], location: str) -> bool:
    """Whether `segments` names a table at `location`, declared or written.

    Also true when the backend does not answer, so that a caller about to revoke the table's grants keeps them.
    """
    try:
        found = existing_location(ns, segments)
    except NamespaceNotFoundError:
        return False
    except Exception as exc:  # noqa: BLE001 — without an answer the table may exist
        log.warning("table_standing_unread", extra={"table": "$".join(segments), "location": location, "error": str(exc)[:300]})
        return True
    return found is not None and decoded_path(found) == decoded_path(location)


def _namespace_holds(ns: LanceNamespace, segments: list[str]) -> bool:
    """Whether a namespace has the id `segments`. False when the backend does not answer."""
    try:
        ns.namespace_exists(NamespaceExistsRequest(id=segments))
    except Exception:  # noqa: BLE001 — only a namespace that answers present changes the conflict's wording
        return False
    return True


def _reserve(location: str, so: StorageOptions) -> None:
    """Write the `.lance-reserved` marker at `location`, on S3 without a directory object beside it.

    Raises:
        OSError: The store refused the write or did not answer.
    """
    if on_s3(location):
        bucket, key = s3_object(location, RESERVED_MARKER)
        with store_call(f"reserving {bucket}/{key}"):
            object_client(so).put_object(Bucket=bucket, Key=key, Body=b"")
        return
    fs, path = dataset_fs(location, so)
    fs.create_dir(path, recursive=True)
    with fs.open_output_stream(f"{path}/{RESERVED_MARKER}"):
        pass


def _unreserve(location: str, so: StorageOptions, *, claims: table_claims.TableClaims | None, owed: table_claims.Marked | None, holder: str) -> None:
    """Delete the marker, then the table's row. A failure is logged, and the catalog ends the row later."""
    try:
        delete_table_object(location, so, RESERVED_MARKER)
        if claims is not None and owed is not None:
            table_claims.end(claims.database, owed)
    except Exception as exc:  # noqa: BLE001 — the declaration's own failure is what the caller is told
        log.error("declared_location_not_released", extra={"table": holder, "location": location, "error": str(exc)[:300]})


def _described_location(ns: LanceNamespace, segments: list[str], *, fallback: str) -> str:
    """The location as the backend spells it, or `fallback` when it does not answer."""
    try:
        described = native.call(ns, "describe_table", DescribeTableRequest(id=segments, check_declared=True))
    except BaseException as exc:  # a Rust panic too, since the declaration has already committed
        if not is_fault(exc):
            raise
        log.warning("declared_location_unresolved", extra={"table": segments, "error": str(exc)[:300]})
        return fallback
    return str(described.location or fallback)


class Declared(BaseModel):
    """A declared table: its location, and the create its row owes (`None` for a caller outside governance)."""

    model_config = ConfigDict(frozen=True)

    location: str
    owed: table_claims.Marked | None = None


class CreatedTable(BaseModel):
    """A create's response, and what its commit's event says: `None` for an `ExistOk` that kept a written table."""

    model_config = ConfigDict(frozen=True)

    response: CreateTableResponse
    readback: CommitReadback | None
    #: The uuid of the table written. `None` for a kept table and for a caller outside governance.
    uuid: str | None = None


def create_table(
    ns: LanceNamespace,
    so: StorageOptions,
    segments: list[str],
    *,
    table: pa.Table,
    root: str,
    mode: str | CreateMode | None = None,
    properties: dict[str, str] | None = None,
    external_blob_bases: list[str] | None = None,
    data_bases: list[str] | None = None,
    claims: table_claims.TableClaims | None = None,
    holder: str = "",
    transaction_properties: dict[str, str] | None = None,
    recorded_author: commit_rows.CommitCaller | None = None,
    overwriting: table_claims.DoorTable | None = None,
    before_commit: Callable[[str, str], None] | None = None,
    file_commit: table_claims.CommitFiler | None = None,
    before_register: Callable[[str, str], None] | None = None,
    after_register: Callable[[], None] | None = None,
    before_writing_declared: Callable[[str], None] | None = None,
    table_uuid: str | None = None,
) -> CreatedTable:
    """Create a table from `table`, or write into one that exists, as `mode` says. Blocking.

    Against a written table `Create` conflicts, `ExistOk` keeps it, and `Overwrite` commits a new version and keeps the
    history. A table that was only declared gets its first version in every mode, so a create that stopped half way can
    be sent again. A failed first write into a table this call declared removes it. One declared earlier stays declared.

    `properties` go into the table's schema metadata, in the same commit as the rows.

    `claims` makes the create governed: the catalog's database gets the table's row, its bases, its committed files and
    `recorded_author`. `holder`, the table's canonical id, is then required. `overwriting` is the table the caller was
    authorized to overwrite, and an `Overwrite` of a written table requires it.

    The hooks take the table's uuid and location, and one that raises fails the create:

    - `before_register` runs for a new table before its name is recorded, never for one that exists.
    - `before_writing_declared` (location only) runs before the first write into a table another request declared. The
      caller may create in the namespace and still not be allowed to write that table.
    - `before_commit` runs before the commit that writes the rows.

    Raises:
        TableAlreadyExistsError: A written table has the name, or another request wrote it meanwhile.
        ConcurrentModificationError: The table, or the schema an `Overwrite` read, changed meanwhile.
        InvalidInputError: The rows repeat a key or hold a type or blob the table cannot store.
    """
    if claims is not None and not holder:
        raise ValueError("a governed create names the table that holds its location and data directories")
    external_blob_bases = external_blob_bases or []
    normalized = CreateMode.parse(mode)
    existing = overwriting.location if overwriting is not None else existing_location(ns, segments)
    only_declared = existing is not None and not holds_a_version(existing, so)

    if existing is not None and not only_declared:
        if normalized is CreateMode.OVERWRITE:
            if overwriting is None:
                raise ValueError("an Overwrite of a written table names the table its door resolved")
            return _overwrite(
                table,
                so,
                _Overwriting(
                    table=overwriting,
                    data_bases=data_bases or [],
                    properties=properties,
                    transaction_properties=transaction_properties or {},
                    before_commit=before_commit,
                ),
            )
        if normalized is CreateMode.EXIST_OK:
            return CreatedTable(response=_kept_at(existing, so), readback=None)
        raise TableAlreadyExistsError(f"Table already exists: {'$'.join(segments)}")

    # Before the declare, so a refused create leaves no name behind.
    primary_keys.refuse_repeats_within(table, primary_keys.declared_key(table.schema), door="create")
    if existing is not None and only_declared:
        if overwriting is not None:
            overwriting.require_held()
        if before_writing_declared is not None:
            before_writing_declared(existing)
        owed = table_claims.take_declared(claims.database, existing, table=holder) if claims is not None else None
        return _write_blob_into(
            ns,
            _named_by_its_uuid(table, owed),
            location=existing,
            so=so,
            segments=segments,
            properties=properties,
            external_blob_bases=external_blob_bases,
            data_bases=data_bases,
            claims=claims,
            owed=owed,
            transaction_properties=transaction_properties,
            recorded_author=recorded_author,
            before_commit=before_commit,
            file_commit=file_commit,
        )

    declared = declare_table(
        ns,
        so,
        segments,
        root=root,
        claims=claims,
        holder=holder,
        table_uuid=table_uuid,
        before_register=before_register,
        after_register=after_register,
    )
    return _write_blob_into(
        ns,
        _named_by_its_uuid(table, declared.owed),
        location=declared.location,
        so=so,
        segments=segments,
        properties=properties,
        external_blob_bases=external_blob_bases,
        data_bases=data_bases,
        claims=claims,
        owed=declared.owed,
        transaction_properties=transaction_properties,
        recorded_author=recorded_author,
        before_commit=before_commit,
        file_commit=file_commit,
    )


class _Overwriting(BaseModel):
    """The arguments of `create_table` that an overwrite uses."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    table: SkipValidation[table_claims.DoorTable]
    data_bases: list[str]
    properties: dict[str, str] | None
    transaction_properties: dict[str, str]
    before_commit: SkipValidation[Callable[[str, str], None] | None]


def _overwrite(rows: pa.Table, so: StorageOptions, writing: _Overwriting) -> CreatedTable:
    """Commit `rows` as a new version of a written table, replacing its rows and schema and keeping its provenance.

    Lance commits an overwrite whatever was committed after it was planned, so it would silently undo another writer's
    schema change. A lost race is therefore tried again only while the schema is the one read here.

    Raises:
        ConcurrentModificationError: The table's schema changed meanwhile, or every attempt lost its race.
        InvalidInputError: The rows drop, re-type or repeat the table's key, a data base is not registered on the table, or
            the table cannot store one of the blobs.
        InvalidTableStateError: The rows' schema breaks the table's data contract.
    """
    table = writing.table
    # Turning off the table's automatic cleanup is a commit of its own, so it waits for the table's turn. It comes first
    # because an overwrite carries the table's config forward.
    table.wait_for_turn(None)
    read = disarm_commit_path_cleanup(table.open_unchecked(so), table.segments)
    # The key the table has, since a key cannot change once set.
    primary_keys.refuse_repeats_within(rows, primary_keys.key_columns(read.lance_schema), door="create")
    kept = encoding.stamp_encoding(provenance_guard.keep_provenance(read.schema, rows), writing.properties)
    # Before the upload. The commit checks the contract again.
    contracts.require_kept(table.contract(), read.schema, kept.schema, door="create")
    target_bases = [base.name for base in registered_data_bases(writing.data_bases, read)] or None
    if writing.before_commit is not None:
        writing.before_commit(table.resolved.require_uuid(), table.location)

    def plan(latest: lance.LanceDataset) -> tuple[lance.Transaction, None]:
        if not latest.schema.equals(read.schema, check_metadata=True):
            raise ConcurrentModificationError(
                f"the schema of table {'$'.join(table.segments)} changed while this create was writing over it; describe the table and retry"
            )
        # No file version is named: files at another version than the table's set a flag that nothing removes, and
        # maintenance then refuses the table.
        planned = write_fragments(kept, latest, mode="overwrite", return_transaction=True, target_bases=target_bases, allow_external_blob_outside_bases=False)
        if not isinstance(planned, lance.Transaction):
            raise TypeError(f"write_fragments planned a {type(planned).__name__}, not a Transaction")
        return planned, None

    with write_schema_errors(), _refusing_unstorable_blobs():
        landed = commit_stamped(table, so, writing.transaction_properties, plan=plan, opened=read)
    return CreatedTable(
        response=CreateTableResponse(location=table.location, version=landed.version), readback=landed.readback, uuid=table.resolved.require_uuid()
    )


@contextmanager
def _refusing_unstorable_blobs() -> Generator[None]:
    """Turn Lance's refusal of a blob into a 400.

    Raises:
        InvalidInputError: A pointer lies outside the table's root and registered bases, or the table's files are older
            than 2.2, the first version that stores blobs.
    """
    try:
        yield
    except OSError as exc:
        # Lance's exact phrases, so that an outage of the store stays a server error.
        message = str(exc).lower()
        if "blob v2 requires file version" in message:
            raise InvalidInputError(
                "a blob column needs data files at version 2.2, and an overwrite keeps the version the table's files have; create the rows as a new table"
            ) from exc
        if "outside registered external bases" not in message:
            raise
        raise InvalidInputError(
            "blob column references an external object outside the dataset root and any registered "
            "external base; name the base on the create (external_blob_base), inside a base "
            "LANCE_EXTERNAL_BLOB_BASES approves for the table's warehouse"
        ) from exc


def _before_commit(hook: Callable[[str, str], None] | None, location: str, table_uuid: str | None, *, file_commit: table_claims.CommitFiler | None) -> None:
    """Run `hook`, then file that a commit is about to be made. Does nothing for a table with no row.

    Raises:
        ServiceUnavailableError: The entry could not be filed, so the write must not be made.
    """
    if table_uuid is None:
        return
    # In this order, so that what the hook records is never newer than the entry.
    if hook is not None:
        hook(table_uuid, location)
    if file_commit is not None:
        file_commit(table_uuid, location=location)


def _record_written(
    claims: table_claims.TableClaims | None,
    location: str,
    so: StorageOptions,
    *,
    written: lance.LanceDataset,
    table_uuid: str | None,
) -> str | None:
    """Record the files a first write added, and return its transaction's uuid. Does nothing outside governance.

    Recorded after the commit, because `write_dataset` writes and commits in one call.
    """
    if claims is None or table_uuid is None:
        return None
    database = claims.database

    def record_files(committed: recorded_files.CommittedFiles) -> None:
        if not database.file_blocking(partial(recorded_files.record, table_uuid=table_uuid, committed=committed)):
            # `committed_files.record_landed` catches this and counts it.
            raise table_claims.TableChangedError(f"table {table_uuid} ended before what its create added was recorded")

    transaction = committed_files.record_landed(record_files, written, table_location=location, branch=None, so=so)
    return transaction.uuid if transaction is not None else None


def _named_by_its_uuid(table: pa.Table, owed: table_claims.Marked | None) -> pa.Table:
    """`table` with its uuid in the schema metadata. A name would not do, since another table can take it later."""
    if owed is None:
        return table
    return declare_dataset_id(table, owed.row.uuid)


def _write_blob_into(
    ns: LanceNamespace,
    table: pa.Table,
    *,
    location: str,
    so: StorageOptions,
    segments: list[str],
    properties: dict[str, str] | None,
    external_blob_bases: list[str],
    data_bases: list[str] | None = None,
    claims: table_claims.TableClaims | None,
    owed: table_claims.Marked | None,
    transaction_properties: dict[str, str] | None = None,
    recorded_author: commit_rows.CommitCaller | None = None,
    before_commit: Callable[[str, str], None] | None = None,
    file_commit: table_claims.CommitFiler | None = None,
) -> CreatedTable:
    """Write the first version of a declared table, and take the declaration back if that fails.

    The data directories and the base record are claimed before the manifest names them, so no other table is admitted to
    a directory and no reader finds a base the record lacks. A table that stays keeps every claim: a put whose answer was
    lost can still land and name them, and the table's end deletes every directory its row holds.

    Two creates can write into one declared table, for one when a client retries while its first try still runs. One that
    finds the other's version answers 409: the name, the row and the grants belong to the table that was written.

    Raises:
        TableAlreadyExistsError: Another write of the table committed first.
        ConcurrentModificationError: The table was dropped, renamed or ended while its rows were uploaded.
        InvalidInputError: Lance does not store a column's name, its type or its values.
        InternalError: Lance panicked. The create was undone and can be retried.
    """
    claim: base_registry.BaseClaim | None = None
    table_uuid = owed.row.uuid if owed is not None else None
    record = _FirstVersionRecord(claims.database, owed, location=location, so=so, author=recorded_author) if claims is not None and owed is not None else None
    try:
        own_bases = table_data_bases(data_bases or [], uuid.uuid4().hex)
        if claims is not None:
            entries = table_bases.create_entries(external_blob_bases, [(base.path, base.name) for base in own_bases])
            _claim_directories(claims, owed, entries)
            claim = base_registry.claim_bases(claims.database, location, entries)
        _before_commit(before_commit, location, table_uuid, file_commit=file_commit)
        with writing_data(lineage_emit.CREATE_TABLE, attempt=1):
            dataset = _write_blob(
                _stamped(table, properties),
                location,
                so,
                ns=ns,
                segments=segments,
                external_blob_bases=external_blob_bases,
                data_bases=own_bases,
                properties=properties,
                transaction_properties=transaction_properties,
                before_put=record.before_put if record is not None else None,
            )
    except BaseException as exc:
        if record is not None:
            record.settle_failure(exc)
        if isinstance(exc, TableAlreadyExistsError) and holds_a_version(location, so):
            commit_attempts.record(WrittenBy.CATALOG, lineage_emit.CREATE_TABLE, Ending.LOST)
            if claims is not None:
                table_claims.settle_the_create(claims.database, owed)
            raise TableAlreadyExistsError(f"Table already exists: {'$'.join(segments)}") from exc
        # `BaseException`, because a Rust panic is one and must be rolled back too.
        _roll_back_the_write(ns, segments, location=location, so=so, claim=claim, claims=claims, owed=owed)
        if isinstance(exc, Exception | KeyboardInterrupt | SystemExit | GeneratorExit):
            with write_schema_errors():
                raise
        raise InternalError("the table's first write panicked in Lance; the create was rolled back and may be retried") from exc
    commit_attempts.record(WrittenBy.CATALOG, lineage_emit.CREATE_TABLE, Ending.LANDED)
    transaction_uuid = _record_written(claims, location, so, written=dataset, table_uuid=table_uuid)
    if claims is not None:
        table_claims.settle_the_create(claims.database, owed)
    return CreatedTable(
        response=CreateTableResponse(location=location, version=dataset.version),
        readback=readback_of(dataset, segments, uri=dataset.uri, version=dataset.version, transaction_uuid=transaction_uuid),
        uuid=table_uuid,
    )


def _stamped(table: pa.Table, properties: dict[str, str] | None) -> pa.Table:
    """`table` with `properties` merged over its schema metadata.

    Written with the rows, because a commit of their own would be a version with no run and no author.
    """
    if not properties:
        return table
    return table.replace_schema_metadata({**(table.schema.metadata or {}), **{key.encode(): value.encode() for key, value in properties.items()}})


def _claim_directories(claims: table_claims.TableClaims, owed: table_claims.Marked | None, entries: list[base_registry.RecordedBase]) -> None:
    """Claim the data directories among `entries` for the table being created.

    Raises:
        InvalidTableStateError: One contains another table's location or lies beneath it.
    """
    if owed is None:
        return
    minted = [entry.path for entry in entries if entry.role is base_registry.BaseRole.DATA]
    try:
        table_claims.add_directories(claims.database, owed, minted)
    except table_rows.LocationHeldError as held:
        raise InvalidTableStateError(f"a data directory minted for table {owed.row.name} overlaps the location of table {held.holder}") from None


def _drop_the_declared_name(ns: LanceNamespace, segments: list[str], *, location: str) -> bool:
    """Drop the name a failed first write declared. False, and logged, when it could not be dropped."""
    try:
        with suppress(TableNotFoundError):
            native.call(ns, "drop_table", DropTableRequest(id=segments))
    except Exception as drop_exc:  # noqa: BLE001 — the write error is what the caller is told
        log.error("create_rollback_drop_failed", extra={"table": "$".join(segments), "location": location, "error": str(drop_exc)[:300]})
        return False
    return True


def _roll_back_the_write(
    ns: LanceNamespace,
    segments: list[str],
    *,
    location: str,
    so: StorageOptions,
    claim: base_registry.BaseClaim | None,
    claims: table_claims.TableClaims | None,
    owed: table_claims.Marked | None,
) -> None:
    """Undo a failed first write: its name, its files on the data bases, its row and its base record.

    The create is withdrawn first, so that nobody takes the table over while its name is being dropped. When the create is
    not this write's to undo, the table stays declared and keeps what this write claimed. A step that fails is logged and
    left to the catalog.
    """
    if not _withdrawn(claims, owed, location=location):
        if claims is not None:
            table_claims.settle_the_create(claims.database, owed)
        return
    if _name_and_row_ended(ns, segments, claims=claims, owed=owed, location=location, so=so) and claims is not None:
        _release_the_base_record(claims.database, location=location, claim=claim)


def _name_and_row_ended(
    ns: LanceNamespace,
    segments: list[str],
    *,
    claims: table_claims.TableClaims | None,
    owed: table_claims.Marked | None,
    location: str,
    so: StorageOptions,
) -> bool:
    """Drop the name of a withdrawn create, delete its files on the data bases and end its row.

    False when one failed, which leaves the create to the catalog.
    """
    if (
        _drop_the_declared_name(ns, segments, location=location)
        and _data_directories_deleted(claims, owed, location=location, so=so)
        and _end_the_row(claims, owed, location=location)
    ):
        return True
    if claims is not None and owed is not None:
        table_claims.leave_to_the_catalog(claims.database, owed)
    return False


def _data_directories_deleted(claims: table_claims.TableClaims | None, owed: table_claims.Marked | None, *, location: str, so: StorageOptions) -> bool:
    """Delete a withdrawn create's files on the data bases, while its row still names their directories."""
    if claims is None or owed is None:
        return True
    try:
        data_directories.delete_table_directories(claims.database, location, uuid=owed.row.uuid, storage_options=so)
    except Exception as exc:  # noqa: BLE001 — the write error is what the caller is told
        log.error("create_data_directories_delete_failed", extra={"location": location, "error": str(exc)[:300]})
        return False
    return True


def _withdrawn(claims: table_claims.TableClaims | None, owed: table_claims.Marked | None, *, location: str) -> bool:
    """Withdraw the create, and say whether the name is now this request's to drop.

    False for a table another request declared, for a create that was taken over, and when the database does not answer.
    """
    if claims is None or owed is None:
        return True
    if owed.takes_over:
        return False
    try:
        withdrawn = table_claims.withdraw(claims.database, owed)
    except Exception as exc:  # noqa: BLE001 — the write error is what the caller is told
        log.error("create_withdrawal_failed", extra={"location": location, "error": str(exc)[:300]})
        return False
    if not withdrawn:
        log.warning("create_taken_over", extra={"table": owed.row.name, "location": location})
    return withdrawn


def _end_the_row(claims: table_claims.TableClaims | None, owed: table_claims.Marked | None, *, location: str) -> bool:
    """End the row of a withdrawn create and its data directories, and say whether it ended."""
    if claims is None or owed is None:
        return True
    try:
        ended = table_claims.end(claims.database, owed)
    except Exception as exc:  # noqa: BLE001 — the write error is what the caller is told
        log.error("create_row_end_failed", extra={"location": location, "error": str(exc)[:300]})
        return False
    return ended


def _release_the_base_record(database: Database, *, location: str, claim: base_registry.BaseClaim | None) -> None:
    """Release the base record a failed first write claimed. A failure is logged."""
    if claim is None:
        return
    try:
        base_registry.release_claim(database, claim)
    except Exception as release_exc:  # noqa: BLE001 — the write error is what the caller is told
        log.error("create_base_record_release_failed", extra={"location": location, "error": str(release_exc)[:300]})


#: In the message of the `OSError` Lance raises when a create finds a dataset at its location, before it uploads or when it
#: reads version 1 back. The second is a create with data bases that was overtaken while it uploaded, which Lance refuses
#: before it asks for a version (measured on pylance 15.0.0).
_ALREADY_WRITTEN = ("dataset already exists", "overwrite mode cannot register new bases")


def kept_table(ns: LanceNamespace, so: StorageOptions, segments: list[str]) -> CreateTableResponse | None:
    """What an `ExistOk` create answers for a written table, or `None` when no table there has a version."""
    existing = existing_location(ns, segments)
    if existing is None or not holds_a_version(existing, so):
        return None
    return _kept_at(existing, so)


def _kept_at(location: str, so: StorageOptions) -> CreateTableResponse:
    return CreateTableResponse(location=location, version=open_dataset(location, storage_options=so.in_clear(), session=shared_lance_session()).version)


def existing_location(ns: LanceNamespace, segments: list[str]) -> str | None:
    """The table's location, or `None` if no table has the name.

    A table that is only declared has a location too and cannot be opened, so ask `holds_a_version` first.
    """
    try:
        resp = ns.describe_table(DescribeTableRequest(id=segments, with_table_uri=True))
    except TableNotFoundError:
        return None
    return resp.table_uri or resp.location
