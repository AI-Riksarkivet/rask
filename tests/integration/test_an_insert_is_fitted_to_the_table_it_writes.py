"""The insert door casts a caller's rows to the columns of the table it commits to, and refuses rows it cannot cast.

Clients guess types: a browser's Arrow library sends every number as float64, which Lance would not append to an int64
column.
"""

from typing import TYPE_CHECKING, Final

import httpx2
import lance
import pyarrow as pa
import pytest
from lance_namespace import AlterTableAlterColumnsRequest
from lance_namespace_urllib3_client.models import AlterColumnsEntry

from catalog.services.table_claims import DoorTable
from catalog.services.tables.schema import alter_columns
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.storage.options import StorageOptions


if TYPE_CHECKING:
    from fastapi.testclient import TestClient

ARROW_STREAM: Final = {"content-type": ARROW_STREAM_MEDIA_TYPE}
TABLE: Final = "/v1/table/lance_catalog$db$t"
KEY: Final = "3f2b8c1a-7d4e-4f6a-9b0c-5e1d2a3b4c5d"
TEXTS: Final = pa.array(["a", "b"])


def _create(client: TestClient, rows: pa.Table) -> str:
    """Create the table from `rows`, and return its location."""
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    created = client.post(f"{TABLE}/create", content=encode_arrow_stream(rows), headers=ARROW_STREAM)
    assert created.status_code == 200, created.text
    return created.json()["location"]


def _insert(client: TestClient, rows: pa.Table, **headers: str) -> httpx2.Response:
    return client.post(f"{TABLE}/insert", content=encode_arrow_stream(rows), headers={**ARROW_STREAM, **headers})


def _rows(location: str) -> pa.Table:
    return lance.dataset(location).to_table()


def test_columns_are_matched_by_name_and_cast(real_ns_client: TestClient) -> None:
    held = pa.schema([pa.field("id", pa.int64(), nullable=False), pa.field("tag", pa.string())])
    location = _create(real_ns_client, pa.table({"id": [1], "tag": ["a"]}, schema=held))

    inserted = _insert(real_ns_client, pa.table({"tag": pa.array(["b"]), "id": pa.array([2.0], pa.float64())}))

    assert inserted.status_code == 200, inserted.text
    assert _rows(location).to_pydict() == {"id": [1, 2], "tag": ["a", "b"]}


def test_rows_that_waited_past_a_type_change_are_cast_to_the_new_type(real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The change lands while the insert waits for its commit turn."""
    location = _create(real_ns_client, pa.table({"id": pa.array([1], pa.int32())}))
    wait = DoorTable.wait_for_turn

    def widened_meanwhile(door: DoorTable, ref: str | None, *, mine: str | None = None) -> None:
        # The change waits for a turn of its own.
        monkeypatch.setattr(DoorTable, "wait_for_turn", wait)
        request = AlterTableAlterColumnsRequest(alterations=[AlterColumnsEntry(path="id", data_type={"type": "int64"})])
        alter_columns(door, StorageOptions(), request, transaction_properties={"rask.operation": "alter_columns"})
        wait(door, ref, mine=mine)

    monkeypatch.setattr(DoorTable, "wait_for_turn", widened_meanwhile)

    inserted = _insert(real_ns_client, pa.table({"id": pa.array([2], pa.int32())}))

    assert inserted.status_code == 200, inserted.text
    assert _rows(location).equals(pa.table({"id": pa.array([1, 2], pa.int64())}))


@pytest.mark.parametrize(
    ("tags", "rows", "refusal"),
    [
        pytest.param(TEXTS, {"id": [2]}, "missing column(s): tag", id="a-column-left-out"),
        pytest.param(TEXTS, {"id": [2], "tag": ["b"], "OOPS": ["gone"]}, "column(s) the table does not have: OOPS", id="a-column-the-table-lacks"),
        pytest.param(TEXTS, {"id": [4.5], "tag": ["b"]}, "don't match the table schema", id="a-value-its-column-cannot-hold"),
        pytest.param(
            pa.array([1, 2], pa.time32("s")), {"id": [2], "tag": pa.array([999_999], pa.int32())}, "don't match the table schema", id="a-time-past-the-day"
        ),
        pytest.param(
            pa.array([0, 86_400_000], pa.date64()), {"id": [2], "tag": pa.array([5], pa.int64())}, "don't match the table schema", id="a-date-within-a-day"
        ),
    ],
)
def test_rows_that_do_not_fit_are_refused_and_the_corrected_retry_runs_under_the_same_key(
    real_ns_client: TestClient, tags: pa.Array, rows: dict[str, list[object] | pa.Array], refusal: str
) -> None:
    location = _create(real_ns_client, pa.table({"id": [1], "tag": tags[:1]}))

    refused = _insert(real_ns_client, pa.table(rows), **{"Idempotency-Key": KEY})
    corrected = _insert(real_ns_client, pa.table({"id": [2], "tag": tags[1:]}), **{"Idempotency-Key": KEY})

    assert (refused.status_code, refused.json().get("code")) == (400, 13), refused.text
    assert refusal in refused.json()["detail"]
    assert corrected.status_code == 200, corrected.text
    assert _rows(location).to_pydict() == {"id": [1, 2], "tag": tags.to_pylist()}
