"""A table whose data files are at different Lance file versions is counted in a metric of its own.

An append at another version sets reader flag 256, which nothing removes, and older clients cannot open the table. Among all
the refused tables, one more would raise no alert.
"""

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import lance
import pyarrow as pa
import pytest

from lakehouse.lancekit.features import manifest_feature_flags, mixes_data_file_versions
from maintenance.core import metrics
from maintenance.core.config import MaintenanceSettings
from maintenance.services import credentials, expiry, table_pass
from maintenance.services.expiry import DatasetResult, ExpiryPolicy, ExpiryTarget, expire_versions


def _ids(start: int, stop: int) -> pa.Table:
    return pa.table({"id": pa.array(range(start, stop), pa.int64())})


def _table(root: Path, name: str, *, append_version: Literal["2.2"] | None) -> str:
    """A table of four fragments at 2.1 with stable row ids, and one append at `append_version`."""
    uri = str(root / name)
    lance.write_dataset(_ids(0, 8), uri, data_storage_version="2.1", enable_stable_row_ids=True, max_rows_per_file=2)
    lance.write_dataset(_ids(8, 10), uri, mode="append", data_storage_version=append_version)
    return uri


@pytest.fixture
def mixed_table(tmp_path: Path) -> str:
    uri = _table(tmp_path, "mixed.lance", append_version="2.2")
    reader, _ = manifest_feature_flags(lance.dataset(uri))
    assert mixes_data_file_versions(reader), f"pylance did not set flag 256 (reader={reader}), so nothing here is tested"
    return uri


@pytest.fixture
def clean_table(tmp_path: Path) -> str:
    uri = _table(tmp_path, "clean.lance", append_version=None)
    reader, _ = manifest_feature_flags(lance.dataset(uri))
    assert not mixes_data_file_versions(reader), f"an inheriting append set flag 256 (reader={reader})"
    return uri


@pytest.fixture
def mixed_added(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, dict[str, Any] | None]]:
    seen: list[tuple[int, dict[str, Any] | None]] = []
    monkeypatch.setattr(metrics._mixed_file_versions, "add", lambda amount, attributes=None, **_: seen.append((amount, attributes)))
    return seen


def _settings() -> MaintenanceSettings:
    return MaintenanceSettings.model_validate({"s3_bucket": "b"})


@pytest.mark.parametrize(("flags", "mixed"), [(258, True), (64, False)])
def test_a_pod_that_cannot_open_the_table_still_counts_the_mix(monkeypatch: pytest.MonkeyPatch, flags: int, mixed: bool) -> None:
    """pylance 11 refuses to open a table with flag 256, and its error names the flags."""

    def _refuse(*_a: object, **_k: object) -> None:
        raise ValueError(f"Not supported: This dataset cannot be read by this version of Lance. Flags: {flags}")

    monkeypatch.setattr(expiry.lance, "dataset", _refuse)

    result = expire_versions(ExpiryTarget(uri="s3://b/t.lance", storage_options={}), ExpiryPolicy(older_than=None))

    assert result.refused_by == "manifest_flags", f"the open refusal was not read as a refusal: {result}"
    assert result.mixed_data_file_versions is mixed


@pytest.mark.parametrize(("fixture", "expected"), [("mixed_table", 1), ("clean_table", 0)])
def test_each_dataset_records_whether_its_table_is_mixed(
    *,
    request: pytest.FixtureRequest,
    maintain_one: Callable[..., DatasetResult],
    mixed_added: list[tuple[int, dict[str, Any] | None]],
    fixture: str,
    expected: int,
) -> None:
    uri: str = request.getfixturevalue(fixture)

    maintain_one(uri, _settings())

    assert mixed_added == [(expected, None)], f"the unit did not record its table's mix: {mixed_added}"


def test_a_pod_that_cannot_open_the_table_counts_the_mix_on_the_vend_denied_path(
    monkeypatch: pytest.MonkeyPatch, maintain_one: Callable[..., DatasetResult], mixed_added: list[tuple[int, dict[str, Any] | None]]
) -> None:

    def _refuse(*_a: object, **_k: object) -> object:
        raise ValueError("Not supported: This dataset cannot be read by this version of Lance. Please upgrade Lance to read this dataset.\n Flags: 258")

    def _deny(*_a: object, **_k: object) -> dict[str, str]:
        raise credentials.MaintenanceDenied("no write grant on this table")

    monkeypatch.setattr(table_pass.lance, "dataset", _refuse)
    monkeypatch.setattr(table_pass.credentials.PassVends, "write_options_for", _deny)

    result = maintain_one("/nowhere/t.lance", _settings())

    assert (mixed_added, result.refused_by) == ([(1, None)], "vend_denied")


def test_the_outcome_record_carries_the_census_fields(mixed_table: str, maintain_one: Callable[..., DatasetResult], caplog: pytest.LogCaptureFixture) -> None:
    """The metric says that there is a mixed table. The log line of its pass says which."""
    with caplog.at_level(logging.INFO, logger="maintenance.services.table_pass"):
        maintain_one(mixed_table, _settings())

    outcome = next((r for r in caplog.records if r.message == "maintenance_dataset_outcome"), None)
    assert outcome is not None, f"no outcome record: {[r.message for r in caplog.records]}"
    assert getattr(outcome, "data_storage_version", None) == "2.1"
    assert getattr(outcome, "mixed_data_file_versions", None) is True
