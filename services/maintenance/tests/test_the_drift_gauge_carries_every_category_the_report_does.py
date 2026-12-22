"""The drift gauge must carry every category of the drift report, since alerts read the gauge.

Some categories are known only after the storage walk, so the gauge must be recorded after it.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from tests.exported_points import Exported
from tests.postgres_fixtures import OpenedPool

from maintenance.core import metrics
from maintenance.core.config import MaintenanceSettings
from maintenance.services import reconcile as mod


class _StrayBuckets:
    """Two buckets no warehouse claims, so that one category has a count other than zero."""

    def list_buckets(self) -> dict[str, Any]:
        return {"Buckets": [{"Name": "stray-a"}, {"Name": "stray-b"}]}


@pytest.fixture
def drift(monkeypatch: pytest.MonkeyPatch) -> Callable[[], dict[str, int | float]]:
    """The gauge's exported value for each category."""
    exported = Exported()
    monkeypatch.setattr(metrics, "_drift_items", exported.meter.create_gauge("maintenance.drift.items"))
    return lambda: {str(labels["lance.maintenance.category"]): value for labels, value in exported.points("maintenance.drift.items")}


def _run(tmp_path: Path, maintenance: OpenedPool, *, walk: bool) -> mod.ReconcileReport:
    settings = MaintenanceSettings(s3_bucket="lance-catalog", s3_access_key_id="unit", s3_secret_access_key=SecretStr("unit"))
    (tmp_path / "control").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    return maintenance.run(
        mod.reconcile_walking if walk else mod.reconcile,
        settings,
        None,
        control_root=f"file://{tmp_path / 'control'}",
        namespace_root=f"file://{tmp_path / 'data'}",
        bucket_client=_StrayBuckets(),
    ).report


def test_the_gauge_receives_exactly_what_the_report_carries(
    tmp_path: Path, drift: Callable[[], dict[str, int | float]], opened_maintenance_pool: OpenedPool
) -> None:
    report = _run(tmp_path, opened_maintenance_pool, walk=True)

    series = drift()
    assert report.counts["orphan_buckets"] == 2, "the stray buckets were not counted, so the values below would compare zeros"
    assert series.keys() == report.counts.keys(), (
        "the metric and the report disagree about which categories were checked: "
        f"only-report={sorted(report.counts.keys() - series.keys())}, only-metric={sorted(series.keys() - report.counts.keys())}"
    )
    assert series == report.counts, "the metric carries different VALUES than the report"


def test_a_run_that_walks_no_storage_still_records_what_was_checked(
    tmp_path: Path, drift: Callable[[], dict[str, int | float]], opened_maintenance_pool: OpenedPool
) -> None:
    """The hourly audit walks no storage. A zero for what it did not check would tell an alert that all is well."""
    report = _run(tmp_path, opened_maintenance_pool, walk=False)

    series = drift()
    assert series, "nothing was recorded on a run that walks no storage"
    assert {"unregistered_datasets", "absent_datasets"}.isdisjoint(series), "an unwalked category was recorded as zero, which reads as clean"
    assert series.keys() == report.counts.keys(), "the metric and the report disagree on a run that walks no storage"
