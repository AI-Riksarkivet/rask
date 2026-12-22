"""The feature-flag gates of the catalog's on-demand reclaim, and of a compaction a client stages."""

from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest
from lance_namespace import UnsupportedOperationError

from catalog.services import maintenance
from lakehouse.lancekit.features import describe_gc_unsupported_flags, manifest_feature_flags
from lakehouse.lancekit.manifest_wire import encode_varint
from lakehouse.storage.options import StorageOptions


class _NoRefs:
    """The tags or branches of a table that has none."""

    def list(self) -> Mapping[str, Mapping[str, object]]:
        return {}


class _Manifest:
    """A manifest with `flag` as its reader and writer feature flags, the varints at fields 9 and 10."""

    def __init__(self, flag: int) -> None:
        self._blob = bytes([9 << 3]) + encode_varint(flag) + bytes([10 << 3]) + encode_varint(flag)

    def serialized_manifest(self) -> bytes:
        return self._blob


class _FlaggedDs:
    """A dataset whose manifest sets `flag`, recording the bounds of a reclaim it is asked for."""

    version = 1
    tags = _NoRefs()
    branches = _NoRefs()

    def __init__(self, flag: int) -> None:
        self._ds = _Manifest(flag)
        self.cleaned: dict[str, Any] | None = None

    def versions(self) -> Sequence[Mapping[str, Any]]:
        return []

    def get_fragments(self) -> list[Any]:
        return []

    def cleanup_old_versions(self, **bounds: Any) -> None:
        self.cleaned = bounds


def test_the_flag_16_refusal_is_fail_closed_when_the_bases_cannot_be_read() -> None:
    """This dataset sets flag 16, a table with other bases, but cannot say where it lives, so no base can be probed."""
    with pytest.raises(UnsupportedOperationError, match="base_paths .shallow clone"):
        maintenance.require_compactable(_FlaggedDs(16), table_location="", storage_options=StorageOptions())


def test_run_gc_refuses_an_unknown_flag() -> None:
    """Flag 64, data overlays, is supported by no gate here."""
    ds = _FlaggedDs(64)
    with pytest.raises(UnsupportedOperationError, match="data overlays"):
        maintenance.run_gc(ds, retention_days=7, retain_versions=2, readable_for=timedelta(0))
    assert ds.cleaned is None, "the delete ran anyway — the refusal came too late"


def test_run_gc_reclaims_a_clones_versions_and_none_of_its_sources_files(tmp_path: Path) -> None:
    """Lance's cleanup deletes only under the table's own root, so the reclaim accepts the base paths of a clone."""
    rows = pa.table({"id": pa.array(range(20), pa.int64())})
    source = lance.write_dataset(rows, str(tmp_path / "src.lance"))
    clone = str(tmp_path / "clone.lance")
    source.shallow_clone(clone, reference=source.version)
    for _ in range(2):
        lance.write_dataset(rows, clone, mode="overwrite")
    ds = lance.dataset(clone)
    assert manifest_feature_flags(ds)[1] & 16, "fixture assumption: a clone sets flag 16"
    assert describe_gc_unsupported_flags(*manifest_feature_flags(ds)) is None, "maintenance's own gate refuses this clone"
    source_files = sorted(p.name for p in (tmp_path / "src.lance" / "data").iterdir())

    result = maintenance.run_gc(ds, retention_days=None, retain_versions=1, readable_for=timedelta(0))

    assert result.old_versions_removed > 0, "the reclaim removed nothing, so the source's files standing proves nothing"
    assert sorted(p.name for p in (tmp_path / "src.lance" / "data").iterdir()) == source_files, "the reclaim deleted the SOURCE's files"
