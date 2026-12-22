"""The scan for files that no version of a table references, on tables that Lance itself wrote.

A live file named as an orphan would be deleted, and with it a table's data. A missed orphan costs only space. So a
table whose files the scan cannot account for is refused, and nothing of it is named.
"""

import pathlib
import posixpath
import uuid
from datetime import timedelta
from typing import cast

import lance
import pyarrow as pa
import pyarrow.fs as pafs
import pytest
from lance import LanceOperation, blob_array, blob_field
from lance.dataset import DatasetBasePath
from lance.file import LanceFileWriter
from lance.fragment import DataFile

from maintenance.services import orphans


def _overlay_dataset(root: pathlib.Path) -> str:
    """A table with a data overlay file, which sets feature flag 64.

    pylance 15.0.0 commits one only while `LANCE_ENABLE_UNSTABLE_DATA_OVERLAY_FILES` is set. The scan runs without it, so
    Lance refuses to open the table.
    """
    uri = str(root / "overlaid.lance")
    lance.write_dataset(
        pa.table({"id": pa.array(range(20), pa.int64()), "v": pa.array([f"v{i}" for i in range(20)])}),
        uri,
    )
    ds = lance.dataset(uri)
    fragment = ds.get_fragments()[0]
    # The overlay replaces one value: `fields` is the schema id of column `v`, and `offsets` the row in the fragment.
    field_id = fragment.metadata.files[0].fields[1]
    name = f"overlay-{uuid.uuid4()}.lance"
    path = pathlib.Path(uri) / "data" / name
    with LanceFileWriter(str(path)) as writer:
        writer.write_batch(pa.table({"v": pa.array(["NEW0"])}).to_batches()[0])
    data_file = DataFile(
        path=name,
        fields=[field_id],
        column_indices=[0],
        file_major_version=2,
        file_minor_version=1,
        file_size_bytes=path.stat().st_size,
    )
    with pytest.MonkeyPatch.context() as env:
        env.setenv("LANCE_ENABLE_UNSTABLE_DATA_OVERLAY_FILES", "1")
        lance.LanceDataset.commit(
            uri,
            LanceOperation.DataOverlay(
                groups=[
                    LanceOperation.DataOverlayGroup(
                        fragment_id=fragment.fragment_id,
                        overlays=[LanceOperation.DataOverlayFile(data_file=data_file, offsets=[0])],
                    )
                ]
            ),
            read_version=ds.version,
        )
    return uri


def _fs() -> pafs.FileSystem:
    return pafs.LocalFileSystem()


def _table(n: int = 3) -> pa.Table:
    return pa.table({"id": pa.array(list(range(n))), "v": pa.array([f"r{i}" for i in range(n)])})


def _dataset(tmp_path: pathlib.Path, name: str = "t.lance") -> tuple[str, str]:
    """A dataset of several versions, as `(uri, prefix)`: Lance opens it by URI and pyarrow lists it by path."""
    path = str(tmp_path / name)
    lance.write_dataset(_table(), path)
    lance.write_dataset(_table(), path, mode="append")
    return path, path


class _AnswersOnlyTheLayoutMarkers:
    """A store under maintenance's own policy: it may list, but ask about no key except the dataset's `tree`."""

    def __init__(self, uri: str) -> None:
        self._inner = pafs.LocalFileSystem()
        self._granted = {f"{uri}/tree"}

    def get_file_info(self, arg: object) -> object:
        asked = [arg] if isinstance(arg, str) else arg if isinstance(arg, list) else []
        if refused := [key for key in asked if key not in self._granted]:
            raise OSError(f"AccessDenied: HeadObject {refused[0]}")
        return self._inner.get_file_info(arg)


def test_the_scan_names_exactly_the_files_no_retained_version_tracks(tmp_path: pathlib.Path) -> None:
    """The table has an index, a deletion, and a tag that keeps version 1 through a cleanup. The scan names every file planted
    beside the table's own and none of those, and learns which files exist from the listing alone."""
    uri = str(tmp_path / "t.lance")
    lance.write_dataset(_table(), uri, enable_stable_row_ids=True)
    lance.dataset(uri).tags.create("kept", 1)
    for _ in range(3):
        lance.write_dataset(_table(), uri, mode="append")
    lance.dataset(uri).create_scalar_index("id", index_type="BTREE")
    lance.dataset(uri).delete("id = 1")
    lance.dataset(uri).cleanup_old_versions(older_than=timedelta(0), error_if_tagged_old_versions=False)
    planted = ["_deletions/9-9-9.arrow", "_indices/00000000-0000-0000-0000-000000000000/page_data.lance", "_transactions/9-stray.txn", "data/stray.lance"]
    for rel in planted:
        _plant(uri, rel)

    scan = orphans.scan_dataset(cast(pafs.FileSystem, _AnswersOnlyTheLayoutMarkers(uri)), uri, prefix=uri)

    assert (scan.checked, scan.reason, sorted(o.path for o in scan.orphans)) == (True, None, planted)


def test_a_dataset_missing_a_file_it_references_is_not_certified(tmp_path: pathlib.Path) -> None:
    """The missing file lies under another root or is gone. Either way the listing does not show all of the table's files."""
    uri, prefix = _dataset(tmp_path)
    gone = min(fragment.data_files()[0].path for fragment in lance.dataset(uri).get_fragments())
    (pathlib.Path(uri) / "data" / gone).unlink()
    _plant(uri, "data/stray.lance")

    scan = orphans.scan_dataset(_fs(), uri, prefix=prefix)

    assert (scan.checked, scan.excluded, scan.orphans) == (False, True, [])
    assert f"1 referenced file(s) are not listed under it (e.g. data/{gone})" in (scan.reason or ""), scan.reason


def test_a_scan_leaves_the_dataset_byte_identical(tmp_path: pathlib.Path) -> None:
    """The scan reports. It must not delete, not even on a table that has orphans."""
    import hashlib

    uri, prefix = _dataset(tmp_path)
    (tmp_path / "t.lance" / "data" / "000000000000000000000000000000cafe.lance").write_bytes(b"stray")
    root = tmp_path / "t.lance"

    def fingerprint() -> dict[str, str]:
        return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}

    before = fingerprint()
    scan = orphans.scan_dataset(_fs(), uri, prefix=prefix)
    assert scan.orphans, "the fixture must actually BE drifted, or 'nothing changed' proves nothing"
    assert fingerprint() == before


def test_a_memwal_shard_tree_is_refused(tmp_path: pathlib.Path) -> None:
    """A MemWAL keeps its log beside the table, in files that no manifest of the table references.

    They also stop a stalled writer from writing late: its next file name is already taken. With the log deleted, that
    write would succeed. Lance's own writer builds the log here, since its directory name carries an id.
    """
    uri, prefix = _dataset(tmp_path)
    lance.dataset(uri).initialize_mem_wal(unsharded=True)
    writer = lance.dataset(uri).mem_wal_writer("6f1d9a52-3c1e-4c5e-9a43-0b6f3c2d7e10")
    writer.put(_table())
    writer.close()

    result = orphans.scan_dataset(_fs(), uri, prefix=prefix)
    assert result.checked is False
    assert result.excluded is True, "a MemWAL shard tree is refused by SHAPE"
    assert result.orphans == []
    assert "MemWAL" in (result.reason or "") and "_mem_wal/`" in (result.reason or "")
    assert "fencing" in (result.reason or "")


def test_a_registered_but_unused_base_is_refused_by_the_flag(tmp_path: pathlib.Path) -> None:
    """`add_bases` registers a second place for the table's files, and the next write may put one there.

    No file is there yet, so only the flag in the manifest tells the scan about it.
    """
    uri = str(tmp_path / "based.lance")
    lance.write_dataset(_table(), uri)
    lance.write_dataset(_table(), uri, mode="append")
    alt = tmp_path / "altbase"
    alt.mkdir()
    lance.dataset(uri).add_bases([DatasetBasePath(path=str(alt), name="alt")])
    referenced, _versions = orphans.referenced_paths_of(orphans.open_dataset(uri), uri)
    assert all((tmp_path / "based.lance" / rel).exists() for rel in referenced if not rel.endswith("/"))

    result = orphans.scan_dataset(_fs(), uri, prefix=uri)

    assert result.checked is False, "a multi-base dataset must be refused — a prefix listing cannot be subtracted"
    assert result.excluded is True, "a multi-base dataset is refused by SHAPE"
    assert result.orphans == []
    assert "16" in (result.reason or "") and "base_paths" in (result.reason or "")


def test_a_real_overlay_dataset_is_refused_with_the_flag_named(tmp_path: pathlib.Path) -> None:
    """Lance refuses to open such a table with an error that gives only a number, so the scan puts the feature's name in its
    reason."""
    uri = _overlay_dataset(tmp_path)

    result = orphans.scan_dataset(_fs(), uri, prefix=uri)

    assert result.checked is False, "an overlay dataset must be refused, not scanned"
    assert result.excluded is True, "an overlay dataset is refused by SHAPE"
    assert result.orphans == []
    assert "64" in (result.reason or "") and "overlay" in (result.reason or "").lower(), result.reason


@pytest.fixture
def dataset(tmp_path: pathlib.Path) -> str:
    """A table of two versions."""
    uri = str(tmp_path / "features.lance")
    lance.write_dataset(pa.table({"id": [1, 2, 3]}), uri)
    lance.write_dataset(pa.table({"id": [4, 5]}), uri, mode="append")
    return uri


@pytest.fixture
def indexed_dataset(tmp_path: pathlib.Path) -> str:
    """A table with a scalar index, whose live files lie in `_indices/<uuid>/`."""
    uri = str(tmp_path / "indexed.lance")
    lance.write_dataset(pa.table({"id": pa.array(range(256), pa.int64())}), uri).create_scalar_index("id", index_type="BTREE")
    return uri


#: Large enough for Lance to write each blob to a file of its own. At 40 KB it still keeps them in the data file.
_SPILLS_TO_SIDECAR = 2_000_000


@pytest.fixture
def blob_dataset(tmp_path: pathlib.Path) -> str:
    """A table with a blob column whose bytes lie in `data/<stem>/*.blob`."""
    uri = str(tmp_path / "pages.lance")
    payloads = [b"\x89PNG" + b"x" * _SPILLS_TO_SIDECAR, b"\x89PNG" + b"y" * _SPILLS_TO_SIDECAR]
    lance.write_dataset(
        pa.table({"payload": blob_array(payloads)}, schema=pa.schema([blob_field("payload")])),
        uri,
        data_storage_version="2.2",
    )
    return uri


def _scan(uri: str) -> list[str]:
    result = orphans.scan_dataset(pafs.LocalFileSystem(), uri, prefix=uri)
    assert result.checked, f"the dataset was unreadable: {result.reason}"
    return sorted(o.path for o in result.orphans)


def _plant(uri: str, rel: str, body: bytes = b"x") -> None:
    path = pathlib.Path(uri) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)


class TestTheLiveFilesThatLookLikeGarbage:
    def test_the_reserved_marker_is_never_an_orphan(self, dataset: str) -> None:
        """The empty file reserves the directory of a declared table, and no manifest references it."""
        _plant(dataset, ".lance-reserved", b"")

        assert ".lance-reserved" not in _scan(dataset)

    def test_a_blob_sidecar_is_never_an_orphan(self, blob_dataset: str) -> None:
        """Lance's `data_files()` names only the `.lance` file, not the directory of blobs beside it."""
        sidecars = [posixpath.relpath(str(p), blob_dataset) for p in pathlib.Path(blob_dataset).rglob("*") if p.is_file() and p.suffix == ".blob"]
        assert sidecars, "the fixture wrote no blob sidecar — the test would pass vacuously"

        dead = f"data/{'f' * 50}/10000000000000000000000000000000.blob"
        _plant(blob_dataset, dead)

        assert _scan(blob_dataset) == [dead]

    def test_a_replaced_index_is_spared_while_the_version_that_cites_it_lives(self, indexed_dataset: str) -> None:
        """The new index gets a directory of its own, and a read of the older version still needs the old one."""
        old = lance.dataset(indexed_dataset).describe_indices()[0].segments[0].uuid
        lance.dataset(indexed_dataset).create_scalar_index("id", index_type="BTREE", replace=True)
        assert lance.dataset(indexed_dataset).describe_indices()[0].segments[0].uuid != old, "replace reused the uuid — the fixture proves nothing"

        assert not [p for p in _scan(indexed_dataset) if p.startswith(f"_indices/{old}/")]


def test_a_file_outside_every_dataset_area_is_named_other() -> None:
    assert orphans._kind_of(".lance-reserved") == "other"


class _RaisesOnLayoutProbe:
    """A filesystem that raises when asked whether the table has a `tree/` directory, which holds its branches."""

    def __init__(self, inner: pafs.FileSystem, probe_path: str) -> None:
        self._inner = inner
        self._probe_path = probe_path

    def get_file_info(self, arg: object) -> object:
        if isinstance(arg, str) and arg == self._probe_path:
            raise OSError("transient object-store error stat-ing the layout probe")
        return self._inner.get_file_info(arg)


class TestAnUncertifiableLayoutIsNotClean:
    def test_a_raising_branch_probe_fails_closed(self, dataset: str) -> None:
        """If the store did not answer, the table may have branches, whose live files the scan would name as orphans."""
        # A cast, since pyarrow's FileSystem cannot be subclassed. The scan calls only `get_file_info` on it.
        fs = cast(pafs.FileSystem, _RaisesOnLayoutProbe(pafs.LocalFileSystem(), f"{dataset}/tree"))

        result = orphans.scan_dataset(fs, dataset, prefix=dataset)

        assert result.checked is False
        assert result.orphans == []
        assert result.reason
