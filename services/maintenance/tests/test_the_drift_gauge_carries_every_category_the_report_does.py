"""The drift METRIC and the drift REPORT must carry the same categories.

The gauge exists because the report gates the trash purge and answers whether the estate's storage
state is understood — "a number only a reader of pod logs can see is one no alert can fire on", in the
recorder's own words. It was emitted from inside `build_report`, which compares three STORES, while
the storage walk runs afterwards and attaches the categories that read STORAGE: `unregistered_datasets`
and `absent_datasets`.

MEASURED LIVE 2026-09-24. The pod logged more categories than GreptimeDB held — confirmed by querying the
missing ones by name (`NO SERIES`) over a two-hour range. One of them was NON-ZERO, `absent_datasets=9`,
and the estate was refusing to reclaim bytes for a reason no dashboard or alert could show.

THE FIX IS POSITION, NOT CONTENT, and this test pins the position by its consequence rather than by
reading the source: drive the real `reconcile()` and require the recorded keys to equal the reported
keys. A future pass that adds a category after the recorder reds this the same day.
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
    """Two buckets no warehouse claims, so `orphan_buckets` is checked and counts 2, and a gauge that carried a category
    without its count would differ from the report."""

    def list_buckets(self) -> dict[str, Any]:
        return {"Buckets": [{"Name": "stray-a"}, {"Name": "stray-b"}]}


@pytest.fixture
def drift(monkeypatch: pytest.MonkeyPatch) -> Callable[[], dict[str, int | float]]:
    """The gauge's exported series, each category its label names and the value it carries."""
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
    """The recorder's own discipline: a category that was not checked is OMITTED, never zeroed. The hourly audit walks
    no storage, and must not turn the walk's categories into a false zero on the series an alert fires from."""
    report = _run(tmp_path, opened_maintenance_pool, walk=False)

    series = drift()
    assert series, "nothing was recorded on a run that walks no storage"
    assert {"unregistered_datasets", "absent_datasets"}.isdisjoint(series), "an unwalked category was recorded as zero, which reads as clean"
    assert series.keys() == report.counts.keys(), "the metric and the report disagree on a run that walks no storage"
