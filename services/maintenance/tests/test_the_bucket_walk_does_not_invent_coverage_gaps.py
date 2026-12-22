"""The walk that finds the tables in a bucket, and records each place where it stopped too early to know.

Such a place blocks the trash purge, so one that cannot hold a table must not be recorded.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import boto3
import lance
import pyarrow as pa
import pyarrow.fs as pafs
import pytest
from pydantic import SecretStr, ValidationError
from tests.postgres_fixtures import OpenedPool

from maintenance.core.config import MaintenanceSettings
from maintenance.services.discovery import Discovery, discover_datasets


class _NoBuckets:
    """A store that lists no bucket."""

    def list_buckets(self) -> dict[str, Any]:
        return {"Buckets": []}


def _nested_dataset(root: Path, depth: int) -> None:
    """One dataset, `depth` levels below `root`. At 1 it is a direct child."""
    path = root.joinpath(*[f"lvl{i}" for i in range(1, depth)], "t.lance")
    lance.write_dataset(pa.table({"id": [1, 2]}), str(path))


@pytest.mark.parametrize(("depth", "bound", "found"), [(3, 3, True), (4, 3, False)])
def test_the_walk_reaches_exactly_as_deep_as_it_is_told(tmp_path: Path, depth: int, bound: int, found: bool) -> None:
    _nested_dataset(tmp_path, depth)

    result = discover_datasets(pafs.LocalFileSystem(), str(tmp_path), max_depth=bound)

    assert bool(result.uris) is found, f"depth {depth} under bound {bound}: {result.uris or result.truncated}"
    assert bool(result.truncated) is not found, "a prefix the walk stopped at must be recorded, never dropped"


def test_the_setting_exists_and_is_bounded() -> None:
    """At 0 the walk finds nothing, and with no upper bound it would list every directory of every bucket."""
    assert MaintenanceSettings(discovery_max_depth=7).discovery_max_depth == 7
    for refused, bound in ((0, "greater than or equal to 1"), (17, "less than or equal to 16")):
        with pytest.raises(ValidationError, match=bound):
            MaintenanceSettings(discovery_max_depth=refused)


def _capture_depth(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[int | None]:
    seen: list[int | None] = []

    def _spy(_fs: Any, _bucket: str, *, max_depth: int | None = None) -> Discovery:
        seen.append(max_depth)
        return Discovery()

    monkeypatch.setattr(module, "discover_datasets", _spy)
    return seen


def test_the_reconciler_walks_the_configured_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened_maintenance_pool: OpenedPool) -> None:
    """A walk that stops too early blocks the purge, and an operator clears that by raising the setting."""
    from maintenance.services import reconcile as reconcile_mod

    seen = _capture_depth(monkeypatch, reconcile_mod)
    settings = MaintenanceSettings(
        s3_bucket="lance-catalog",
        s3_access_key_id="unit",
        s3_secret_access_key=SecretStr("unit"),
        discovery_max_depth=5,
    )
    (tmp_path / "control").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)

    opened_maintenance_pool.run(
        reconcile_mod.reconcile_walking,
        settings,
        None,
        control_root=f"file://{tmp_path / 'control'}",
        namespace_root=f"file://{tmp_path / 'data'}",
        bucket_client=_NoBuckets(),
    )

    assert seen and set(seen) == {5}, f"the reconciler took the function default instead of the configured bound: {seen}"


def test_a_control_prefix_is_never_walked(tmp_path: Path) -> None:
    """`_staging` holds the files of a write before they are merged, and may nest deeper than the walk goes. No governed
    table lies there, so a walk that stopped inside it would block the purge for nothing."""
    (tmp_path / "_staging/write-7/part/deep/deeper").mkdir(parents=True)
    # A write that creates its table stages under a directory that is no dataset yet, so the walk enters `silver`.
    (tmp_path / "silver/_staging/write-8/_versions").mkdir(parents=True)
    lance.write_dataset(pa.table({"id": [1]}), str(tmp_path / "real.lance"))
    # The catalog's own index is a Lance dataset too, but no governed table.
    lance.write_dataset(pa.table({"id": [1]}), str(tmp_path / "__manifest"))
    (tmp_path / "loose.txt").write_text("not a dataset")

    # At 2, a walk that entered `_staging` would stop inside it. With a larger bound it would reach the end unnoticed.
    result = discover_datasets(pafs.LocalFileSystem(), str(tmp_path), max_depth=2)

    assert [u.rsplit("/", 1)[-1] for u in result.uris] == ["real.lance"]
    assert result.truncated == [], f"the walk descended into control-plane bookkeeping: {result.truncated}"


def test_a_prefix_that_vanishes_mid_walk_does_not_lose_the_bucket(tmp_path: Path) -> None:
    """Files are deleted while the walk runs, so a directory it has just listed may be gone when it gets there."""
    (tmp_path / "ns" / "gone").mkdir(parents=True)
    lance.write_dataset(pa.table({"id": [1]}), str(tmp_path / "ns" / "real.lance"))

    class _VanishingFS(pafs.LocalFileSystem):
        def get_file_info(self, arg: object) -> object:
            if isinstance(arg, pafs.FileSelector) and arg.base_dir.endswith("/gone"):
                raise FileNotFoundError(arg.base_dir)
            return super().get_file_info(arg)

    result = discover_datasets(_VanishingFS(), str(tmp_path), max_depth=6)

    assert [u.rsplit("/", 1)[-1] for u in result.uris] == ["real.lance"], "one vanished prefix must not cost the bucket"


def _a_store_answering_a_missing_bucket_as_an_absent_path() -> pafs.FileSystem:
    """An S3 store that answers a listing in a missing bucket as it answers an absent path.

    Moto cannot stand in for it: it answers `NoSuchBucket`, which pyarrow raises as an `OSError`.
    """
    fs = create_autospec(pafs.S3FileSystem, instance=True)

    def _answer(arg: str | pafs.FileSelector) -> pafs.FileInfo:
        if isinstance(arg, pafs.FileSelector):
            raise FileNotFoundError(arg.base_dir)
        return pafs.FileInfo(arg, pafs.FileType.NotFound)

    fs.get_file_info.side_effect = _answer
    return fs


@pytest.mark.parametrize(
    "missing",
    [
        pytest.param(lambda root: (pafs.LocalFileSystem(), str(root / "no-such-bucket")), id="a-local-root"),
        pytest.param(lambda _root: (_a_store_answering_a_missing_bucket_as_an_absent_path(), "no-such-bucket/data"), id="an-s3-prefix"),
    ],
)
def test_a_missing_bucket_still_raises(tmp_path: Path, missing: Callable[[Path], tuple[pafs.FileSystem, str]]) -> None:
    """An empty answer would say that the bucket holds no tables, when nobody could read it."""
    fs, root = missing(tmp_path)

    with pytest.raises(FileNotFoundError):
        discover_datasets(fs, root, max_depth=3)


def test_a_configured_prefix_no_object_sits_under_yet_holds_no_dataset_and_is_no_gap(moto_url: str) -> None:
    """An S3 prefix exists only while an object lies under it. A data location that nothing has been written to yet must
    not block the purge."""
    bucket = f"second-store-{uuid4().hex[:10]}"
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=bucket)
    fs = pafs.S3FileSystem(endpoint_override=moto_url, access_key="test", secret_key="test", region="us-east-1", scheme="http")

    assert discover_datasets(fs, f"{bucket}/data", max_depth=3) == Discovery()


def test_a_directory_of_files_at_the_bound_is_not_a_coverage_gap(tmp_path: Path) -> None:
    """A Lance dataset is a directory with a `_versions/` directory in it, so one that holds only files cannot hide a
    dataset. Recorded as a place not looked into, it would block the purge for ever."""
    artefacts = tmp_path / "models" / "churn" / "060ab43a89c0"
    artefacts.mkdir(parents=True)
    (artefacts / "weights.bin").write_bytes(b"x")
    (artefacts / "card.md").write_text("model card")

    result = discover_datasets(pafs.LocalFileSystem(), str(tmp_path), max_depth=3)

    assert not result.uris, "no dataset exists here"
    assert not result.truncated, f"a directory of files was reported as an unscanned subtree: {result.truncated}"
