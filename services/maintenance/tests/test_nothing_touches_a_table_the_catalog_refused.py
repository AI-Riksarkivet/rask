"""When the catalog gives no credential for a table, the pass ends there.

A cleanup after that would run on the credential the dataset was opened with, which is the service's own.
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
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from tests.vend_answers import vended

from maintenance.core.config import MaintenanceSettings
from maintenance.services import table_pass
from maintenance.services.expiry import DatasetResult
from maintenance.services.plan import DatasetPlan


CATALOG = "http://catalog.test"
TABLE_ID = "acme-bronze$events"
VEND_URL = f"{CATALOG}/management/v1/table/{TABLE_ID}/credentials"
#: Where the catalog governs `TABLE_ID` in the crossing case: not the dataset the sweep holds.
ELSEWHERE = "s3://acme-bucket/medallion/bronze"
#: Keep only the newest version, so a cleanup that runs is visible as a version count.
CLEANUP_EVERYTHING = DatasetPlan(older_than=timedelta(0), retain_versions=1)
PERMISSION_DENIED = {
    "type": "https://lance.org/problems/permissiondeniederror",
    "title": "PermissionDeniedError",
    "status": 403,
    "code": 15,
    "detail": f"permission denied: can_maintain on table:{TABLE_ID}",
}
TABLE_NOT_FOUND = {
    "type": "https://lance.org/problems/tablenotfounderror",
    "title": "TableNotFoundError",
    "status": 404,
    "code": 4,
    "detail": f"Table not found: table id '{TABLE_ID}'",
}
UNAUTHENTICATED = {"title": "UnauthenticatedError", "status": 401, "code": 16, "detail": "the presented credential may not claim 'service-maintenance'"}

#: The vend door's answer, given the dataset's uri (a covering location names it).
type VendAnswer = Callable[[str], httpx.Response]


pytestmark = pytest.mark.usefixtures("catalog_calls_carry_no_identity")


def _indexed(tmp_path: Path) -> str:
    """A table of seven versions: six writes, and a BTREE index built after the first."""
    uri = str(tmp_path / "t.lance")
    for i in range(6):
        rows = pa.table({"id": pa.array(range(i * 10, (i + 1) * 10), pa.int64())})
        if i == 0:
            lance.write_dataset(rows, uri, mode="create", data_storage_version="2.2")
            lance.dataset(uri).create_scalar_index("id", "BTREE")
        else:
            lance.write_dataset(rows, uri, mode="append")
    return uri


def _vended_at(location: str | None) -> VendAnswer:
    """A write credential for `location`, or for the dataset itself when that is `None`."""
    options = {"aws_access_key_id": "VENDED", "aws_secret_access_key": "vended-secret"}
    return lambda uri: httpx.Response(200, json=vended(options, location=location or uri))


def _refused(status: int, body: dict[str, Any]) -> VendAnswer:
    return lambda _uri: httpx.Response(status, json=body)


def _execute(maintain_one: Callable[..., DatasetResult], uri: str, *, vend: VendAnswer) -> DatasetResult:
    settings = MaintenanceSettings.model_validate({"s3_bucket": "lake", "catalog_url": CATALOG, "min_versions_to_expire": 1})
    with respx.mock(assert_all_called=False) as router:
        router.post(VEND_URL).mock(return_value=vend(uri))
        return maintain_one(uri, settings, plan=CLEANUP_EVERYTHING, table_id=TABLE_ID)


REFUSALS = [
    pytest.param(_refused(403, PERMISSION_DENIED), "vend_denied", TABLE_ID, id="vend-door-403"),
    pytest.param(_refused(404, TABLE_NOT_FOUND), "table_not_governed", TABLE_ID, id="vend-door-404"),
    pytest.param(_vended_at(ELSEWHERE), "governed_elsewhere", None, id="vend-location-elsewhere"),
    pytest.param(_refused(401, UNAUTHENTICATED), "unauthenticated", None, id="vend-door-401"),
]


@pytest.mark.parametrize(("vend", "gate", "refused_table_id"), REFUSALS)
def test_a_refused_table_is_not_cleaned(
    *, tmp_path: Path, maintain_one: Callable[..., DatasetResult], vend: VendAnswer, gate: str, refused_table_id: str | None
) -> None:
    uri = _indexed(tmp_path)

    result = _execute(maintain_one, uri, vend=vend)

    assert len(lance.dataset(uri).versions()) == 7, "a refused table had its versions cleaned up"
    assert result.old_versions_removed == 0, result.old_versions_removed
    assert (result.refused_by, result.error) == (gate, None), (result.refused_by, result.error)
    assert result.refused is not None and TABLE_ID in result.refused, f"the refusal carries no reason: {result.refused!r}"
    assert result.refused_table_id == refused_table_id, result.refused_table_id
    assert result.data_storage_version == "2.2", f"the refusal dropped the manifest's version from the census: {result.data_storage_version!r}"


def test_a_vend_naming_no_location_is_no_answer_and_cleans_nothing(
    tmp_path: Path, maintain_one: Callable[..., DatasetResult], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a location the pass cannot tell whether the credential is for this dataset. It fails, and the next one asks
    again.

    The span names the failure by its class: the error's text names the table, and a span leaves the process."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(table_pass, "tracer", provider.get_tracer("test"))
    uri = _indexed(tmp_path)
    options = {"aws_access_key_id": "VENDED", "aws_secret_access_key": "vended-secret"}

    result = _execute(maintain_one, uri, vend=lambda _uri: httpx.Response(200, json=vended(options)))

    assert len(lance.dataset(uri).versions()) == 7, "a table whose vend names no location had its versions cleaned up"
    assert (result.refused_by, result.error_type) == (None, "VendUndecided"), (result.refused_by, result.error)
    (span,) = exporter.get_finished_spans()
    assert (span.status.status_code, span.status.description, (span.attributes or {}).get("error.type")) == (
        StatusCode.ERROR,
        "VendUndecided",
        "VendUndecided",
    )
