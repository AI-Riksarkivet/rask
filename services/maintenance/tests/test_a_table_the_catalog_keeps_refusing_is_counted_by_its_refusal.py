"""A table whose id the catalog refuses is never maintained, so `maintenance.tables.parked` counts it for an alert.

A credential for another location, or a 401 to maintenance itself, says nothing about the table's grants and is not
counted there.
"""

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import lance
import pyarrow as pa
import pytest
import respx
from tests.exported_points import Exported

from maintenance.core import metrics
from maintenance.core.config import MaintenanceSettings
from maintenance.services.expiry import DatasetResult
from maintenance.services.plan import DatasetPlan
from maintenance.services.queue_sampler import SAMPLED_CONSUMERS
from maintenance.services.tasks import create_series


CATALOG = "http://catalog.test"
TABLE_ID = "acme-bronze$events"
VEND_URL = f"{CATALOG}/management/v1/table/{TABLE_ID}/credentials"
PERMISSION_DENIED = {"title": "PermissionDeniedError", "status": 403, "code": 15, "detail": f"permission denied: can_maintain on table:{TABLE_ID}"}

#: The vend door's answer, given the dataset's uri (a covering location names it).
type VendAnswer = Callable[[str], httpx.Response]


pytestmark = pytest.mark.usefixtures("catalog_calls_carry_no_identity")


def _written(tmp_path: Path, *, fragments: int) -> str:
    uri = str(tmp_path / "t.lance")
    for i in range(fragments):
        rows = pa.table({"id": pa.array(range(i * 10, (i + 1) * 10), pa.int64())})
        lance.write_dataset(rows, uri, mode="create" if i == 0 else "append")
    return uri


def _refused(status: int, body: dict[str, Any]) -> VendAnswer:
    return lambda _uri: httpx.Response(status, json=body)


def _execute(maintain_one: Callable[..., DatasetResult], uri: str, *, vend: VendAnswer) -> DatasetResult:
    """One dataset's pass through the real vend client."""
    settings = MaintenanceSettings.model_validate({"s3_bucket": "lake", "catalog_url": CATALOG, "min_versions_to_expire": 1})
    with respx.mock(assert_all_called=False) as router:
        router.post(VEND_URL).mock(return_value=vend(uri))
        return maintain_one(uri, settings, plan=DatasetPlan(older_than=timedelta(0), retain_versions=1), table_id=TABLE_ID)


@pytest.fixture
def exported(monkeypatch: pytest.MonkeyPatch) -> Exported:
    """What the worker exports of the counts that alerts on its passes and its queue read."""
    exported = Exported()
    for instrument, name in (
        ("_tables_parked", "maintenance.tables.parked"),
        ("_refused", "maintenance.datasets.refused"),
        ("_datasets_swept", "maintenance.datasets.swept"),
        ("_base_fragments_holding_deleted_rows", "maintenance.base_fragments.holding_deleted_rows"),
        ("_queue_unsampled", "maintenance.queue.unsampled"),
    ):
        monkeypatch.setattr(metrics, instrument, exported.meter.create_counter(name))
    return exported


def test_a_vend_refusal_is_counted_as_a_parked_table_under_its_door(tmp_path: Path, maintain_one: Callable[..., DatasetResult], exported: Exported) -> None:
    """The worker exports each series at 0 from its start, or an alert would not see the first refusal as an increase."""

    def refusals(name: str) -> dict[object, int | float]:
        return {attributes.get("lance.maintenance.refused_by"): value for attributes, value in exported.points(name)}

    create_series(SAMPLED_CONSUMERS)

    by_grant = {"vend_denied": 0, "table_not_governed": 0}
    by_gate = by_grant | dict.fromkeys(
        ("manifest_flags", "invalid_ref", "nested_branch", "governed_elsewhere", "unauthenticated", "vending_not_direct", "unnamed", "unidentified"), 0
    )
    assert (refusals("maintenance.tables.parked"), refusals("maintenance.datasets.refused")) == (by_grant, by_gate)
    assert exported.points("maintenance.datasets.swept") == [({}, 0)]
    assert exported.points("maintenance.base_fragments.holding_deleted_rows") == [({}, 0)]
    assert exported.points("maintenance.queue.unsampled") == [
        *(({"lance.maintenance.consumer": consumer}, 0) for consumer in ("maintenance-due", "maintenance-store-events", "maintenance-worker")),
        *(({"lance.maintenance.stream": stream}, 0) for stream in ("MAINTENANCE_SCHEDULES", "MAINTENANCE_TASKS", "STORE_EVENTS")),
    ]

    _execute(maintain_one=maintain_one, uri=_written(tmp_path, fragments=3), vend=_refused(403, PERMISSION_DENIED))

    refused = {"vend_denied": 1}
    assert (refusals("maintenance.tables.parked"), refusals("maintenance.datasets.refused")) == (by_grant | refused, by_gate | refused)
