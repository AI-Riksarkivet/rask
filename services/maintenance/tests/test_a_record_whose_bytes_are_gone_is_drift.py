"""The daily scan reports a table whose catalog record names a location where the store holds nothing.

A record holds a path relative to the warehouse's root for a table the catalog created, and an absolute URI for a
registered one.
"""

import pytest

from maintenance.services.reconcile import ReconcileReport, Sources, _absent_datasets, _registration_drift


ROOT = "s3://lance-catalog"


@pytest.mark.parametrize(
    ("registered", "discovered", "trashed", "absent"),
    [
        pytest.param(
            {"bronze$events": (ROOT, "s3://lance-catalog/medallion/bronze")},
            {"s3://lance-catalog/bronze/pages"},
            set(),
            [("bronze$events", "s3://lance-catalog/medallion/bronze")],
            id="location-absent",
        ),
        pytest.param({"bronze$pages": (ROOT, "s3://lance-catalog/bronze/pages")}, {"s3://lance-catalog/bronze/pages"}, set(), [], id="bytes-present"),
        # A relative location is reported under its root, so that an operator can go and look.
        pytest.param({"ns$t": (ROOT, "a1b2c3d4_ns$t")}, {f"{ROOT}/a1b2c3d4_ns$t"}, set(), [], id="relative-location-present"),
        pytest.param({"ns$t": (ROOT, "a1b2c3d4_ns$t")}, set(), set(), [("ns$t", f"{ROOT}/a1b2c3d4_ns$t")], id="relative-location-absent"),
        # A declared table has no storage yet, and its record no location.
        pytest.param({"ns$reserved": (ROOT, None)}, set(), set(), [], id="declared-only-table"),
        # The trash holds the location as `describe_table` answers it, percent-encoded.
        pytest.param(
            {"ns$dropped": (ROOT, "a1b2c3d4_ns$räksmörgås")},
            set(),
            {f"{ROOT}/a1b2c3d4_ns$r%C3%A4ksm%C3%B6rg%C3%A5s"},
            [],
            id="dropped-as-the-catalog-spells-it",
        ),
    ],
)
def test_a_record_is_drift_only_when_its_resolved_location_is_absent(
    registered: dict[str, tuple[str, str | None]], discovered: set[str], trashed: set[str], absent: list[tuple[str, str]]
) -> None:
    found = _absent_datasets(registered=registered, discovered=discovered, trashed=trashed)
    assert [(f.table, f.location) for f in found] == absent


def _drift(registered: dict[str, tuple[str, str | None]], datasets: list[str], walked: list[str]) -> ReconcileReport:
    report = ReconcileReport(checked_at="now")
    sources = Sources(tables=[], table_locations=registered, trash=[])
    _registration_drift(report, sources, [(uri, uri.removeprefix("s3://")) for uri in datasets], walked_buckets=walked)
    return report


def test_an_empty_bucket_that_was_walked_still_reports_its_absent_records() -> None:
    """A bucket that was walked and holds nothing must not be taken for one that nobody walked."""
    report = _drift({"ns$t": ("s3://wh", "s3://wh/dead")}, datasets=[], walked=["wh"])
    assert [f.table for f in report.absent_datasets] == ["ns$t"]
    assert report.counts["absent_datasets"] == 1
    assert report.incomplete == []


def test_a_bucket_nobody_walked_is_unknown_rather_than_clean() -> None:
    report = _drift({"ns$t": ("s3://elsewhere", "s3://elsewhere/dead")}, datasets=[], walked=["wh"])
    assert report.absent_datasets == []
    assert report.counts["absent_datasets"] == 0
    assert [i.reason for i in report.incomplete] == ["ns$t is registered at s3://elsewhere/dead, outside every scanned bucket — its bytes were not looked for"]
