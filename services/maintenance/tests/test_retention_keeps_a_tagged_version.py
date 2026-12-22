"""A pass deletes a table's old versions with Lance's own cleanup, which must spare every version that a tag names."""

from pathlib import Path

import lance
import pyarrow as pa

from maintenance.services.expiry import ExpiryPolicy, ExpiryTarget, expire_versions


def test_tag_pinned_version_survives_any_retention_policy(tmp_path: Path) -> None:
    # A tag on one old version must not stop the pass from deleting the others. The pass gets a write credential here, since
    # without one it deletes nothing at all.
    uri = str(tmp_path / "ds")
    table = pa.table({"n": pa.array([1], pa.int64())})
    lance.write_dataset(table, uri, mode="overwrite")  # v1
    lance.write_dataset(table, uri, mode="append")  # v2
    lance.write_dataset(table, uri, mode="append")  # v3
    lance.dataset(uri).tags.create("blessed", 1)

    result = expire_versions(ExpiryTarget(uri=uri, storage_options={}, write_options={}), ExpiryPolicy(older_than=None, retain_versions=1))
    assert result.error is None, result.error

    ds = lance.dataset(uri)
    assert sorted(entry["version"] for entry in ds.versions()) == [1, 3], "the tagged version and the head stay; the untagged one between them goes"
    assert (ds.count_rows(), lance.dataset(uri, version=1).count_rows()) == (3, 1)
