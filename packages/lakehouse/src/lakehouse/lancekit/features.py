"""The Lance feature flags a manifest carries, and the refusal of a table that sets one this code does not support.

A reader checks the reader flags and a writer both fields (`lance_docs/lance/format/table/versioning.md`), so a scan
that writes nothing asks about the reader field alone. An unknown flag is refused: compacting a shallow clone, for one,
gives it a full copy of its source's rows. A refusal is counted on its own, because a table no pass maintains grows
without a limit.
"""

import logging
import re
from typing import TYPE_CHECKING, Final, Protocol

from pydantic import BaseModel, ConfigDict, Field

from lakehouse.lancekit import manifest_wire


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence


__all__ = [
    "CREATE_FILE_VERSION",
    "CREATE_FORMAT",
    "DATA_STORAGE_VERSION_KEY",
    "FLAG_BASE_PATHS",
    "FLAG_BTREE_KEY_LAYOUT",
    "FLAG_COVERED_INDEX_METADATA",
    "FLAG_DELETION_FILES",
    "FLAG_DELETION_FILE_PATHS",
    "FLAG_DISABLE_TRANSACTION_FILE",
    "FLAG_FRAGMENT_REUSE_INDEX",
    "FLAG_FRAGMENT_TREE",
    "FLAG_FRAG_REUSE_WITH_STABLE_ROW_IDS",
    "FLAG_INDEPENDENT_COVERING_FIELDS",
    "FLAG_INLINE_DELETIONS",
    "FLAG_LOCAL_FRAGMENT_ALIASES",
    "FLAG_MANAGED_BLOBS",
    "FLAG_MIXED_DATA_FILE_VERSIONS",
    "FLAG_NON_REUSABLE_FIELD_IDS",
    "FLAG_OBJECT_METADATA",
    "FLAG_ROW_ADDR_INDICES",
    "FLAG_SPILLED_ROW_LINEAGE",
    "FLAG_STABLE_ROW_IDS",
    "FLAG_TABLE_CONFIG",
    "FLAG_UNSTABLE_DATA_OVERLAY_FILES",
    "FLAG_USE_V2_FORMAT_DEPRECATED",
    "FLAG_ZONE_WRITE_SEEDS",
    "STABLE_ROW_IDS_KEY",
    "SUPPORTED",
    "SUPPORTED_FOR_GC",
    "BaseEvidence",
    "BasePathRef",
    "CompactionBases",
    "DatasetRootProbe",
    "FormattedDataset",
    "FragmentCarrier",
    "ManifestCarrier",
    "TableFileFormat",
    "VersionedDataFile",
    "data_file_base_paths",
    "describe_compaction_unsupported_flags",
    "describe_foreign_data_file_versions",
    "describe_gc_unsupported_flags",
    "describe_read_unsupported_flags",
    "describe_unsupported_flags",
    "flags_from_open_error",
    "gather_compaction_bases",
    "manages_blobs",
    "manifest_base_path_refs",
    "manifest_feature_flags",
    "mixes_data_file_versions",
    "table_file_format",
    "unsupported_features",
    "unsupported_features_from_open_error",
    "unsupported_read_flags",
]


log = logging.getLogger(__name__)


class _SerializedManifestHandle(Protocol):
    def serialized_manifest(self) -> bytes: ...


class ManifestCarrier(Protocol):
    """The part of a `lance.LanceDataset` that gives its manifest's bytes."""

    @property
    def _ds(self) -> _SerializedManifestHandle: ...


class _DataFileHandle(Protocol):
    @property
    def base_id(self) -> int | None: ...


class _FragmentHandle(Protocol):
    def data_files(self) -> Sequence[_DataFileHandle]: ...


class VersionedDataFile(Protocol):
    """A data file's format version, as `lance.fragment.DataFile` gives it."""

    @property
    def file_major_version(self) -> int: ...

    @property
    def file_minor_version(self) -> int: ...


class FragmentCarrier(ManifestCarrier, Protocol):
    """A `ManifestCarrier` that also lists its fragments."""

    def get_fragments(self) -> Sequence[_FragmentHandle]: ...


#: Whether a Lance dataset is rooted at a path, answered by the object store.
type DatasetRootProbe = Callable[[str], bool]


#: The flags of `lance_docs/lance/format/table/versioning.md`, Current Feature Flags. A flag named here is not thereby
#: supported: the name only makes a refusal readable. `SUPPORTED` decides.
FLAG_DELETION_FILES = 1
FLAG_STABLE_ROW_IDS = 2
FLAG_USE_V2_FORMAT_DEPRECATED = 4
#: Set in the writer field only.
FLAG_TABLE_CONFIG = 8
#: The dataset spans other roots: a shallow clone, or a table with an external base.
FLAG_BASE_PATHS = 16
#: Set in the writer field only.
FLAG_DISABLE_TRANSACTION_FILE = 32
#: New cell values are in `data/overlay-<uuid>.lance`, named by `DataFragment.overlays` and not by `data_files()`.
FLAG_UNSTABLE_DATA_OVERLAY_FILES = 64
#: No operation removes it once set.
FLAG_COVERED_INDEX_METADATA = 128
#: The table's data files are at different versions. No operation removes the flag once set.
FLAG_MIXED_DATA_FILE_VERSIONS = 256
FLAG_FRAG_REUSE_WITH_STABLE_ROW_IDS = 512
FLAG_FRAGMENT_REUSE_INDEX = 1024
FLAG_SPILLED_ROW_LINEAGE = 2048
FLAG_FRAGMENT_TREE = 4096
FLAG_INDEPENDENT_COVERING_FIELDS = 8192
#: Rows can point straight at blob objects, so a file that no fragment names may still be live
#: (`lance_docs/lance/format/table/blob.md`). Ask `manages_blobs` before deleting such a file.
FLAG_MANAGED_BLOBS = 16384
#: Set in the writer field only. New field ids are allocated above the manifest's `max_allocated_field_id`.
FLAG_NON_REUSABLE_FIELD_IDS = 32768
FLAG_ZONE_WRITE_SEEDS = 65536
FLAG_OBJECT_METADATA = 131072
#: Set in the writer field only, by pylance 15.0.0 on every scalar index of a table with stable row ids. The index stores
#: row addresses, which an older writer would read as row ids. Compaction and version cleanup keep such an index correct
#: on pylance 15.0.0.
FLAG_ROW_ADDR_INDICES = 262144
FLAG_INLINE_DELETIONS = 524288
FLAG_LOCAL_FRAGMENT_ALIASES = 1048576
#: A fragment names its deletion file by `DeletionFile.path` and not by its fragment id.
FLAG_DELETION_FILE_PATHS = 2097152
FLAG_BTREE_KEY_LAYOUT = 4194304

#: The flags compaction, version cleanup and the orphan scan all handle. Add one only after checking each of the three on
#: a real dataset that sets it.
SUPPORTED = FLAG_DELETION_FILES | FLAG_STABLE_ROW_IDS | FLAG_USE_V2_FORMAT_DEPRECATED | FLAG_TABLE_CONFIG | FLAG_ROW_ADDR_INDICES

#: The flags for operations that touch only the dataset's own root: `cleanup_old_versions`, `delete_config_keys` and
#: `optimize_indices`. They leave a base's files alone (measured on pylance 9.0.0), so `base_paths` is allowed.
#:
#: Do not add `base_paths` to `SUPPORTED`. The orphan scan would report files under another root as garbage, and compaction
#: would copy a clone's shared data into its own root.
SUPPORTED_FOR_GC = SUPPORTED | FLAG_BASE_PATHS

_FLAG_NAMES: Final = frozendict(
    {
        FLAG_DELETION_FILES: "deletion files",
        FLAG_STABLE_ROW_IDS: "stable row ids",
        FLAG_USE_V2_FORMAT_DEPRECATED: "v2 format (deprecated)",
        FLAG_TABLE_CONFIG: "table config",
        FLAG_BASE_PATHS: "base_paths (shallow clone / multi-base)",
        FLAG_DISABLE_TRANSACTION_FILE: "disable_transaction_file (writer-required only)",
        FLAG_UNSTABLE_DATA_OVERLAY_FILES: "data overlays",
        FLAG_COVERED_INDEX_METADATA: "covered index metadata (sticky)",
        FLAG_MIXED_DATA_FILE_VERSIONS: "mixed data file versions",
        FLAG_FRAG_REUSE_WITH_STABLE_ROW_IDS: "fragment reuse with stable row ids",
        FLAG_FRAGMENT_REUSE_INDEX: "fragment reuse index",
        FLAG_SPILLED_ROW_LINEAGE: "spilled row lineage (unstable)",
        FLAG_FRAGMENT_TREE: "fragment tree (reserved)",
        FLAG_INDEPENDENT_COVERING_FIELDS: "independent covering fields",
        FLAG_MANAGED_BLOBS: "managed blobs",
        FLAG_NON_REUSABLE_FIELD_IDS: "non-reusable field ids (writer-required only)",
        FLAG_ZONE_WRITE_SEEDS: "zone write seeds",
        FLAG_OBJECT_METADATA: "object metadata (writer-required only)",
        FLAG_ROW_ADDR_INDICES: "row address indices (writer-required only)",
        FLAG_INLINE_DELETIONS: "inline deletions",
        FLAG_LOCAL_FRAGMENT_ALIASES: "local fragment aliases",
        FLAG_DELETION_FILE_PATHS: "deletion file paths",
        FLAG_BTREE_KEY_LAYOUT: "btree key layout (reserved, writer-required only)",
    }
)

#: Field numbers of the manifest protobuf.
_MANIFEST_READER_FLAGS_FIELD = 9
_MANIFEST_WRITER_FLAGS_FIELD = 10

#: What pylance says when it refuses to open a dataset for its flags, followed by `Flags: 127` (pylance 14.0.3). Match the
#: sentence, since any other error may contain `Flags:` too.
_OPEN_REFUSAL = "cannot be read by this version of Lance"
_OPEN_REFUSAL_FLAGS = re.compile(re.escape(_OPEN_REFUSAL) + r".*?Flags:\s*(\d+)", re.DOTALL)


def manifest_feature_flags(ds: ManifestCarrier) -> tuple[int, int]:
    """The dataset's reader flags and writer flags, read from its manifest's bytes because pylance exposes neither.

    Raises:
        ManifestWireError: The manifest does not parse. Treat it as a refusal: `(0, 0)` would pass every check here.
    """
    blob: bytes = ds._ds.serialized_manifest()  # noqa: SLF001 — pylance's own __reduce__ path uses it
    reader = manifest_wire.varint_field(blob, _MANIFEST_READER_FLAGS_FIELD) or 0
    writer = manifest_wire.varint_field(blob, _MANIFEST_WRITER_FLAGS_FIELD) or 0
    return reader, writer


class BasePathRef(BaseModel):
    """One base a manifest declares.

    `is_dataset_root` is only what the writer said: `add_bases` records whatever its caller passes, so a live dataset's
    root can be declared as a plain prefix.
    """

    path: str
    is_dataset_root: bool = False
    #: The manifest's alias for the base, `None` when the writer gave none.
    name: str | None = None


#: The keys DescribeTable answers a table's file format under. No caller may write a `rask.*` key, so they cannot be
#: confused with the table's own metadata.
DATA_STORAGE_VERSION_KEY: Final = "rask.data_storage_version"
STABLE_ROW_IDS_KEY: Final = "rask.stable_row_ids"


class FormattedDataset(Protocol):
    """The part of a `lance.LanceDataset` that gives its file format."""

    @property
    def data_storage_version(self) -> str: ...

    @property
    def has_stable_row_ids(self) -> bool: ...


class TableFileFormat(BaseModel):
    """The data file version and row id setting that a writer's files must match."""

    model_config = ConfigDict(frozen=True)

    data_storage_version: str
    stable_row_ids: bool

    def as_metadata(self) -> dict[str, str]:
        """The two values as DescribeTable's detailed `metadata` answers them."""
        return {DATA_STORAGE_VERSION_KEY: self.data_storage_version, STABLE_ROW_IDS_KEY: "true" if self.stable_row_ids else "false"}


#: The format the catalog creates every table at. A table's first committed version must have it too, since pylance sets
#: both only at create.
CREATE_FILE_VERSION: Final = "2.2"
CREATE_FORMAT: Final = TableFileFormat(data_storage_version=CREATE_FILE_VERSION, stable_row_ids=True)


def table_file_format(ds: FormattedDataset) -> TableFileFormat:
    """The file format of the version `ds` is open at."""
    return TableFileFormat(data_storage_version=ds.data_storage_version, stable_row_ids=ds.has_stable_row_ids)


def manifest_base_path_refs(ds: ManifestCarrier) -> list[BasePathRef]:
    """Every base the dataset declares, from pylance's `base_paths()`. A base without a path is left out."""
    accessor = getattr(ds, "base_paths", None)
    if accessor is None:
        return []
    return [
        BasePathRef(path=str(base.path), is_dataset_root=bool(base.is_dataset_root), name=getattr(base, "name", None) or None)
        for base in accessor().values()
        if str(getattr(base, "path", "") or "")
    ]


def unsupported_features(ds: ManifestCarrier) -> str | None:
    """Why a pass that only reads must refuse this dataset, or `None`."""
    reader, writer = manifest_feature_flags(ds)
    return unsupported_read_flags(reader=reader, writer=writer)


def describe_unsupported_flags(reader: int, writer: int) -> str | None:
    """Why a dataset with these flags must be refused, or `None`. It refuses `base_paths` in every form.

    This is the strictest check, for a write such as a client's commit. Compaction asks
    `describe_compaction_unsupported_flags`, version cleanup and index work ask `describe_gc_unsupported_flags`, and a
    pass that only reads asks `describe_read_unsupported_flags`.
    """
    unknown = (reader | writer) & ~SUPPORTED
    if not unknown:
        return None
    return f"unsupported manifest feature flags: {_named(unknown)} (reader={reader}, writer={writer})"


def describe_read_unsupported_flags(reader: int) -> str | None:
    """Why a pass that only reads must refuse a dataset with these reader flags, or `None`."""
    unknown = reader & ~SUPPORTED
    if not unknown:
        return None
    return f"unsupported manifest reader feature flags: {_named(unknown)} (reader={reader})"


def unsupported_read_flags(*, reader: int, writer: int) -> str | None:
    """`describe_read_unsupported_flags` for a caller that holds both fields; `writer` is ignored."""
    del writer
    return describe_read_unsupported_flags(reader)


def describe_foreign_data_file_versions(table_version: str, data_files: Iterable[VersionedDataFile]) -> str | None:
    """Why committing `data_files` to a table at `table_version` would mix file versions, or `None`.

    pylance 12 to 14 commit such a set and stamp flag 256, which nothing removes and which stops maintenance of the table.
    Files of the legacy V1 format are not judged, because Lance itself refuses to mix V1 and V2.

    Args:
        table_version: The table's `data_storage_version` at the version the commit reads.
        data_files: Every data file the commit would add.

    Raises:
        TypeError: `table_version` is not a string.
    """
    if not isinstance(table_version, str):
        raise TypeError(f"table_version must be a str, got {type(table_version).__name__}: {table_version!r}")
    major, _, minor = table_version.partition(".")
    if not (major.isdigit() and minor.isdigit()):
        return f"the table's data_storage_version {table_version!r} is unreadable, so its data files cannot be judged"
    declared = (int(major), int(minor))
    if declared[0] < 2:
        return None
    versions = {_format_version(f.file_major_version, f.file_minor_version) for f in data_files}
    foreign = sorted({v for v in versions if v[0] >= 2} - {declared})
    if not foreign:
        return None
    named = ", ".join(f"{a}.{b}" for a, b in foreign)
    unknown = [v for v in foreign if v not in _LANCE_V2_FILE_VERSIONS]
    if unknown:
        return (
            f"data files at {', '.join(f'{a}.{b}' for a, b in unknown)}, which is not a Lance file format version "
            "(lance_docs/lance/format/file/versioning.md, Versioning)"
        )
    return (
        f"data files at {named} under a table whose data_storage_version is {table_version}: committing them would set "
        f"reader flag {FLAG_MIXED_DATA_FILE_VERSIONS} (mixed data file versions), which no operation removes"
    )


#: The V2 file format versions Lance defines (`lance_docs/lance/format/file/versioning.md`; 2.3 is unstable).
_LANCE_V2_FILE_VERSIONS: Final = frozenset({(2, 0), (2, 1), (2, 2), (2, 3)})


def _format_version(major: int, minor: int) -> tuple[int, int]:
    """A data file's format version as Lance reads it, where `(0, 3)` is 2.0."""
    return (2, 0) if (major, minor) == (0, 3) else (major, minor)


def manages_blobs(reader: int, writer: int) -> bool:
    """Whether the flags activate managed blobs. One field is enough, though a valid manifest sets both."""
    return bool((reader | writer) & FLAG_MANAGED_BLOBS)


def mixes_data_file_versions(reader: int) -> bool:
    """Whether the reader flags say the table's data files are at different versions."""
    return bool(reader & FLAG_MIXED_DATA_FILE_VERSIONS)


def flags_from_open_error(exc: BaseException) -> int | None:
    """The feature flags pylance named when it refused to open a dataset, or `None` if it named none."""
    match = _OPEN_REFUSAL_FLAGS.search(str(exc))
    return int(match.group(1)) if match else None


class BaseEvidence(BaseModel):
    """One declared base, as the manifest describes it and as the object store does."""

    path: str
    #: What the manifest says (`BasePathRef.is_dataset_root`).
    declares_dataset_root: bool = False
    #: Whether the store holds `<path>/_versions/`; `None` when it could not be asked, which is a refusal.
    probed_dataset_root: bool | None = None
    #: Whether the store refused the question because this process's credential does not cover the base.
    probe_denied: bool = False


class CompactionBases(BaseModel):
    """What could be observed about a dataset's bases, to decide whether compacting it would copy another root's data.

    All three readings are needed. The manifest can declare a live dataset's root as a plain prefix, which the probe
    catches. A table written with `target_bases` has its own data files under a base that is no dataset root at all, which
    only `data_resolves_through_a_base` catches.
    """

    #: Every base the manifest declares. Empty on a dataset that sets the flag is a refusal.
    bases: list[BaseEvidence] = Field(default_factory=list)
    #: Whether any data file of the dataset is under a base; `None` when the fragments could not be read, a refusal.
    data_resolves_through_a_base: bool | None = None


#: The bases already logged as denied by this process.
_REPORTED_BASE_DENIALS: set[str] = set()


def gather_compaction_bases(ds: FragmentCarrier, probe: DatasetRootProbe) -> CompactionBases:
    """The evidence `describe_compaction_unsupported_flags` weighs, from an open dataset and one `probe` of each base.

    It never raises. A read that fails is logged and recorded as unknown, which the check then refuses.
    """
    bases: list[BaseEvidence] = []
    try:
        refs = manifest_base_path_refs(ds)
    except Exception:
        log.warning("compaction_base_paths_unreadable", exc_info=True)
        refs = []
    for ref in refs:
        denied = False
        try:
            probed: bool | None = probe(ref.path)
        except Exception as exc:  # noqa: BLE001 — unknown is the refusal; _log_probe_failure logs it, with exc_info unless a denial
            denied = _log_probe_failure(ref.path, exc)
            probed = None
        bases.append(BaseEvidence(path=ref.path, declares_dataset_root=ref.is_dataset_root, probed_dataset_root=probed, probe_denied=denied))
    try:
        resolves: bool | None = any(file.base_id is not None for fragment in ds.get_fragments() for file in fragment.data_files())
    except Exception:
        log.warning("compaction_fragment_read_failed", exc_info=True)
        resolves = None
    return CompactionBases(bases=bases, data_resolves_through_a_base=resolves)


def _log_probe_failure(path: str, exc: Exception) -> bool:
    """Log the failed probe of a base, and return whether it was a permission denial.

    A denial is logged once per base, because the same credential gets the same answer every time.
    """
    denied = _is_permission_denial(exc)
    if denied:
        if path not in _REPORTED_BASE_DENIALS:
            _REPORTED_BASE_DENIALS.add(path)
            log.warning("compaction_base_probe_denied", extra={"base": path, "denied": True})
    else:
        log.warning("compaction_base_probe_failed", extra={"base": path, "denied": False}, exc_info=exc)
    return denied


def data_file_base_paths(ds: FragmentCarrier) -> set[str]:
    """The path of every base that some data file of `ds` is under.

    Raises:
        TypeError: `ds` cannot say which bases it declares.
        ValueError: A data file names a base the manifest does not declare.
    """
    through = {file.base_id for fragment in ds.get_fragments() for file in fragment.data_files() if file.base_id is not None}
    if not through:
        return set()
    accessor = getattr(ds, "base_paths", None)
    if accessor is None:
        raise TypeError(f"{type(ds).__name__} cannot map the bases {sorted(through)} its data files name")
    declared = {int(base_id): str(base.path) for base_id, base in accessor().items()}
    if undeclared := through - declared.keys():
        raise ValueError(f"data files name bases {sorted(undeclared)} the manifest does not declare")
    return {declared[base_id] for base_id in through}


#: What an object store says when it refuses the credential. `pyarrow.fs` gives only the message.
_DENIAL_MARKERS: Final = ("ACCESS_DENIED", "AccessDenied", "403 Forbidden", "InvalidAccessKeyId", "SignatureDoesNotMatch")


def _is_permission_denial(exc: BaseException) -> bool:
    return any(marker in str(exc) for marker in _DENIAL_MARKERS)


def describe_compaction_unsupported_flags(reader: int, writer: int, bases: CompactionBases | None) -> str | None:
    """Why compaction must refuse a dataset with these flags, or `None`.

    `base_paths` is allowed when the evidence shows that no data of this dataset is under a base and that no base is a
    dataset's root, as with a table whose only base holds external blobs. For a shallow clone, compaction would copy the
    shared data into the clone's own root. Missing evidence is a refusal: a wrong refusal costs space, and a wrong permit
    undoes the clone.
    """
    unknown = (reader | writer) & ~SUPPORTED
    clause: str | None = None
    if unknown & FLAG_BASE_PATHS:
        clause = _base_paths_compaction_refusal(bases)
        if clause is None:
            unknown &= ~FLAG_BASE_PATHS
    if not unknown:
        return None
    reason = f"unsupported manifest feature flags: {_named(unknown)} (reader={reader}, writer={writer})"
    return f"{reason} — {clause}" if clause is not None else reason


def _base_paths_compaction_refusal(bases: CompactionBases | None) -> str | None:
    """Why a dataset with these bases must not be compacted, or `None`."""
    if bases is None:
        return "no base evidence was gathered for this dataset, so its bases could be another dataset's root — refusing rather than guessing"
    if bases.data_resolves_through_a_base is None:
        return "this dataset's fragments could not be read, so whether its data files live under a base is unknown — refusing rather than guessing"
    if bases.data_resolves_through_a_base:
        return "this dataset's data files resolve through a base, so compacting would materialise another root's bytes into this one"
    if not bases.bases:
        return "the manifest sets base_paths but declares no BasePath this reader could parse — refusing rather than guessing"
    for base in bases.bases:
        if base.declares_dataset_root:
            return f"the base at {base.path} is declared a dataset root (a shallow clone) — compacting would materialise the shared data into this root"
        if base.probed_dataset_root is None:
            if base.probe_denied:
                return (
                    f"this maintainer is not permitted to read the base at {base.path}, so whether it is a dataset root is unknown — "
                    "refusing rather than guessing. The credential's scope excludes the base, so every pass refuses until the scope covers it"
                )
            return f"the base at {base.path} could not be read in object storage, so whether it is a dataset root is unknown — refusing rather than guessing"
        if base.probed_dataset_root:
            return f"a Lance dataset is rooted at the base {base.path} — compacting would materialise its data into this root"
    return None


def describe_gc_unsupported_flags(reader: int, writer: int) -> str | None:
    """Why version cleanup and index work must refuse a dataset with these flags, or `None` (`SUPPORTED_FOR_GC`)."""
    unknown = (reader | writer) & ~SUPPORTED_FOR_GC
    if not unknown:
        return None
    return f"unsupported manifest feature flags: {_named(unknown)} (reader={reader}, writer={writer})"


def unsupported_features_from_open_error(exc: BaseException) -> str | None:
    """The refusal of a dataset that pylance itself would not open for its flags, or `None` for any other error."""
    if _OPEN_REFUSAL not in str(exc):
        return None
    flags = flags_from_open_error(exc)
    if flags is None:
        return "pylance refused the open: unsupported manifest feature flags (the error named none)"
    return f"pylance refused the open: unsupported manifest feature flags: {_named(flags & ~SUPPORTED or flags)} (flags={flags})"


def _named(mask: int) -> str:
    return ", ".join(f"{bit} ({_FLAG_NAMES.get(bit, 'unknown')})" for bit in _bits(mask))


def _bits(mask: int) -> list[int]:
    """The set bits of `mask` as integers, lowest first."""
    return [1 << i for i in range(64) if mask >> i & 1]
