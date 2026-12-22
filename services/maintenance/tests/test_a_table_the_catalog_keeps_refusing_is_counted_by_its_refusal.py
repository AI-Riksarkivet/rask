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

from maintenance.core import metrics
from maintenance.core.config import MaintenanceSettings
from maintenance.services.expiry import DatasetResult
from maintenance.services.plan import DatasetPlan


CATALOG = "http://catalog.test"
TABLE_ID = "acme-bronze$events"
VEND_URL = f"{CATALOG}/management/v1/table/{TABLE_ID}/credentials"
PERMISSION_DENIED = {"title": "PermissionDeniedError", "status": 403, "code": 15, "detail": f"permission denied: can_maintain on table:{TABLE_ID}"}

type Recorded = list[tuple[int, dict[str, Any] | None]]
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


def test_a_vend_refusal_is_counted_as_a_parked_table_under_its_door(
    *, tmp_path: Path, maintain_one: Callable[..., DatasetResult], parked_added: Recorded, refused_added: Recorded
) -> None:
    metrics.create_task_series(())

    _execute(maintain_one=maintain_one, uri=_written(tmp_path, fragments=3), vend=_refused(403, PERMISSION_DENIED))

    # The worker creates each refusal's series at 0 when it starts, so that an alert sees the first one as an increase.
    assert parked_added == [
        (0, {"lance.maintenance.refused_by": "vend_denied"}),
        (0, {"lance.maintenance.refused_by": "table_not_governed"}),
        (1, {"lance.maintenance.refused_by": "vend_denied"}),
    ], parked_added
    assert refused_added == [(1, {"lance.maintenance.refused_by": "vend_denied"})], (
        f"the refusal reached the datasets counter unlabelled or not at all: {refused_added}"
    )
