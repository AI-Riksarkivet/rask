"""Maintenance asks the catalog for a write credential only for a dataset it may write to.

A store may keep a record of every credential it issues, so one that is never used still costs. Wherever the check cannot
tell, it answers that the pass may write: the other answer would end the table's maintenance unseen.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import lance
import pyarrow as pa
import pytest

from lakehouse.records.base_registry import BaseOrigin, BaseRole, RecordedBase
from lakehouse.storage.options import StorageOptions
from maintenance.services.expiry import DatasetOpener, ExpiryPolicy
from maintenance.services.table_pass import _probe_before_vending


#: Keep the newest version, so every superseded one is reclaimable.
KEEP_ONE = ExpiryPolicy(older_than=None, retain_versions=1)


def _dataset(tmp: Path, name: str, *, fragments: int = 1) -> str:
    uri = str(tmp / name)
    for i in range(fragments):
        lance.write_dataset(
            pa.table({"id": pa.array([i], pa.int64())}),
            uri,
            mode="overwrite" if i == 0 else "append",
            enable_stable_row_ids=True,
        )
    return uri


def test_cleanup_enabled_on_a_dataset_with_history_may_reclaim_so_it_vends(tmp_path: Path) -> None:
    uri = _dataset(tmp_path, "versioned", fragments=2)

    assert (
        _probe_before_vending(
            uri, StorageOptions(), policy=KEEP_ONE, directories=[], now=datetime.now(UTC), opened=DatasetOpener(uri, StorageOptions())
        ).may_write
        is True
    )


def test_an_unreadable_dataset_says_may_write(tmp_path: Path) -> None:
    assert (
        _probe_before_vending(
            str(tmp_path / "does-not-exist"),
            StorageOptions(),
            policy=KEEP_ONE,
            directories=[],
            now=datetime.now(UTC),
            opened=DatasetOpener(str(tmp_path / "does-not-exist"), StorageOptions()),
        ).may_write
        is True
    )


@pytest.mark.parametrize(("days", "vends"), [pytest.param(0, False, id="younger-than-the-age"), pytest.param(8, True, id="past-the-age")])
def test_a_base_file_no_version_references_vends_once_it_is_past_the_age(tmp_path: Path, days: int, vends: bool) -> None:
    """Lance's cleanup leaves such a file and the pass deletes it, which needs the table's own credential."""
    uri = str(tmp_path / "table")
    directory = str(tmp_path / "base" / "data" / "dir")
    rows = pa.table({"id": pa.array([1], pa.int64())})
    ds = lance.write_dataset(
        rows, uri, enable_stable_row_ids=True, initial_bases=[lance.DatasetBasePath(directory, is_dataset_root=False, name="data")], target_bases=["data"]
    )
    lance.write_dataset(rows, ds, mode="overwrite", target_bases=["data"])
    lance.dataset(uri).cleanup_old_versions(older_than=timedelta(0))
    assert len(lance.dataset(uri).versions()) == 1, "precondition: no version is left to reclaim, only the base file the overwrite stranded"
    recorded = RecordedBase(path=directory, role=BaseRole.DATA, origin=BaseOrigin.CREATE)

    probe = _probe_before_vending(
        uri,
        StorageOptions(),
        policy=KEEP_ONE,
        directories=[recorded],
        now=datetime.now(UTC) + timedelta(days=days),
        opened=DatasetOpener(uri, StorageOptions()),
    )

    assert probe.may_write is vends
