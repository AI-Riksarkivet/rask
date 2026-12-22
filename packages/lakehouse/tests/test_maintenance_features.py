"""Which Lance tables maintenance refuses, by the feature flags and the base paths their manifests carry.

pylance shows neither flag field, so the code reads them from the manifest's bytes by field number.
"""

import pathlib
from typing import Any, cast

import lance
import pyarrow as pa
import pytest
from lance.dataset import DatasetBasePath

from lakehouse.lancekit import features
from lakehouse.lancekit.manifest_wire import ManifestWireError
from lakehouse.storage.objectfs import dataset_root_probe, same_store_uri
from lakehouse.storage.options import StorageOptions


def _table(n: int = 20) -> pa.Table:
    return pa.table({"id": pa.array(range(n), pa.int64()), "v": pa.array([f"v{i}" for i in range(n)])})


def test_feature_flags_read_the_documented_values(tmp_path: pathlib.Path) -> None:
    """If a new pylance moves the manifest's fields, this fails before maintenance judges a table by the wrong bytes.

    The values are those of `lance_docs/lance/format/table/versioning.md`, for the reader's field and the writer's.
    """
    plain = str(tmp_path / "plain.lance")
    lance.write_dataset(_table(), plain)
    assert features.manifest_feature_flags(lance.dataset(plain)) == (0, 0), "proto3 omits a zero varint — absent must read as 'no flags'"

    deleted = str(tmp_path / "deleted.lance")
    lance.write_dataset(_table(), deleted).delete("id = 1")
    assert features.manifest_feature_flags(lance.dataset(deleted)) == (features.FLAG_DELETION_FILES, features.FLAG_DELETION_FILES)

    stable = str(tmp_path / "stable.lance")
    lance.write_dataset(_table(), stable, enable_stable_row_ids=True)
    assert features.manifest_feature_flags(lance.dataset(stable)) == (features.FLAG_STABLE_ROW_IDS, features.FLAG_STABLE_ROW_IDS)

    both = str(tmp_path / "both.lance")
    lance.write_dataset(_table(), both, enable_stable_row_ids=True).delete("id = 1")
    expected = features.FLAG_DELETION_FILES | features.FLAG_STABLE_ROW_IDS
    assert features.manifest_feature_flags(lance.dataset(both)) == (expected, expected)


def test_every_flag_upstream_defines_is_named_in_a_refusal(tmp_path: pathlib.Path) -> None:
    """An operator cannot act on a refusal that says `256 (unknown)`. A flag that has a name here is still refused."""
    assert features.FLAG_MIXED_DATA_FILE_VERSIONS == 1 << 8
    assert not features.SUPPORTED & features.FLAG_MIXED_DATA_FILE_VERSIONS, "naming a flag must never admit it"
    assert not features.SUPPORTED_FOR_GC & features.FLAG_MIXED_DATA_FILE_VERSIONS

    refusal = features.describe_unsupported_flags(features.FLAG_MIXED_DATA_FILE_VERSIONS, 0)
    assert refusal is not None, "an unsupported flag must refuse"
    assert "unknown" not in refusal, f"the refusal names no feature, so an operator cannot act on it: {refusal}"
    assert "mixed" in refusal.lower(), f"the refusal should name the feature upstream calls it: {refusal}"

    refusals = {bit: features.describe_unsupported_flags(1 << bit, 1 << bit) for bit in range(23)}
    assert [bit for bit, said in refusals.items() if said is not None and "unknown" in said] == []

    newest = features.describe_unsupported_flags(0, 1 << 22)
    assert newest is not None and "btree key layout" in newest and "unknown" not in newest, newest


@pytest.mark.parametrize(
    ("reader", "writer", "manages"),
    [
        pytest.param(1 << 14, 0, True, id="the-reader-bit"),
        pytest.param(0, 1 << 14, True, id="the-writer-bit-of-a-half-set-manifest"),
        pytest.param((1 << 13) | (1 << 15), (1 << 13) | (1 << 15), False, id="the-bits-beside-it"),
    ],
)
def test_a_manifest_manages_its_blobs_by_either_bit_of_its_flag(reader: int, writer: int, manages: bool) -> None:
    """A table that manages its blobs holds files no fragment names, so a reclaim that goes by the fragments must delete
    nothing. Lance sets both bits, and a manifest with one alone is invalid, so one is enough to refuse."""
    assert features.manages_blobs(reader, writer) is manages


@pytest.mark.parametrize(
    ("raised", "flags"),
    [
        pytest.param(
            ValueError(
                "Not supported: This dataset cannot be read by this version of Lance. Please upgrade Lance to read this dataset. "
                "Flags: 127, /home/runner/work/lance/lance/rust/lance-table/src/feature_flags.rs:373:20"
            ),
            127,
            id="pylances-refusal",
        ),
        pytest.param(ValueError("LanceError(IO): boom. Flags: 3 retries left"), None, id="another-error-naming-flags"),
    ],
)
def test_an_open_is_read_as_refused_over_its_flags_only_on_lances_own_refusal(raised: Exception, flags: int | None) -> None:
    """The first case is pylance 14.0.3's text for a manifest whose reader flags it does not support."""
    assert (features.flags_from_open_error(raised), features.unsupported_features_from_open_error(raised) is None) == (flags, flags is None)


def test_a_shallow_clone_sets_the_base_paths_flag(tmp_path: pathlib.Path) -> None:
    """A shallow clone holds no data of its own: its manifest's `base_paths` lead to the source's files."""
    source = str(tmp_path / "src.lance")
    ds = lance.write_dataset(_table(), source)
    clone = str(tmp_path / "clone.lance")
    ds.shallow_clone(clone, reference=ds.version)

    assert not (tmp_path / "clone.lance" / "data").exists(), "fixture must really be a metadata-only clone"
    reader, writer = features.manifest_feature_flags(lance.dataset(clone))
    assert reader & features.FLAG_BASE_PATHS and writer & features.FLAG_BASE_PATHS

    reason = features.unsupported_features(lance.dataset(clone))
    assert reason is not None
    assert "16" in reason and "base_paths" in reason, f"the refusal must NAME the flag, got: {reason}"


@pytest.mark.parametrize(
    "manifest",
    [
        # field 3, wire type 3 (a group start, removed from proto3), before the reader flags
        pytest.param(bytes([3 << 3 | 3, 0xFF, 0xFF, 9 << 3, 64]), id="a-wire-type-proto3-does-not-carry"),
        # the writer flags' varint cut after its continuation byte
        pytest.param(bytes([9 << 3, 0x80 | 64, 0x01, 10 << 3, 0x80 | 64]), id="a-varint-cut-short"),
        # field 18 (length 200) runs past the end, hiding the flags after it
        pytest.param(bytes([18 << 3 | 2, 200, 1, 2, 3]), id="a-length-delimited-field-past-the-end"),
    ],
)
def test_a_manifest_that_does_not_parse_is_refused_by_every_flag_gate(manifest: bytes) -> None:
    """Read only up to the damage, a manifest would seem to carry no flags, and every check would let the table through."""

    class _Manifest:
        def serialized_manifest(self) -> bytes:
            return manifest

    class _Dataset:
        _ds = _Manifest()

    with pytest.raises(ManifestWireError):
        features.manifest_feature_flags(_Dataset())


def test_the_manifest_says_which_kind_of_base_a_dataset_declares(tmp_path: pathlib.Path) -> None:
    """Flag 16 says that a table has bases, and not what they are.

    A shallow clone's base is another table's root, which holds the clone's data. An external blob base is a prefix where
    blobs already lie, and the table's own data stays under its own root.
    """
    source = str(tmp_path / "src.lance")
    src = lance.write_dataset(_table(), source)
    clone = str(tmp_path / "clone.lance")
    src.shallow_clone(clone, reference=src.version)

    external = tmp_path / "external"
    external.mkdir()
    based = str(tmp_path / "blobs.lance")
    lance.write_dataset(_table(), based, initial_bases=[DatasetBasePath(str(external), "external")])

    clone_refs = features.manifest_base_path_refs(lance.dataset(clone))
    assert [(ref.path, ref.is_dataset_root) for ref in clone_refs] == [(source, True)]

    base_refs = features.manifest_base_path_refs(lance.dataset(based))
    assert [(ref.path, ref.is_dataset_root) for ref in base_refs] == [(str(external), False)]


def test_compaction_is_permitted_on_an_external_blob_base_and_still_refused_on_a_clone(tmp_path: pathlib.Path) -> None:
    """Compacting a clone would copy its source's data into it. A table of external blobs owns its data files, and refused as
    the clone is, it would gather fragments for ever."""
    external = tmp_path / "external"
    external.mkdir()
    based = str(tmp_path / "blobs.lance")
    lance.write_dataset(_table(), based, initial_bases=[DatasetBasePath(str(external), "external")])
    ds = lance.dataset(based)
    assert features.manifest_feature_flags(ds) == (16, 16), "fixture must really set flag 16"

    probe = dataset_root_probe(based, StorageOptions())

    reader, writer = features.manifest_feature_flags(ds)
    assert features.describe_compaction_unsupported_flags(reader, writer, features.gather_compaction_bases(ds, probe)) is None

    source = str(tmp_path / "src.lance")
    src = lance.write_dataset(_table(), source)
    clone = str(tmp_path / "clone.lance")
    src.shallow_clone(clone, reference=src.version)
    cds = lance.dataset(clone)
    refusal = features.describe_compaction_unsupported_flags(
        *features.manifest_feature_flags(cds), features.gather_compaction_bases(cds, dataset_root_probe(clone, StorageOptions()))
    )
    assert refusal is not None and "16" in refusal, f"the clone refusal must survive, got: {refusal}"


def test_data_living_under_a_base_refuses_even_when_the_base_is_no_dataset_root(tmp_path: pathlib.Path) -> None:
    """`write_dataset(..., target_bases=["alt"])` writes the table's data under a base that is no table's root.

    Compacting would copy those files into the table and leave the base's behind. Only each file's `base_id` shows it.
    """
    alt = tmp_path / "altbase"
    alt.mkdir()
    uri = str(tmp_path / "targeted.lance")
    lance.write_dataset(_table(), uri, initial_bases=[DatasetBasePath(str(alt), "alt")])
    lance.write_dataset(_table(), uri, mode="append", target_bases=["alt"])
    ds = lance.dataset(uri)

    gathered = features.gather_compaction_bases(ds, dataset_root_probe(str(ds.uri), StorageOptions()))
    assert gathered.bases == [features.BaseEvidence(path=str(alt), declares_dataset_root=False, probed_dataset_root=False)], (
        "neither the manifest bit nor the listing calls this base a dataset root — that is the premise"
    )
    assert gathered.data_resolves_through_a_base is True
    assert features.describe_compaction_unsupported_flags(*features.manifest_feature_flags(ds), gathered) is not None


def test_the_bases_data_files_resolve_through_are_named(tmp_path: pathlib.Path) -> None:
    """A branch reads the files it inherited through the table's root, and `target_bases` puts files under a declared prefix."""
    alt = tmp_path / "altbase"
    alt.mkdir()
    uri = str(tmp_path / "targeted.lance")
    lance.write_dataset(_table(), uri, initial_bases=[DatasetBasePath(str(alt), "alt")])
    assert features.data_file_base_paths(lance.dataset(uri)) == set(), "every file under its own root names no base"
    lance.write_dataset(_table(), uri, mode="append", target_bases=["alt"])
    branch = lance.dataset(uri).create_branch("work")

    assert features.data_file_base_paths(lance.dataset(uri)) == {str(alt)}
    assert features.data_file_base_paths(branch) == {str(alt), uri}


class _File:
    base_id = 3


class _Fragment:
    def data_files(self) -> list[_File]:
        return [_File()]


class _Unmapped:
    """Fragments naming base 3, and a manifest accessor that declares no such base."""

    def base_paths(self) -> dict[int, object]:
        return {}

    def get_fragments(self, filter: object = None) -> list[_Fragment]:  # noqa: A002 — pylance's own keyword
        return [_Fragment()]


class _NoAccessor:
    _ds = object()

    def get_fragments(self, filter: object = None) -> list[_Fragment]:  # noqa: A002 — pylance's own keyword
        return [_Fragment()]


def test_a_base_that_cannot_be_mapped_is_unknown_not_empty() -> None:
    with pytest.raises(ValueError, match=r"bases \[3\] the manifest does not declare"):
        features.data_file_base_paths(cast("Any", _Unmapped()))
    with pytest.raises(TypeError, match="cannot map"):
        features.data_file_base_paths(cast("Any", _NoAccessor()))


def test_every_unreadable_reading_keeps_the_flag_16_refusal() -> None:
    """A wrong refusal costs some disk. A wrong permit fills a shallow clone with a copy of its source's data."""
    external = features.BaseEvidence(path="/x/external", probed_dataset_root=False)

    # No evidence was gathered.
    assert features.describe_compaction_unsupported_flags(16, 16, None) is not None
    # The flag is set, and no base path could be read from the manifest.
    assert features.describe_compaction_unsupported_flags(16, 16, features.CompactionBases(bases=[], data_resolves_through_a_base=False)) is not None
    # The object store could not answer for a base.
    unprobed = features.CompactionBases(bases=[features.BaseEvidence(path="/x/external", probed_dataset_root=None)], data_resolves_through_a_base=False)
    assert features.describe_compaction_unsupported_flags(16, 16, unprobed) is not None
    # The fragments could not be read, so the table's data may lie under the base.
    unread = features.CompactionBases(bases=[external], data_resolves_through_a_base=None)
    assert features.describe_compaction_unsupported_flags(16, 16, unread) is not None

    # One base that is a table's root is enough.
    mixed = features.CompactionBases(
        bases=[external, features.BaseEvidence(path="/x/src.lance", declares_dataset_root=True, probed_dataset_root=True)],
        data_resolves_through_a_base=False,
    )
    assert features.describe_compaction_unsupported_flags(16, 16, mixed) is not None
    # Harmless bases do not excuse another unsupported flag.
    clean = features.CompactionBases(bases=[external], data_resolves_through_a_base=False)
    assert features.describe_compaction_unsupported_flags(16 | 64, 16 | 64, clean) is not None
    assert features.describe_compaction_unsupported_flags(16, 16, clean) is None, "the permitted case must still be permitted"


def test_a_gatherer_whose_probe_raises_records_the_unknown_rather_than_raising(tmp_path: pathlib.Path) -> None:
    """An error raised here would be reported as a failed pass. The operator should read which base could not be read."""
    external = tmp_path / "external"
    external.mkdir()
    based = str(tmp_path / "blobs.lance")
    lance.write_dataset(_table(), based, initial_bases=[DatasetBasePath(str(external), "external")])
    ds = lance.dataset(based)

    def exploding(path: str) -> bool:
        raise OSError("the endpoint is unreachable")

    gathered = features.gather_compaction_bases(ds, exploding)

    assert [base.probed_dataset_root for base in gathered.bases] == [None]
    refusal = features.describe_compaction_unsupported_flags(*features.manifest_feature_flags(ds), gathered)
    assert refusal is not None and str(external) in refusal, f"the refusal must name the base it could not read: {refusal}"


def test_a_base_is_probed_in_the_datasets_own_store_never_the_local_filesystem() -> None:
    """On S3 a manifest names a base without its scheme, as `/bucket/ns/src.lance`.

    pyarrow reads that as a local path and finds nothing there, so a shallow clone would pass for a table without one.
    """
    assert same_store_uri("s3://bucket/ns/t.lance", "/bucket/ns/src.lance") == "s3://bucket/ns/src.lance"
    assert same_store_uri("s3://bucket/ns/t.lance", "s3://bucket/ns/src.lance") == "s3://bucket/ns/src.lance"
    assert same_store_uri("/tmp/a.lance", "/tmp/b") == "/tmp/b"

    with pytest.raises(ValueError):
        same_store_uri("s3://bucket/x", "gs://other/y")
    with pytest.raises(ValueError):
        same_store_uri("/tmp/a.lance", "s3://bucket/y")


def test_a_base_in_another_store_is_unknown_and_therefore_refused(tmp_path: pathlib.Path) -> None:
    """No store is asked about a path that does not belong to it."""
    probe = dataset_root_probe("s3://bucket/ns/t.lance", StorageOptions())
    with pytest.raises(ValueError):
        probe("gs://elsewhere/blobs")

    unreadable = features.CompactionBases(
        bases=[features.BaseEvidence(path="gs://elsewhere/blobs", probed_dataset_root=None)],
        data_resolves_through_a_base=False,
    )
    refusal = features.describe_compaction_unsupported_flags(16, 16, unreadable)
    assert refusal is not None and "gs://elsewhere/blobs" in refusal, f"the refusal must name the base it could not read: {refusal}"
    assert "could not be read" in refusal and "permitted" not in refusal, refusal

    # A base in the table's own store is answered.
    source = str(tmp_path / "src.lance")
    lance.write_dataset(_table(), source)
    assert dataset_root_probe(str(tmp_path / "clone.lance"), StorageOptions())(source) is True
    assert dataset_root_probe(str(tmp_path / "clone.lance"), StorageOptions())(str(tmp_path)) is False


def test_a_base_the_credential_may_not_read_says_so_rather_than_blaming_the_store() -> None:
    """A pass's credential covers its own table, so a base outside it is denied while the store works. The operator should
    look at the credential's scope and not at the store."""
    denied = features.CompactionBases(
        bases=[features.BaseEvidence(path="s3://lance-catalog/models", probed_dataset_root=None, probe_denied=True)],
        data_resolves_through_a_base=False,
    )
    refusal = features.describe_compaction_unsupported_flags(16, 16, denied)

    assert refusal is not None, "a denied probe must still refuse — this changes the reason, never the verdict"
    assert "s3://lance-catalog/models" in refusal
    assert "permitted" in refusal, f"the refusal must name the SCOPE, not the store: {refusal}"


def test_the_reclaim_gate_admits_base_paths_and_no_flag_beside_it() -> None:
    """A table with a second base may have its old versions removed, though its files may not be rewritten."""
    flags = [1 << bit for bit in range(32)]
    rewritten = [flag for flag in flags if features.describe_unsupported_flags(flag, flag) is None]
    reclaimed = [flag for flag in flags if features.describe_gc_unsupported_flags(flag, flag) is None]

    assert sorted(set(reclaimed) ^ set(rewritten)) == [features.FLAG_BASE_PATHS]
