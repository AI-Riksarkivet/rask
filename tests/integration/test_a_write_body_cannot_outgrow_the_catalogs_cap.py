"""A small write body that would grow past `LANCE_MAX_BODY_BYTES` in the catalog's memory is refused, nothing written.

The bytes sent say little: a body can declare values it does not carry, hold compressed buffers, or repeat one dictionary
value in every row (656 bytes became 1 GB). The cap is 1 MiB here, which the middleware does not see, since it read its
own at import.
"""

from typing import TYPE_CHECKING

import pyarrow as pa
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from tests.measured_pools import measured_pool
from tests.shared_views import shared_views


if TYPE_CHECKING:
    from fastapi.testclient import TestClient


_CAP = 1024 * 1024

ARROW_STREAM = {"content-type": ARROW_STREAM_MEDIA_TYPE}
INVALID_INPUT = 13


def _stream(table: pa.Table, compression: str | None = None) -> bytes:
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema, options=pa.ipc.IpcWriteOptions(compression=compression)) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


@pytest.fixture
def capped(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> TestClient:
    """A client on the real backend. The cap is set before the catalog first reads its settings."""
    monkeypatch.setenv("LANCE_MAX_BODY_BYTES", str(_CAP))
    client: TestClient = request.getfixturevalue("real_ns_client")
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    seeded = client.post(
        "/v1/table/lance_catalog$db$t/create", content=_stream(pa.table({"id": pa.array([1, 2, 3], pa.int64()), "s": ["a", "b", "c"]})), headers=ARROW_STREAM
    )
    assert seeded.status_code == 200, seeded.text
    assert client.post("/v1/table/lance_catalog$db$t/branches/create", json={"name": "work"}).status_code == 200
    return client


def _rows(client: TestClient, table: str, branch: str | None) -> int:
    counted = client.post(f"/v1/table/{table}/count_rows", json={"branch": branch} if branch else {})
    assert counted.status_code == 200, counted.text
    return int(counted.text)


#: It has the table's own column names, so only the cap can refuse it. A million nulls are 16 MB as the table's types.
_DECLARING = _stream(pa.table({"id": pa.nulls(10**6), "s": pa.nulls(10**6)}))
_INFLATING = _stream(pa.table({"id": pa.array([4, 5], pa.int64()), "s": ["x" * (2 * _CAP), "y" * (2 * _CAP)]}), "lz4")
#: 1,000 rows name one text of 10 KiB, which Lance writes for each.
_SHARING = _stream(pa.table({"id": pa.array(range(4, 1004), pa.int64()), "s": shared_views("x" * 10240, 1000)}))
_LONG_JSON = _stream(pa.table({"doc": pa.array(["1", "[" + ",".join(["{}"] * 20_000) + "]"], pa.json_(pa.string()))}))
#: 12,000 blobs of one byte in structs, inside an extension. Lance takes 360 bytes for each.
_BLOB_STRUCTS = pa.StructArray.from_arrays([pa.array([b"x"] * 12_000)], fields=[pa.field("b", pa.binary(), metadata={"lance-encoding:blob": "true"})])
_TINY_BLOBS = _stream(pa.table({"v": pa.ExtensionArray.from_storage(pa.opaque(_BLOB_STRUCTS.type, "a", "b"), _BLOB_STRUCTS)}))


@pytest.mark.parametrize(
    ("door", "branch", "body"),
    [
        pytest.param("lance_catalog$db$new/create", None, _DECLARING, id="create-bytes-declaring-a-million-rows"),
        pytest.param("lance_catalog$db$t/insert", None, _INFLATING, id="insert-main-an-lz4-body-inflating-to-4-MiB"),
        pytest.param("lance_catalog$db$t/insert", "work", _DECLARING, id="insert-branch-bytes-declaring-a-million-rows"),
        pytest.param(
            "lance_catalog$db$t/merge_insert?on=id&when_not_matched_insert_all=true", None, _INFLATING, id="merge-main-an-lz4-body-inflating-to-4-MiB"
        ),
        pytest.param(
            "lance_catalog$db$t/merge_insert?on=id&when_not_matched_insert_all=true", "work", _DECLARING, id="merge-branch-bytes-declaring-a-million-rows"
        ),
        pytest.param("lance_catalog$db$new/create", None, _SHARING, id="create-rows-sharing-one-text"),
        pytest.param("lance_catalog$db$t/merge_insert?on=id&when_not_matched_insert_all=true", None, _SHARING, id="merge-main-rows-sharing-one-text"),
        pytest.param("lance_catalog$db$new/create", None, _LONG_JSON, id="create-a-json-value-of-many-objects"),
        pytest.param("lance_catalog$db$new/create", None, _TINY_BLOBS, id="create-many-tiny-blobs"),
    ],
)
def test_a_body_the_catalog_cannot_hold_is_refused_at_every_write_door(capped: TestClient, door: str, branch: str | None, body: bytes) -> None:
    assert len(body) < _CAP // 8, "the body is over the cap as sent, so this would not test what it becomes"
    separator = "&" if "?" in door else "?"
    query = f"{separator}branch={branch}" if branch else ""

    refused = capped.post(f"/v1/table/{door}{query}", content=body, headers=ARROW_STREAM)

    assert refused.status_code == 400, f"{refused.status_code} {refused.text[:300]}"
    assert refused.json().get("code") == INVALID_INPUT, refused.json()
    if door.endswith("/create"):
        assert capped.post("/v1/table/lance_catalog$db$new/describe", json={}).status_code == 404, "a refused create left a table behind"
    else:
        assert _rows(capped, "lance_catalog$db$t", branch) == 3, "a refused write must write no rows"


@pytest.mark.parametrize(("rows", "fits"), [pytest.param(50_000, True, id="widening-within-the-cap"), pytest.param(200_000, False, id="widening-past-the-cap")])
def test_a_widened_insert_answers_the_same_on_both_arms(capped: TestClient, rows: int, fits: bool) -> None:  # noqa: FBT001 — parametrized
    """Rows of int32 double in size as the table's int64. Main and a branch must refuse, or accept and count, alike."""
    assert (
        capped.post("/v1/table/lance_catalog$db$w/create", content=_stream(pa.table({"id": pa.array([0], pa.int64())})), headers=ARROW_STREAM).status_code
        == 200
    )
    assert capped.post("/v1/table/lance_catalog$db$w/branches/create", json={"name": "work"}).status_code == 200
    body = _stream(pa.table({"id": pa.array(range(rows), pa.int32())}))
    assert len(body) < _CAP, "the caller's body is over the cap as sent"

    answers = [capped.post(f"/v1/table/lance_catalog$db$w/insert{query}", content=body, headers=ARROW_STREAM) for query in ("", "?branch=work")]

    if fits:
        assert [(a.status_code, a.json().get("num_inserted_rows")) for a in answers] == [(200, rows), (200, rows)], [a.text[:200] for a in answers]
    else:
        assert [a.status_code for a in answers] == [400, 400], [a.text[:200] for a in answers]
        assert all("as the table's column types" in a.json()["detail"] for a in answers), [a.json()["detail"] for a in answers]
        assert (_rows(capped, "lance_catalog$db$w", None), _rows(capped, "lance_catalog$db$w", "work")) == (1, 1)


def test_a_dictionary_is_refused_before_the_cast_expands_it(capped: TestClient) -> None:
    """5,000 rows that share one 10 KiB value are 60 KB sent and 50 MB in the table. The refusal must come before that
    memory is taken."""
    label = pa.DictionaryArray.from_arrays(pa.array([0] * 5000, pa.int8()), pa.array(["x" * 10240]))
    body = _stream(pa.table({"id": pa.array(range(10, 5010), pa.int64()), "s": label}))
    with measured_pool() as pool:
        refused = capped.post("/v1/table/lance_catalog$db$t/insert", content=body, headers=ARROW_STREAM)

    assert refused.status_code == 400, refused.text[:300]
    assert "as the table's column types" in refused.json()["detail"], refused.json()
    assert pool.max_memory() < 8 * 1024 * 1024, f"the refusal allocated {pool.max_memory():,} bytes: the cast ran first"
    assert _rows(capped, "lance_catalog$db$t", None) == 3


@pytest.mark.parametrize(
    ("fields", "of"),
    [
        pytest.param(200, pa.int64(), id="10050-arrays-in-90-KB"),
        pytest.param(30, pa.dictionary(pa.int32(), pa.string()), id="1550-arrays-and-1500-dictionaries"),
    ],
)
def test_the_arrays_a_cast_adds_are_counted(capped: TestClient, fields: int, of: pa.DataType) -> None:
    """50 batches of one null each become an array for each field of the struct, and one more for each dictionary."""
    wide = pa.struct([pa.field(f"f{n}", of) for n in range(fields)])
    created = capped.post("/v1/table/lance_catalog$db$w/create", content=_stream(pa.table({"wide": pa.nulls(1, wide)})), headers=ARROW_STREAM)
    assert created.status_code == 200, created.text

    body = _stream(pa.table({"wide": pa.chunked_array([pa.nulls(1)] * 50)}))
    refused = capped.post("/v1/table/lance_catalog$db$w/insert", content=body, headers=ARROW_STREAM)

    assert refused.status_code == 400, refused.text[:300]
    assert "as the table's column types" in refused.json()["detail"], refused.json()
    assert _rows(capped, "lance_catalog$db$w", None) == 1
