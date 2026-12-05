"""A refused dataset must reach the counter with the GATE that refused it.

Measured on the deployed estate 2026-09-24: **45.3-46.5% of every sweep is refused**, steady across
fourteen hours at ~600 datasets a tick. A standing condition that large has to be actionable, and the
unlabelled series could not say which of four things it was — somebody else's clone
(`protected_base`, true forever), a manifest feature a pylance upgrade would support
(`manifest_flags`), an unparseable branch directory (`invalid_ref`) or a missing grant
(`vend_denied`). Each has a different owner and a different fix.

THE BREAKDOWN ALREADY EXISTED AND STOPPED SHORT OF THE METRIC. `DatasetResult.refused_by` carries it
and `summarize_refusals` counts by it, into the sweep's one WARNING and the response body — the same
shape `maintenance.bytes.reclaimed` had before it reached a series.

THE ZERO STAYS UNLABELLED, and that is not an oversight: the caller cannot know which gates exist on a
tick that refused nothing, and a `lance.maintenance.refused_by="none"` would put a value in the label set that names
no gate. `sum(rate(...))` is unaffected; `sum by (lance_maintenance_refused_by)` reads the breakdown.
"""

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest

from maintenance.core.config import MaintenanceSettings
from maintenance.services.expiry import DatasetResult
from maintenance.services.plan import DatasetPlan


RECLAIM_ALL_BUT_THE_LATEST = DatasetPlan(older_than=timedelta(0), retain_versions=1)


def _ids(start: int, stop: int) -> pa.Table:
    return pa.table({"id": pa.array(range(start, stop), pa.int64())})


def _mixed_table(root: Path) -> str:
    """A 2.1 table with a 2.2 append: reader flag 256, which this pass cannot rewrite."""
    uri = str(root / "mixed.lance")
    lance.write_dataset(_ids(0, 4), uri, data_storage_version="2.1", enable_stable_row_ids=True)
    lance.write_dataset(_ids(4, 6), uri, mode="append", data_storage_version="2.2")
    return uri


def _table_with_old_versions(root: Path) -> str:
    """A 2.2 table of three versions: under a plan reclaiming all but the latest, the pass asks for a credential to write."""
    uri = str(root / "versioned.lance")
    lance.write_dataset(_ids(0, 2), uri, data_storage_version="2.2", enable_stable_row_ids=True)
    for start in (2, 4):
        lance.write_dataset(_ids(start, start + 2), uri, mode="append")
    return uri


@pytest.mark.parametrize(
    ("table", "plan", "gate"),
    [
        pytest.param(_mixed_table, None, "manifest_flags", id="a-layout-the-pass-cannot-rewrite"),
        pytest.param(_table_with_old_versions, RECLAIM_ALL_BUT_THE_LATEST, "vending_not_direct", id="a-deployment-with-no-door-to-vend-a-write"),
    ],
)
def test_a_refusal_carries_the_gate(  # noqa: PLR0913 — the case and the fixtures the pass is read through
    *,
    tmp_path: Path,
    maintain_one: Callable[..., DatasetResult],
    refused_added: list[tuple[int, dict[str, Any] | None]],
    parked_added: list[tuple[int, dict[str, Any] | None]],
    table: Callable[[Path], str],
    plan: DatasetPlan | None,
    gate: str,
) -> None:
    """A gate that says nothing about the table's grants parks no table: only the catalog's refusals of a vend reach
    `maintenance.tables.parked`. A deployment that names no catalog door to vend through signs no rewrite, by design."""
    result = maintain_one(table(tmp_path), MaintenanceSettings.model_validate({"s3_bucket": "b", "min_versions_to_expire": 1}), plan=plan)

    assert result.refused_by == gate, f"the dataset was not refused by {gate}: {result}"
    assert refused_added == [(1, {"lance.maintenance.refused_by": gate})], f"the gate did not reach the series: {refused_added}"
    assert parked_added == [], f"a refusal that is no answer about the table's grants was counted as a parked table: {parked_added}"
