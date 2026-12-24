"""Connects to the native `LanceNamespace` backend, and opens a table's dataset for what that backend does not implement.

A door that reads or writes rows opens through `open_resolved_dataset`, which refuses a base the catalog did not sanction.
"""

import inspect
import logging
import threading
import time
import weakref
from collections.abc import Callable, Collection, Iterable
from typing import TYPE_CHECKING, Final, NoReturn, override

import lance
from lance.namespace import DirectoryNamespace
from lance_namespace import (
    LanceNamespace,
    NamespaceNotFoundError,
    ServiceUnavailableError,
    TableBranchNotFoundError,
    TableNotFoundError,
    TableVersionNotFoundError,
    UnsupportedOperationError,
    connect,
)
from pydantic import BaseModel, ConfigDict, Field

from catalog.core import formats
from catalog.core.base_judge import BaseJudge, require_sanctioned_bases
from catalog.core.config import CatalogMaintenanceSettings, Settings, StorePlane, shared_lance_session
from catalog.core.lance_refusals import malformed_ref
from catalog.core.store_endpoint import require_estate_store
from catalog.core.table_objects import holds_a_version
from lakehouse.lancekit import auto_cleanup, branch_layout
from lakehouse.lancekit.absence import reads_as_absent
from lakehouse.lancekit.features import (
    BasePathRef,
    describe_gc_unsupported_flags,
    flags_from_open_error,
    manifest_base_path_refs,
    manifest_feature_flags,
    mixes_data_file_versions,
    unsupported_features_from_open_error,
)
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.process.supervision import is_fault
from lakehouse.records.clone_sources import CloneReference, clone_reference
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.outage import reads_as_store_outage


if TYPE_CHECKING:
    from lance.lance.indices import IndexDescription


log = logging.getLogger(__name__)


#: The name `lance_namespace.connect` gives the directory namespace.
_DIRECTORY = "dir"


def build_namespace(settings: Settings, *, plane: StorePlane = "metadata") -> LanceNamespace:
    """A connection rooted at the estate's own root, with the store timeouts of `plane`.

    Raises:
        ServiceUnavailableError: The store did not answer.
    """
    return _connected(settings, settings.namespace_properties(plane=plane), root=settings.root)


def _connected(settings: Settings, properties: dict[str, str], *, root: str) -> LanceNamespace:
    """The connection `properties` describe.

    Raises:
        ServiceUnavailableError: The store did not answer. An answer such as a missing bucket's 404 is raised unchanged,
            because a retry does not clear it.
    """
    try:
        if settings.impl == _DIRECTORY:
            # `connect` takes no session, and a connection without one keeps caches of its own at Lance's defaults, 1 GiB
            # and 6 GiB.
            return DirectoryNamespace(session=shared_lance_session(), **properties)
        return connect(settings.impl, properties)
    except (OSError, ValueError) as exc:
        if not reads_as_store_outage(exc):
            raise
        log.warning("namespace_store_unreachable", extra={"root": root, "endpoint": settings.s3_endpoint, "error": str(exc)[:200]})
        raise ServiceUnavailableError(f"the object store for {root!r} is unreachable at {settings.s3_endpoint!r}") from exc


type _ConnectionKey = tuple[S3KeyPair, str, str | None, StorePlane]


class NamespaceConnections:
    """The process's namespace connections, one per root, endpoint, plane and credential.

    A connection keeps the credential it was built with for good, so a renewed credential gets a new connection and drops
    the old ones. One older than `settings.connection_max_age_seconds` is built again: the catalog removes old versions
    of the namespace's index, and a connection still holding one would never move past it.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._built: dict[_ConnectionKey, tuple[LanceNamespace, float]] = {}
        #: The key of each connection still in use. A request may hold one that `_built` has replaced, and `data_twin` must
        #: still find it.
        self._keys: weakref.WeakKeyDictionary[LanceNamespace, _ConnectionKey] = weakref.WeakKeyDictionary()
        #: Held while a connection is built. `_built` is read without it, so replace that map whole, never change it.
        self._building = threading.Lock()

    def connection(
        self, settings: Settings, *, root: str | None = None, endpoint: str | None = None, plane: StorePlane = "metadata", renewed: bool = False
    ) -> LanceNamespace:
        """The connection rooted at `root`, or at the estate's own root when `None`. Blocks, so call it from a thread.

        `renewed` builds it again whatever its age.

        Raises:
            StoreCredentialUnavailableError: The catalog holds no confirmed store credential.
            UnsupportedOperationError: `endpoint` names a store other than the estate's.
            ServiceUnavailableError: The store did not answer.
        """
        pair = settings.s3_key_pair()
        key = (pair, root or settings.root, endpoint, plane)
        if not renewed and (built := self._young(key, settings)) is not None:
            return built
        with self._building:
            if not renewed and (built := self._young(key, settings)) is not None:
                return built
            built = build_namespace(settings, plane=plane) if root is None else build_namespace_for_root(settings, root, endpoint=endpoint, plane=plane)
            self._built = {**{held: entry for held, entry in self._built.items() if held[0] == pair}, key: (built, self._clock())}
            self._keys[built] = key
            return built

    def _young(self, key: _ConnectionKey, settings: CatalogMaintenanceSettings) -> LanceNamespace | None:
        """The connection built under `key`, or `None` when there is none or it is too old to serve."""
        if (entry := self._built.get(key)) is None or self._clock() - entry[1] >= settings.connection_max_age_seconds:
            return None
        return entry[0]

    def data_twin(self, settings: Settings, metadata: LanceNamespace) -> LanceNamespace | None:
        """The data-plane connection to the same root as `metadata`, or `None` when `metadata` was not built here. Blocks."""
        if (key := self._keys.get(metadata)) is None or key[3] != "metadata":
            return None
        _, root, endpoint, _ = key
        return self.connection(settings, root=None if root == settings.root else root, endpoint=endpoint, plane="data")


def build_namespace_for_root(settings: Settings, root_uri: str, *, endpoint: str | None = None, plane: StorePlane = "metadata") -> LanceNamespace:
    """A connection rooted at a warehouse's `root_uri`, on the estate's store and credential.

    `endpoint` is the one the warehouse's record names. It is only checked: every connection signs with the estate's
    credential, which must not reach a host a project admin chose.

    Raises:
        UnsupportedOperationError: `endpoint` names a store other than the estate's.
        ServiceUnavailableError: The store did not answer.
    """
    require_estate_store(endpoint, estate=settings.s3_endpoint, subject=f"the warehouse rooted at {root_uri!r}")
    return _connected(settings, settings.namespace_properties(root=root_uri, plane=plane), root=root_uri)


def _branch_checkout_error(
    dataset: lance.LanceDataset,
    table_id: list[str],
    branch: str,
    *,
    version: int | None,
    exc: Exception,
    branch_holds_a_version: Callable[[], bool],
) -> Exception:
    """The exception to raise for a failed branch checkout: a 404 for a missing branch or version, else `exc` itself.

    pylance reports either as a bare error whose text is a storage path, so the branches are listed to tell them apart. A
    name Lance refuses as no branch's name is a 400.
    """
    if (malformed := malformed_ref(exc, kind="branch", name=branch)) is not None:
        return malformed
    try:
        known = set(dataset.branches.list() or {})
    except Exception:  # noqa: BLE001 - the original failure is the one to answer
        return exc
    if branch not in known:
        return TableBranchNotFoundError(f"branch {branch!r} not found on table {'.'.join(table_id)}")
    if version is not None:
        return TableVersionNotFoundError(f"version {version} not found on branch {branch!r} of table {'.'.join(table_id)}")
    # pylance 15 writes a branch's reference before its first version, and lists it while it cannot be checked out.
    if not branch_holds_a_version():
        return TableBranchNotFoundError(f"branch {branch!r} of table {'.'.join(table_id)} holds no version: its creation has not finished")
    return exc


def open_resolved_dataset(
    location: str, storage_options: StorageOptions, table_id: list[str], *, judge: BaseJudge, version: int | None = None, branch: str | None = None
) -> lance.LanceDataset:
    """Open the table at `location` on the branch and version named, for a door that reads or writes its rows.

    The bases are judged on the ref that was opened, because one planted on a branch cannot be seen from main.

    Raises:
        InvalidTableStateError: The opened ref declares a base the catalog did not sanction.
        TableNotFoundError: No dataset is at `location`.
        TableBranchNotFoundError: The table has no such branch, or its creation has not finished.
        TableVersionNotFoundError: The branch holds no such version.
        ServiceUnavailableError: The store did not answer.
    """
    dataset = _open_ref(location, storage_options, table_id, version=version, branch=branch)
    require_sanctioned_bases(location, manifest_base_path_refs(dataset), judge=judge)
    return dataset


def open_resolved_dataset_unchecked(
    location: str, storage_options: StorageOptions, table_id: list[str], *, version: int | None = None, branch: str | None = None
) -> lance.LanceDataset:
    """`open_resolved_dataset` without the check of the bases. A door that reads rows must not call this.

    It is for doors on versions, tags and branches, by which an operator repairs a table that declares a bad base.
    """
    return _open_ref(location, storage_options, table_id, version=version, branch=branch)


def disarm_commit_path_cleanup(dataset: lance.LanceDataset, table_id: list[str]) -> lance.LanceDataset:
    """Remove any `lance.auto_cleanup.*` key from the ref `dataset` is on. Call it before every commit a door makes.

    Lance deletes old versions inside any commit whose new manifest holds those keys, past every hold on them. Removing
    the keys is a commit of its own, which deletes nothing (pylance 12).

    Returns:
        The same handle, moved to that commit when there was one.
    """
    removed = auto_cleanup.disarm(dataset)
    if removed:
        log.warning("auto_cleanup_disarmed_before_commit", extra={"table_id": list(table_id), "keys": removed, "version": dataset.version})
    return dataset


def disarm_every_ref(dataset: lance.LanceDataset, table_id: list[str]) -> lance.LanceDataset:
    """`disarm_commit_path_cleanup` on main and on the head of every branch, so `version/create` admits commits on each.

    When the branches cannot be listed, only main is disarmed and a warning is logged.
    """
    try:
        branches = list(dataset.branches.list() or {})
    except Exception as exc:  # noqa: BLE001 — the erasure this serves reports an unreadable branch list itself
        log.warning("disarm_branch_list_failed", extra={"table": "$".join(table_id), "error": str(exc)[:300]})
        branches = []
    for name in branches:
        disarm_commit_path_cleanup(dataset.checkout_version((name, None)), [*table_id, f"@{name}"])
    return disarm_commit_path_cleanup(dataset, table_id)


def open_location(location: str, storage_options: StorageOptions, *, version: int | None = None, branch: str | None = None) -> lance.LanceDataset:
    """Open the dataset at `location` on the branch and version named, raising pylance's own errors.

    Every base the manifest declares is opened with the same storage options, so with the catalog's own credential.
    """
    first = open_dataset(location, storage_options=storage_options.in_clear(), version=version if branch is None else None, session=shared_lance_session())
    return first if branch is None else first.checkout_version((branch, version))


def _open_ref(location: str, storage_options: StorageOptions, table_id: list[str], *, version: int | None, branch: str | None) -> lance.LanceDataset:
    """`open_location` with pylance's errors turned into the spec's.

    `version` is counted on `branch` when one is named: a branch numbers its versions apart from main. A commit through
    the returned handle lands on that branch.
    """
    if branch is None:
        return _open_main(location, storage_options, table_id, version=version)
    main = _open_main(location, storage_options, table_id, version=None)
    try:
        return open_location(location, storage_options, version=version, branch=branch)
    except (ValueError, OSError) as exc:
        error = _branch_checkout_error(
            main,
            table_id,
            branch,
            version=version,
            exc=exc,
            branch_holds_a_version=lambda: holds_a_version(branch_layout.ref_root(location, branch), storage_options),
        )
        if error is exc:
            raise
        raise error from exc


def _open_main(location: str, storage_options: StorageOptions, table_id: list[str], *, version: int | None) -> lance.LanceDataset:
    """Main at `location`, on `version` when one is named, with pylance's errors turned into the spec's.

    Raises:
        TableNotFoundError: No dataset is at the location.
        TableVersionNotFoundError: The dataset holds no such version.
        ServiceUnavailableError: The store did not answer.
    """
    try:
        return open_location(location, storage_options, version=version)
    except ValueError as exc:
        # pylance raises a bare ValueError for an outage, a missing version and a missing dataset. The outage is checked
        # first, or a live table would be answered as missing while the store is down.
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError(f"the object store did not answer opening table {'.'.join(table_id)}") from exc
        message = str(exc).lower()
        if version is not None and "_versions/" in message and ".manifest" in message:
            raise TableVersionNotFoundError(f"table version {version} was not found") from exc
        log.warning("table_has_no_readable_dataset", extra={"table": ".".join(table_id), "location": location})
        raise TableNotFoundError("table has no readable dataset at its declared location") from exc


class SegmentOverlap(BaseModel):
    """An index with a fragment covered by two of its segments, which Lance's format forbids.

    Lance commits such an index, and reading its statistics then makes the reader commit to the table over and over until
    it crashes (pylance 13).
    """

    model_config = ConfigDict(frozen=True)

    index: str
    #: The fragments covered twice, at most five of them.
    fragments: list[int]

    def describe(self) -> str:
        """The overlap in words, for a refusal."""
        return f"fragment(s) {self.fragments} of index {self.index!r} are covered by more than one of its segments"


def overlapping_segments(indices: Iterable[IndexDescription], *, judged: Collection[str] = frozenset()) -> SegmentOverlap | None:
    """The first index with a fragment covered by two of its segments, or `None`.

    Args:
        indices: What `LanceDataset.describe_indices` answers. Never read the statistics here (`SegmentOverlap`).
        judged: The uuids of segments an earlier version committed. An index holding only these is skipped.
    """
    for index in indices:
        if all(segment.uuid in judged for segment in index.segments):
            continue
        covered: set[int] = set()
        for segment in index.segments:
            if shared := sorted(covered.intersection(segment.fragment_ids)):
                return SegmentOverlap(index=index.name, fragments=shared[:5])
            covered.update(segment.fragment_ids)
    return None


class RegisteredDataset(BaseModel):
    """What the register door judges on a dataset, read in one open.

    Check `mixed` first: a pylance that refuses to open such a dataset leaves every other field unread, at its default.
    """

    #: Whether the data files have mixed file versions (reader flag 256).
    mixed: bool
    stable_row_ids: bool
    #: Every base the manifest declares.
    bases: list[BasePathRef] = Field(default_factory=list)
    #: The `lance.compaction.*` keys in the manifest's config.
    compaction_config: list[str] = Field(default_factory=list)
    #: What the dataset is a shallow clone of; `None` when it is no clone.
    clone: CloneReference | None = None
    #: Whether it holds a MemWAL index.
    mem_wal: bool = False
    #: The keys it holds that lock a table to a feature flag (`formats.FLAG_LOCKING_KEYS`).
    flag_locking: list[str] = Field(default_factory=list)
    #: Why maintenance would refuse the dataset for its feature flags; `None` when it would not.
    unmaintained: str | None = None
    index_overlap: SegmentOverlap | None = None


def registered_dataset_facts(location: str, storage_options: StorageOptions) -> RegisteredDataset | None:
    """What the register door judges on the dataset at `location`, or `None` when no dataset is there.

    Any other failure to open it raises pylance's own error, so a caller can refuse what it could not read.

    Raises:
        UnsupportedOperationError: pylance refuses to open the dataset over another feature flag than 256.
    """
    try:
        dataset = open_dataset(location, storage_options=storage_options.in_clear(), session=shared_lance_session())
    except (ValueError, OSError) as exc:
        refused = flags_from_open_error(exc)
        if refused is not None and mixes_data_file_versions(refused):
            return RegisteredDataset(mixed=True, stable_row_ids=False)
        if (unsupported := unsupported_features_from_open_error(exc)) is not None:
            raise UnsupportedOperationError(f"the catalog cannot serve the dataset at {location!r}: {unsupported}") from exc
        if reads_as_absent(exc):
            return None
        raise
    reader, writer = manifest_feature_flags(dataset)
    bases = manifest_base_path_refs(dataset)
    return RegisteredDataset(
        mixed=mixes_data_file_versions(reader),
        stable_row_ids=dataset.has_stable_row_ids,
        bases=bases,
        compaction_config=formats.compaction_config_keys(dataset.config()),
        clone=clone_reference(dataset) if any(ref.is_dataset_root for ref in bases) else None,
        mem_wal=dataset.mem_wal_index_details() is not None,
        flag_locking=formats.flag_locking_keys([*dataset.config(), *(dataset.schema.metadata or {})]),
        unmaintained=describe_gc_unsupported_flags(reader, writer),
        index_overlap=overlapping_segments(dataset.describe_indices()),
    )


def warn_if_mixed_file_versions(location: str, storage_options: StorageOptions, *, table: str) -> None:
    """Log a warning when an undropped table has mixed data file versions.

    Neither that nor a dataset it cannot read raises: a refused undrop would leave the table stuck in the trash.
    """
    try:
        facts = registered_dataset_facts(location, storage_options)
    except BaseException as exc:  # a panic in Lance's native code is no Exception
        if not is_fault(exc):
            raise
        log.warning("restored_table_flags_unreadable", extra={"table": table, "location": location, "error": str(exc)[:300]})
        return
    if facts is not None and facts.mixed:
        log.warning("restored_mixed_file_versions", extra={"table": table, "location": location})


#: The operations that answer a missing namespace; every other one answers a missing table.
_NAMESPACE_OPERATIONS: Final = (
    "create_namespace",
    "describe_namespace",
    "drop_namespace",
    "list_namespaces",
    "list_tables",
    "namespace_exists",
    "create_table",
    "create_empty_table",
    "declare_table",
    "register_table",
    "create_materialized_view",
)


class NoWarehouse(LanceNamespace):
    """The backend of a name whose first segment is no warehouse: every operation on it answers not found.

    Do not route such a name to the estate's own backend, where another object could answer for it.
    """

    @override
    def namespace_id(self) -> str:
        return "NoWarehouse"


def _the_namespace_is_absent(_self: NoWarehouse, request: BaseModel) -> NoReturn:
    raise NamespaceNotFoundError(f"namespace not found: {getattr(request, 'id', None)}")


def _the_table_is_absent(_self: NoWarehouse, request: BaseModel) -> NoReturn:
    raise TableNotFoundError(f"table not found: {getattr(request, 'id', None)}")


def _spec_operations() -> list[str]:
    """The names of the operations `LanceNamespace` declares."""
    return [name for name, _ in inspect.getmembers(LanceNamespace, inspect.isfunction) if not name.startswith("_") and name != "namespace_id"]


for _operation in _spec_operations():
    setattr(NoWarehouse, _operation, _the_namespace_is_absent if _operation in _NAMESPACE_OPERATIONS else _the_table_is_absent)

NO_WAREHOUSE: Final = NoWarehouse()
