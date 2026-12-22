"""The hourly audit reports a dataset that lies in a warehouse's bucket and that the catalog has no record of.

A dropped table's data stays on the store while it is in the trash, so the trash excuses a dataset as a registered table does.
"""

import pytest
from pydantic import SecretStr

from lakehouse.lancekit.base_refs import normalise
from maintenance.core.config import MaintenanceSettings
from maintenance.services import reconcile as mod
from maintenance.services.discovery import Discovery
from maintenance.services.naming import TableIds
from maintenance.services.reconcile import _unregistered_datasets


_TABLE = "s3://acme-wh/0d9c6f3e-7b2a-4c1e-9f5d-2a8b3c4d5e6f"


@pytest.mark.parametrize(
    ("discovered", "registered", "trashed", "named"),
    [
        pytest.param(
            ["s3://lance-catalog/m2proof_silver$m2-proof-1788537252"],
            [_TABLE],
            set(),
            ["s3://lance-catalog/m2proof_silver$m2-proof-1788537252"],
            id="no-table-record",
        ),
        # A branch lies under its table's `tree/` and is registered through the table's row.
        pytest.param([_TABLE, f"{_TABLE}/tree/work"], [_TABLE], set(), [], id="registered-with-its-branch"),
        # The trash holds the location as `describe_table` answers it, percent-encoded, and discovery lists the directory
        # as the store names it.
        pytest.param(
            ["s3://acme-wh/registered/räksmörgås"],
            [],
            {"s3://acme-wh/registered/r%C3%A4ksm%C3%B6rg%C3%A5s"},
            [],
            id="trashed-as-the-catalog-spells-it",
        ),
        pytest.param(
            ["s3://b/zeta", "s3://b/alpha", "s3://b/zeta"],
            [],
            set(),
            ["s3://b/alpha", "s3://b/zeta"],
            id="ordered-and-deduplicated",
        ),
    ],
)
def test_a_dataset_no_manifest_row_names_is_reported_by_its_location(discovered: list[str], registered: list[str], trashed: set[str], named: list[str]) -> None:
    names = TableIds(by_location={normalise(location): f"db$t{index}" for index, location in enumerate(registered)})

    found = _unregistered_datasets(discovered=discovered, names=names, trashed=trashed)

    assert [f.location for f in found] == named


def _category(monkeypatch: pytest.MonkeyPatch, sources: mod.Sources) -> mod.ReconcileReport:
    """The report of a walk that finds one dataset in one bucket."""
    monkeypatch.setattr(mod, "fs_and_base", lambda _uri, _opts: (object(), ""))
    monkeypatch.setattr(mod, "_scannable_buckets", lambda _r, _s, _src: ["lance-catalog"])
    monkeypatch.setattr(
        mod,
        "discover_datasets",
        lambda _fs, _bucket, max_depth=3: Discovery(uris=["s3://lance-catalog/0d9c6f3e-7b2a-4c1e-9f5d-2a8b3c4d5e6f"], truncated=[]),
    )

    settings = MaintenanceSettings(s3_bucket="lance-catalog", s3_access_key_id="unit", s3_secret_access_key=SecretStr("unit"))
    report = mod.ReconcileReport(checked_at="2026-09-20T00:00:00Z")
    mod._walk_storage(report, settings, sources)
    return report


@pytest.mark.parametrize(
    "sources",
    [
        pytest.param(mod.Sources(tables_error="catalog unreachable: connection refused"), id="table-listing"),
        pytest.param(mod.Sources(tables=[], trash_error="registry:trash: OSError: unreachable"), id="trash-index"),
    ],
)
def test_an_unread_input_reports_unavailable_rather_than_the_whole_estate(monkeypatch: pytest.MonkeyPatch, sources: mod.Sources) -> None:
    """A dataset counts as unregistered when the table listing and the trash do not name it, so with either unread every
    dataset would. The categories carry no count then, since a 0 would say that the check ran and found none."""
    report = _category(monkeypatch, sources)

    assert (report.unregistered_datasets, report.absent_datasets) == ([], []), "an unread input reported live datasets as drift"
    assert {"unregistered_datasets", "absent_datasets"}.isdisjoint(report.counts), "an unread category must not carry a count"
    assert {u.category for u in report.unavailable} == {"unregistered_datasets", "absent_datasets"}, (
        f"a category is silently absent rather than reported unavailable: {[(u.category, u.reason) for u in report.unavailable]}"
    )
