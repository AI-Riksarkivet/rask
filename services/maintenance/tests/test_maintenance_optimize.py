"""Which tables maintenance expires versions of, and which it lists as due for compaction, which a user's own job does.

Lance sets flag 16 on a table that names another location. That may be a shallow clone, or a table whose blobs lie in
another directory. Compacting a clone would copy all the shared data into it, so a clone is never listed.
"""

from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import lance
import pyarrow as pa
from lance.blob import Blob

from lakehouse.records.maintenance_due import CompactionDue
from lakehouse.storage.options import StorageOptions
from maintenance.services.due import DueQuestion, compaction_due
from maintenance.services.expiry import DatasetResult, ExpiryPolicy, ExpiryTarget, FailedAt, expire_versions


def _expire(uri: str, *, older_than: timedelta | None = None, retain_versions: int | None = None) -> DatasetResult:
    return expire_versions(ExpiryTarget(uri=uri, storage_options={}, write_options={}), ExpiryPolicy(older_than=older_than, retain_versions=retain_versions))


def _compaction_due(uri: str) -> CompactionDue | None:
    return compaction_due(lance.dataset(uri), DueQuestion(table="ns$t", uuid=str(uuid4()), location=uri), StorageOptions())


def test_a_dataset_that_will_not_open_fails_at_the_open_step(tmp_path: Path) -> None:
    """The step decides what is reported: a failed pass emits a FAIL event, and a dataset that did not open emits none."""
    result = _expire(str(tmp_path / "nope.lance"), older_than=timedelta(days=7))

    assert (result.failed_at, result.error_type) == (FailedAt.OPEN, "ValueError")


def test_sweep_buckets_unions_primary_and_extras() -> None:
    """Tables in a bucket that the sweep does not know keep every old version for ever."""
    from maintenance.core.config import MaintenanceSettings

    s = MaintenanceSettings.model_validate(
        {"s3_bucket": "lance-catalog", "s3_extra_buckets": "lance-source, s3://mb-a/, lance-catalog, ", "s3_platform_buckets": "extra-platform"}
    )
    # A platform bucket holds no governed table, so it is left out.
    assert s.sweep_buckets == ["lance-catalog", "lance-source", "mb-a"]

    bare = MaintenanceSettings.model_validate({"s3_bucket": "only"})
    assert bare.sweep_buckets == ["only"]


def test_a_shallow_clone_is_not_due_for_compaction_and_its_versions_are_still_expired(tmp_path: Path) -> None:
    """Expiry is safe on a clone, because Lance's cleanup deletes only files under the clone's own root."""
    source = str(tmp_path / "src.lance")
    ds = lance.write_dataset(pa.table({"v": list(range(64))}), source, max_rows_per_file=16)
    clone = str(tmp_path / "clone.lance")
    ds.shallow_clone(clone, reference=ds.version)
    for extra in range(3):
        lance.write_dataset(pa.table({"v": [extra]}), clone, mode="append")
    assert len(lance.dataset(clone).get_fragments()) > 1, "fixture must give a planner something to merge"

    due = _compaction_due(clone)
    result = _expire(clone, retain_versions=1)

    assert due is None, f"a shallow clone was listed for compaction: {due}"
    assert (result.refused, result.error) == (None, None), (result.refused, result.error)
    assert result.old_versions_removed > 0, "the clone got no version reclamation"


def test_a_table_with_an_external_blob_base_is_due_for_compaction(tmp_path: Path) -> None:
    """Such a table carries flag 16 as a clone does, but its own data files lie under its own root, so compacting it copies
    nothing from the blob directory."""
    payloads = tmp_path / "payloads"
    payloads.mkdir()
    uris = []
    for i in range(20):
        blob = payloads / f"page-{i:03d}.bin"
        blob.write_bytes(b"X" * 4096)
        uris.append(blob.resolve().as_uri())

    def chunk(lo: int, hi: int) -> pa.Table:
        return pa.table({"id": pa.array(range(lo, hi), pa.int64()), "payload": lance.blob_array([Blob.from_uri(uris[i]) for i in range(lo, hi)])})

    uri = str(tmp_path / "bronze.lance")
    lance.write_dataset(
        chunk(0, 5),
        uri,
        data_storage_version="2.2",
        enable_stable_row_ids=True,
        initial_bases=[lance.DatasetBasePath(str(payloads.resolve()), "payloads")],
        external_blob_mode="reference",
    )
    for lo in (5, 10, 15):
        lance.write_dataset(chunk(lo, lo + 5), uri, mode="append", data_storage_version="2.2", external_blob_mode="reference")
    assert len(lance.dataset(uri).get_fragments()) == 4, "fixture must really be fragmented"

    due = _compaction_due(uri)

    assert due is not None, "the external-blob-base layout was refused compaction"
    assert (due.fragments, due.candidate_fragments) == (4, 4), due


def test_a_registered_base_that_is_a_lance_dataset_root_is_not_due_for_compaction(tmp_path: Path) -> None:
    """`add_bases` writes `is_dataset_root` as its caller gave it, so the manifest may call another table's root a plain
    directory. Maintenance therefore looks for `_versions/` in the store."""
    source = str(tmp_path / "src.lance")
    lance.write_dataset(pa.table({"id": pa.array(range(40), pa.int64())}), source)
    assert (tmp_path / "src.lance" / "_versions").is_dir(), "fixture must really be a dataset root"

    uri = str(tmp_path / "registered.lance")
    lance.write_dataset(pa.table({"id": pa.array(range(20), pa.int64())}), uri)
    for i in range(3):
        lance.write_dataset(pa.table({"id": pa.array(range(20 + i * 5, 25 + i * 5), pa.int64())}), uri, mode="append")
    lance.dataset(uri).add_bases([lance.DatasetBasePath(path=source, name="src")])
    from lakehouse.lancekit import features

    assert [ref.is_dataset_root for ref in features.manifest_base_path_refs(lance.dataset(uri))] == [False], (
        "fixture assumption broken: the manifest bit would have been enough after all"
    )

    assert _compaction_due(uri) is None, "a table registered against a live Lance root was listed for compaction"
