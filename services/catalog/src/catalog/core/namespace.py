"""Backend namespace construction and dataset resolution.

The REST server is an adapter over a native ``LanceNamespace`` backend
(``DirectoryNamespace`` on the object store by default). ``open_resolved_dataset`` opens a
table at the location its door resolved with pylance — used by the data-plane service for
operations the native backend does not implement.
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
    connect,
)
from pydantic import BaseModel, ConfigDict, Field

from catalog.core import formats
from catalog.core.base_judge import BaseJudge, require_sanctioned_bases
from catalog.core.config import CatalogMaintenanceSettings, Settings, StorePlane, shared_lance_session
from catalog.core.store_endpoint import require_estate_store
from catalog.core.table_objects import holds_a_version
from lakehouse.lancekit import auto_cleanup, branch_layout
from lakehouse.lancekit.absence import reads_as_absent
from lakehouse.lancekit.features import BasePathRef, flags_from_open_error, manifest_base_path_refs, manifest_feature_flags, mixes_data_file_versions
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.process.supervision import is_fault
from lakehouse.records.clone_sources import CloneReference, clone_reference
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.outage import reads_as_store_outage


if TYPE_CHECKING:
    from lance.lance.indices import IndexDescription


log = logging.getLogger(__name__)


#: The ``lance_namespace.connect`` alias of the directory namespace the chart runs (``LANCE_REST_IMPL``).
_DIRECTORY = "dir"


def build_namespace(settings: Settings, *, plane: StorePlane = "metadata") -> LanceNamespace:
    """The estate-rooted namespace connection, its object-store calls bounded for ``plane`` (`CatalogReadBounds`).

    Built as every connection is (:func:`_connected`), on the process's shared Lance session.
    """
    return _connected(settings, settings.namespace_properties(plane=plane), root=settings.root)


def _connected(settings: Settings, properties: dict[str, str], *, root: str) -> LanceNamespace:
    """The connection ``properties`` describe, on the process's shared Lance session, with a store that did not answer as 503.

    ONE SESSION FOR EVERY CONNECTION: a directory namespace built without one opens its manifest table on a session of its
    own at Lance's default ceilings (`lance_docs/lance/guide/performance.md` § Metadata Cache, § Index Cache: 1 GiB and
    6 GiB). Measured on pylance 14.0.3: a create and three list-and-describe rounds through
    ``DirectoryNamespace(session=s)`` grew ``s.size_bytes()`` from 152 to 51,883, and the same through
    ``lance_namespace.connect("dir", ...)``, which constructs with properties alone, left it at 152.

    A STORE THAT WILL NOT ANSWER IS AN OUTAGE, NOT A BROKEN CATALOG, judged as every other store call is
    (:func:`lakehouse.problems.outage.reads_as_store_outage`). An answer the store gave is not one: measured on pylance
    14.0.3 against a moto server, a root in a bucket that does not exist raises ``LanceError(IO)`` carrying the store's
    ``404 Not Found``, which a retry will not clear, so it stays the fault it is. Which store reaches the log, not the
    caller: ``ns_errors`` redacts every 5xx detail, and an endpoint is an internal hostname.

    Raises:
        ServiceUnavailableError: The store did not answer the connection.
    """
    try:
        if settings.impl == _DIRECTORY:
            return DirectoryNamespace(session=shared_lance_session(), **properties)
        return connect(settings.impl, properties)
    except (OSError, ValueError) as exc:
        if not reads_as_store_outage(exc):
            raise
        log.warning("namespace_store_unreachable", extra={"root": root, "endpoint": settings.s3_endpoint, "error": str(exc)[:200]})
        raise ServiceUnavailableError(f"the object store for {root!r} is unreachable at {settings.s3_endpoint!r}") from exc


type _ConnectionKey = tuple[S3KeyPair, str, str | None, StorePlane]


class NamespaceConnections:
    """The catalog's native namespace connections: one per (root, endpoint, plane), under the key pair in force.

    A CONNECTION KEEPS THE PAIR IT WAS BUILT WITH ([[XC-082]]). Measured on pylance 13.0.0 over a moto
    server enforcing key ids: once its key is revoked, a `dir` connection built with it answers every call
    with the store's refusal, while a connection built with the new key works, as does an open through the
    same `lance.Session` the old key opened with. So a connection is keyed on the pair it was built with,
    and the first request after a rotation builds anew and drops what the old pair built.

    A CONNECTION IS SERVED ONLY WHILE IT IS YOUNGER THAN ``settings.connection_max_age_seconds`` ([[LH-251]]), then
    built again at the index's latest version: the reclaim tick removes ``__manifest`` versions a connection idle for
    longer could still be holding, and such a connection would never move past them.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._built: dict[_ConnectionKey, tuple[LanceNamespace, float]] = {}
        #: The key each connection was built under, for as long as anything holds the connection: a request keeps the
        #: connection it resolved after a rebuild has replaced it here, and finds its data twin through this.
        self._keys: weakref.WeakKeyDictionary[LanceNamespace, _ConnectionKey] = weakref.WeakKeyDictionary()
        #: One build at a time: building connects to the store. A held connection is read without it, and the map is
        #: replaced whole rather than changed in place, so a reader never sees it half-written.
        self._building = threading.Lock()

    def connection(self, settings: Settings, *, root: str | None = None, endpoint: str | None = None, plane: StorePlane = "metadata") -> LanceNamespace:
        """The connection rooted at ``root`` (the estate's own root when ``None``), built on first use and again once old.

        Blocking: building a connection reaches the store, so an async caller runs this in the threadpool.

        Raises:
            StoreCredentialUnavailableError: The store has not confirmed the catalog's pair within its TTL.
            UnsupportedOperationError: ``endpoint`` names a store other than the estate's.
            ServiceUnavailableError: A warehouse's store did not answer the connection.
        """
        pair = settings.s3_key_pair()
        key = (pair, root or settings.root, endpoint, plane)
        if (built := self._young(key, settings)) is not None:
            return built
        with self._building:
            if (built := self._young(key, settings)) is not None:
                return built
            built = build_namespace(settings, plane=plane) if root is None else build_namespace_for_root(settings, root, endpoint=endpoint, plane=plane)
            self._built = {**{held: entry for held, entry in self._built.items() if held[0] == pair}, key: (built, self._clock())}
            self._keys[built] = key
            return built

    def _young(self, key: _ConnectionKey, settings: CatalogMaintenanceSettings) -> LanceNamespace | None:
        """The connection built under ``key``, while it is younger than the age a connection is served for."""
        if (entry := self._built.get(key)) is None or self._clock() - entry[1] >= settings.connection_max_age_seconds:
            return None
        return entry[0]

    def data_twin(self, settings: Settings, metadata: LanceNamespace) -> LanceNamespace | None:
        """The data-plane connection to the root ``metadata`` reaches, or ``None`` when this did not build ``metadata``.

        Blocking, as :meth:`connection` is.
        """
        if (key := self._keys.get(metadata)) is None or key[3] != "metadata":
            return None
        _, root, endpoint, _ = key
        return self.connection(settings, root=None if root == settings.root else root, endpoint=endpoint, plane="data")


def build_namespace_for_root(settings: Settings, root_uri: str, *, endpoint: str | None = None, plane: StorePlane = "metadata") -> LanceNamespace:
    """A namespace backend rooted at ``root_uri`` instead of the default ``settings.root`` (#3-A).

    Same impl, endpoint and CREDENTIALS as the default connection. ``endpoint`` is the warehouse
    record's ([[LH-067]]), and it is JUDGED here rather than applied ([[LH-205]]): the connection carries
    the estate's own credential, so a record naming another store is refused before anything connects,
    or every open under that warehouse would sign toward a host a project admin chose. Every
    warehouse-rooted connection is built here, so this is the one place the refusal has to hold.

    Callers cache the result per (root, endpoint), so a corrected endpoint is judged again rather than
    served from the connection built before the correction.

    Raises:
        UnsupportedOperationError: ``endpoint`` names a store other than the estate's.
        ServiceUnavailableError: The estate's store did not answer the connection.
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
    """Classify a failed branch checkout, returning the exception the caller should raise.

    pylance reports both "no such branch" and "no such version ON that branch" as a bare
    ``ValueError``/``OSError`` whose text is a STORAGE PATH — ``Not found: <root>/tree/dev/_versions`` —
    so neither the class nor the message can be handed to a client: it answers 500 and publishes the
    bucket layout doing it. Discriminate by asking the dataset which branches exist (one extra read, on
    the failure path only) and mint the spec's own code: 22 ``TableBranchNotFound`` (404) for an unknown
    branch, ``TableVersionNotFound`` (404) when the branch is real but the pinned version is not.

    A branch whose reference stands and whose directory holds no committed version is one whose creation has not
    finished: pylance 15.0.0 writes the reference before it clones the source into the branch (``create_branch``,
    ``rust/lance/src/dataset.rs`` at v15.0.0), and lists it while it cannot be checked out. It answers 22 too, which is
    how Lance's own namespace-backed store reads a chain with no version yet
    (``rust/lance-table-runtime/src/namespace_manifest.rs`` at v15.0.0).

    A failure we cannot attribute — including one where listing branches ALSO fails — stays itself, so a
    genuine object-store outage is still a 5xx rather than "your branch is wrong".
    """
    try:
        known = set(dataset.branches.list() or {})
    except Exception:  # noqa: BLE001 - cannot discriminate; the original failure stands on its own
        return exc
    if branch not in known:
        return TableBranchNotFoundError(f"branch {branch!r} not found on table {'.'.join(table_id)}")
    if version is not None:
        return TableVersionNotFoundError(f"version {version} not found on branch {branch!r} of table {'.'.join(table_id)}")
    if not branch_holds_a_version():
        return TableBranchNotFoundError(f"branch {branch!r} of table {'.'.join(table_id)} holds no version: its creation has not finished")
    return exc


def open_resolved_dataset(
    location: str, storage_options: StorageOptions, table_id: list[str], *, judge: BaseJudge, version: int | None = None, branch: str | None = None
) -> lance.LanceDataset:
    """Open the table at the location a door resolved ``table_id`` to (ADR 0173 §7), on the ref named, refusing a base nothing sanctioned.

    THE CHECKED OPEN ([[LH-279]]): the handle's own ``base_paths`` — the ref actually opened, after the
    version pin and the branch checkout, read in memory at no request — are judged by ``judge``, the caller's
    (:func:`catalog.core.base_judge.require_sanctioned_bases`), which raises ``InvalidTableStateError``
    (code 19) for a base that is not the table's own and not recorded. A branch is judged
    as well as main: a base planted on ``tree/<b>`` is invisible from main (lh279 m7).

    Every door that reads or writes a table's ROWS opens through here. A door that reads or changes only
    its version and ref metadata — the repairs an operator needs on exactly such a table — opens through
    :func:`open_resolved_dataset_unchecked`.

    Raises:
        InvalidTableStateError: The opened ref declares a base the catalog did not sanction.
    """
    dataset = _open_ref(location, storage_options, table_id, version=version, branch=branch)
    require_sanctioned_bases(location, manifest_base_path_refs(dataset), judge=judge)
    return dataset


def open_resolved_dataset_unchecked(
    location: str, storage_options: StorageOptions, table_id: list[str], *, version: int | None = None, branch: str | None = None
) -> lance.LanceDataset:
    """:func:`open_resolved_dataset` WITHOUT the base judge — for a door that reads no row through the handle.

    Describing a version, listing versions, tags and branches, restoring and deleting them are how an
    operator sees and repairs a table whose manifest declares a base nobody sanctioned; refusing them
    would leave no way out but a drop. None of them reads a data file, so none of them reads through the
    base, and a door that does read rows must not call this.
    """
    return _open_ref(location, storage_options, table_id, version=version, branch=branch)


def disarm_commit_path_cleanup(dataset: lance.LanceDataset, table_id: list[str]) -> lance.LanceDataset:
    """Remove any ``lance.auto_cleanup.*`` key from the ref ``dataset`` is on, BEFORE a door commits on it ([[LH-245]]).

    Lance deletes versions inside the commit whose resulting manifest carries those keys, under whoever
    commits and past every hold (:mod:`lakehouse.lancekit.auto_cleanup`). Measured on pylance 12.0.0: the
    hook reads the manifest the commit PRODUCES, so a config-only commit that drops the keys deletes nothing
    and the door's own commit, rebased onto it, deletes nothing either. So an armed table — armed by a manifest no
    committing door wrote, a registered table's or one put with the store's root, since every door refuses the keys
    a commit would bring — is disarmed by its next door commit, whether or not the sweep has reached it.

    Returns the same handle, advanced in place to the disarm commit when there was one, so the door commits
    through it and reports the version its own operation made.
    """
    removed = auto_cleanup.disarm(dataset)
    if removed:
        log.warning("auto_cleanup_disarmed_before_commit", extra={"table_id": list(table_id), "keys": removed, "version": dataset.version})
    return dataset


def disarm_every_ref(dataset: lance.LanceDataset, table_id: list[str]) -> lance.LanceDataset:
    """:func:`disarm_commit_path_cleanup` on main and on every branch head, so commits on any of them are admitted.

    The erasure door runs it before it records an obligation: the bring-your-own job then deletes, compacts and drops
    indexes on every ref, and `version/create` refuses a commit whose manifest config arms Lance's auto-cleanup, which
    would reclaim behind the obligation's retention window. A branch list that cannot be read disarms main only; the
    verification reports the branches it could not reach on its own.
    """
    try:
        branches = list(dataset.branches.list() or {})
    except Exception as exc:  # noqa: BLE001 — the erasure's verification reports an unreadable branch list as its own surface
        log.warning("disarm_branch_list_failed", extra={"table": "$".join(table_id), "error": str(exc)[:300]})
        branches = []
    for name in branches:
        disarm_commit_path_cleanup(dataset.checkout_version((name, None)), [*table_id, f"@{name}"])
    return disarm_commit_path_cleanup(dataset, table_id)


def open_location(location: str, storage_options: StorageOptions, *, version: int | None = None, branch: str | None = None) -> lance.LanceDataset:
    """Open the dataset at ``location`` on the ref named, on the shared session.

    Every base a manifest declares opens under the same options as its root, Lance's default (``lance_docs/lance/guide/object_store.md``
    § Per-Base Configuration: "every base inherits the unscoped options"): a data base on the estate's store is part of
    its table's storage, reached under the catalog's own identity as the root is ([[LH-286]]).

    Raises whatever pylance raises, which every caller translates into the spec's codes (:func:`_open_ref`,
    :func:`catalog.core.vending.dataset_facts`).
    """
    first = open_dataset(location, storage_options=storage_options.in_clear(), version=None if branch else version, session=shared_lance_session())
    return first.checkout_version((branch, version)) if branch else first


def _open_ref(location: str, storage_options: StorageOptions, table_id: list[str], *, version: int | None, branch: str | None) -> lance.LanceDataset:
    """:func:`open_location`, with pylance's bare failures translated into the spec's codes.

    A named branch is a whole parallel dataset under ``tree/{branch}/`` with its own version history, and
    ``lance.dataset(uri)`` opens ONLY main, so a branch is reached through
    ``checkout_version((branch, version))`` — pylance's own branch reference, the same tuple form
    ``tables.refs._tag_reference`` uses — and the handle it returns is WRITABLE: schema evolution through
    it commits to the branch and leaves main at its version. ``version`` pins within whichever ref is
    selected (branch-local numbering when a branch is named).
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
    """Main at ``location``, on ``version`` when one is named, with pylance's bare failures as the spec's codes: what a
    read of main answers, and what a read of a branch answers when the table itself is not there to branch from.

    Raises:
        TableNotFoundError: No dataset is at the location.
        TableVersionNotFoundError: The dataset is there and holds no such version.
        ServiceUnavailableError: The object store did not answer the open.
    """
    try:
        return open_location(location, storage_options, version=version)
    except ValueError as exc:
        # pylance raises a bare ValueError for BOTH "no dataset here" and "no such version", and
        # letting either through answered 500 — which says "the catalog is broken" when the catalog
        # is fine. Measured live: a table registered at a retired warehouse 500'd every publish,
        # sending whoever was on call to the wrong system.
        #
        # The two are DIFFERENT facts and keep different codes: a missing version is
        # `TableVersionNotFoundError` (the table is fine, that version is not), a missing dataset
        # is `TableNotFoundError` — the same error this function raises when the registration names
        # no location at all, found one step later. The location rides the message, because knowing
        # the table is missing does not tell anyone which bucket to go and look at.
        # A STORE THAT DID NOT ANSWER IS NEITHER. It arrives as the same bare ValueError, and read as
        # absence it tells the caller a live table is missing whenever the store is down ([[LH-247]]).
        if reads_as_store_outage(exc):
            raise ServiceUnavailableError(f"the object store did not answer opening table {'.'.join(table_id)}") from exc
        message = str(exc).lower()
        if version is not None and "_versions/" in message and ".manifest" in message:
            raise TableVersionNotFoundError(f"table version {version} was not found") from exc
        raise TableNotFoundError(f"table has no readable dataset at its declared location ({location!r})") from exc


class SegmentOverlap(BaseModel):
    """An index two of whose segments cover one fragment, which the format forbids: each segment covers a disjoint
    subset of fragments (`lance_docs/lance/format/index/index.md:54`).

    Measured on pylance 13.0.0, Lance commits such an index, and a read of its statistics then migrates the table from
    the reader, 472 commits before the process crashed.
    """

    model_config = ConfigDict(frozen=True)

    index: str
    #: The fragments two of its segments both cover, at most five.
    fragments: list[int]

    def describe(self) -> str:
        """The overlap in words, for a refusal to name."""
        return f"fragment(s) {self.fragments} of index {self.index!r} are covered by more than one of its segments"


def overlapping_segments(indices: Iterable[IndexDescription], *, judged: Collection[str] = frozenset()) -> SegmentOverlap | None:
    """The first index two of whose segments cover one fragment; ``None`` when every index's segments are disjoint.

    Read off the manifest alone (``LanceDataset.describe_indices``), so it opens no index and reads no statistics.

    Args:
        indices: The indices a dataset describes.
        judged: The uuids of segments an earlier version committed, judged then; an index all of whose segments are
            among them is not judged again.

    Returns:
        The first overlap found, or ``None``.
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
    """What the register door judges on a dataset it attached, read from ONE open."""

    #: Reader flag 256 (mixed data file versions) is set.
    mixed: bool
    #: The dataset tracks stable row ids (`has_stable_row_ids`). Unread, and False, when the open itself
    #: was refused over flag 256, which the door refuses first.
    stable_row_ids: bool
    #: Every base the manifest declares. Empty when the open itself was refused over flag 256, which
    #: the door refuses before it looks at a base.
    bases: list[BasePathRef] = Field(default_factory=list)
    #: The ``lance.compaction.*`` keys its manifest config carries ([[LH-538]]). Empty when the open was refused over flag
    #: 256, which the door refuses first.
    compaction_config: list[str] = Field(default_factory=list)
    #: What the dataset's first transaction says it is a shallow clone of, read only when it declares a dataset-root
    #: base (ADR 0198 §1); ``None`` otherwise.
    clone: CloneReference | None = None
    #: It carries a MemWAL (Lance's ``mem_wal_index_details()``). False when the open was refused over flag 256, which the
    #: door refuses first.
    mem_wal: bool = False
    #: The config and schema metadata keys it carries that lock a table to a feature flag
    #: (:data:`catalog.core.formats.FLAG_LOCKING_KEYS`). Empty when the open was refused over flag 256.
    flag_locking: list[str] = Field(default_factory=list)
    #: An index two of whose segments cover one fragment; ``None`` when there is none, or the open was refused over flag
    #: 256.
    index_overlap: SegmentOverlap | None = None


def registered_dataset_facts(location: str, storage_options: StorageOptions) -> RegisteredDataset | None:
    """The flags and declared bases of the dataset at ``location``; ``None`` when no dataset is there.

    A pylance that refuses the open over flag 256 answers ``mixed=True``, because 11 and older cannot
    open such a table and 12 opens it; either way the fact is the same. Any other failed open raises
    unchanged, so a caller that has to fail closed can.
    """
    try:
        dataset = open_dataset(location, storage_options=storage_options.in_clear(), session=shared_lance_session())
    except (ValueError, OSError) as exc:
        refused = flags_from_open_error(exc)
        if refused is not None and mixes_data_file_versions(refused):
            return RegisteredDataset(mixed=True, stable_row_ids=False)
        if refused is None and reads_as_absent(exc):
            return None
        raise
    reader, _writer = manifest_feature_flags(dataset)
    bases = manifest_base_path_refs(dataset)
    return RegisteredDataset(
        mixed=mixes_data_file_versions(reader),
        stable_row_ids=dataset.has_stable_row_ids,
        bases=bases,
        compaction_config=formats.compaction_config_keys(dataset.config()),
        clone=clone_reference(dataset) if any(ref.is_dataset_root for ref in bases) else None,
        mem_wal=dataset.mem_wal_index_details() is not None,
        flag_locking=formats.flag_locking_keys([*dataset.config(), *(dataset.schema.metadata or {})]),
        index_overlap=overlapping_segments(dataset.describe_indices()),
    )


def warn_if_mixed_file_versions(location: str, storage_options: StorageOptions, *, table: str) -> None:
    """Log a WARN when a table the catalog re-registers carries reader flag 256. Never raises.

    An undrop restores a table the catalog already governed, so refusing it would strand the table in
    the trash with its bytes intact. The public register door refuses the same dataset instead.
    """
    try:
        facts = registered_dataset_facts(location, storage_options)
    except BaseException as exc:  # noqa: BLE001 — a restore is never failed over a flag read, a native panic too
        if not is_fault(exc):
            raise
        log.warning("restored_table_flags_unreadable", extra={"table": table, "location": location, "error": str(exc)[:300]})
        return
    if facts is not None and facts.mixed:
        log.warning("restored_mixed_file_versions", extra={"table": table, "location": location})


#: The operations whose request names a namespace, or a table to make in one: on no warehouse the namespace is absent.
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
    """The catalog of a name whose first segment is no warehouse ([[LH-593]]): it holds nothing, and nothing is made in it.

    Every namespace operation answers the spec's NamespaceNotFound and every table operation its TableNotFound, so a
    door answers such a name as absent. Routing it to the estate's own catalog instead would let a row standing there
    under that segment answer for it.
    """

    @override
    def namespace_id(self) -> str:
        return "NoWarehouse"


def _the_namespace_is_absent(_self: NoWarehouse, request: BaseModel) -> NoReturn:
    raise NamespaceNotFoundError(f"namespace not found: {getattr(request, 'id', None)}")


def _the_table_is_absent(_self: NoWarehouse, request: BaseModel) -> NoReturn:
    raise TableNotFoundError(f"table not found: {getattr(request, 'id', None)}")


def _spec_operations() -> list[str]:
    """Every operation the namespace interface declares, by name."""
    return [name for name, _ in inspect.getmembers(LanceNamespace, inspect.isfunction) if not name.startswith("_") and name != "namespace_id"]


for _operation in _spec_operations():
    setattr(NoWarehouse, _operation, _the_namespace_is_absent if _operation in _NAMESPACE_OPERATIONS else _the_table_is_absent)

#: The one such catalog: it has no state.
NO_WAREHOUSE: Final = NoWarehouse()
