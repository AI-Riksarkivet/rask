"""An Arrow body whose buffers do not match what it declares is refused, on main and on a branch, with nothing written.

Such a body can parse. Offsets that point past its values would store memory from outside the request in the table
(pylance 12). Others make the reader, or the reader of an extension type, raise errors of its own, which must still
answer 400.
"""

import struct
from decimal import Decimal
from typing import TYPE_CHECKING

import pyarrow as pa
import pyarrow.ipc as ipc
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


if TYPE_CHECKING:
    from fastapi.testclient import TestClient

ARROW_STREAM = {"content-type": ARROW_STREAM_MEDIA_TYPE}
INVALID_INPUT = 13
TABLE = "lance_catalog$db$t"


def _table(ids: list[int], blobs: list[bytes], texts: list[str]) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64()), "v": pa.array(blobs, pa.binary()), "s": pa.array(texts, pa.string())})


def _tampered(good: bytes, bad: bytes) -> bytes:
    """Two new rows with the bytes `good` replaced by `bad`. The stream still parses."""
    body = encode_arrow_stream(_table([10, 11], [b"hello", b"world"], ["qq", "zz"]))
    assert body.count(good) == 1, "the bytes to tamper with are not unique in the stream"
    return body.replace(good, bad)


_END_OF_STREAM = b"\xff\xff\xff\xff\x00\x00\x00\x00"


def _messages(body: bytes) -> list[bytes]:
    return [message.serialize().to_pybytes() for message in ipc.MessageReader.open_stream(body)]


def _a_dictionary_batch_whose_id_names_no_field() -> bytes:
    """A schema with one dictionary, followed by a dictionary batch from another stream for id 1."""
    one = _messages(encode_arrow_stream(pa.table({"id": pa.array([10], pa.int64()), "d": pa.array(["cat"]).dictionary_encode()})))
    two = _messages(encode_arrow_stream(pa.table({"a": pa.array(["cat"]).dictionary_encode(), "b": pa.array(["dog"]).dictionary_encode()})))
    return b"".join([one[0], two[2], *one[1:], _END_OF_STREAM])


def _a_compressed_text_declaring(declared: int, codec: str) -> bytes:
    """A compressed `s` column that claims to be `declared` bytes long, which the reader would allocate."""
    table = pa.table({"id": pa.array([10], pa.int64()), "s": ["x" * 1003]})
    sink = pa.BufferOutputStream()
    with ipc.new_stream(sink, table.schema, options=ipc.IpcWriteOptions(compression=codec)) as writer:
        writer.write_table(table)
    body = sink.getvalue().to_pybytes()
    at = body.rindex(struct.pack("<q", 1003))
    return body[:at] + struct.pack("<q", declared) + body[at + 8 :]


_BINARY_OFFSETS = struct.pack("<iii", 0, 5, 10)


def _seeded(client: TestClient, branch: str | None) -> None:
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    created = client.post(
        f"/v1/table/{TABLE}/create", content=encode_arrow_stream(_table([1, 2, 3], [b"a", b"b", b"c"], ["x", "y", "z"])), headers=ARROW_STREAM
    )
    assert created.status_code == 200, created.text
    if branch is not None:
        made = client.post(f"/v1/table/{TABLE}/branches/create", json={"name": branch})
        assert made.status_code == 200, made.text


def _rows_on(client: TestClient, branch: str | None) -> int:
    counted = client.post(f"/v1/table/{TABLE}/count_rows", json={"branch": branch} if branch else {})
    assert counted.status_code == 200, counted.text
    return int(counted.text)


@pytest.mark.parametrize(
    ("door", "branch", "body"),
    [
        pytest.param("insert", None, b"this is not an arrow ipc stream", id="insert-main-a-body-that-is-not-arrow"),
        pytest.param("insert", "work", _tampered(_BINARY_OFFSETS, struct.pack("<iii", 0, 5, 65536)), id="insert-branch-binary-offsets-past-the-values-buffer"),
        pytest.param(
            "merge_insert?on=id&when_not_matched_insert_all=true",
            None,
            _a_compressed_text_declaring(2**50, "zstd"),
            id="merge_insert-main-a-zstd-buffer-declaring-2^50-bytes",
        ),
        pytest.param(
            "merge_insert?on=id&when_not_matched_insert_all=true",
            "work",
            _a_dictionary_batch_whose_id_names_no_field(),
            id="merge_insert-branch-a-dictionary-batch-whose-id-names-no-field",
        ),
    ],
)
def test_a_write_body_that_is_not_a_valid_arrow_stream_is_refused_and_writes_nothing(
    real_ns_client: TestClient, door: str, branch: str | None, body: bytes
) -> None:
    _seeded(real_ns_client, branch)
    separator = "&" if "?" in door else "?"
    query = f"{separator}branch={branch}" if branch else ""

    refused = real_ns_client.post(f"/v1/table/{TABLE}/{door}{query}", content=body, headers=ARROW_STREAM)

    assert refused.status_code == 400, f"the malformed body was not refused 400: {refused.status_code} {refused.text[:300]}"
    assert refused.json().get("code") == INVALID_INPUT, refused.json()
    assert str(refused.json().get("detail")).startswith("the request body is "), refused.json()
    assert _rows_on(real_ns_client, branch) == 3, "a refused write must write no rows"


#: Arrow IPC aligns to 8 bytes only, so a decimal128 after an int8 column misses the 16 it needs.
_DECIMAL_AFTER_INT8 = pa.table({"a": pa.array([1, 2, 3], pa.int8()), "d": pa.array([Decimal("1.5"), None, Decimal("2.25")], pa.decimal128(10, 2))})


def test_a_valid_body_that_ipc_leaves_unaligned_for_lance_writes_on_every_arm(real_ns_client: TestClient) -> None:
    """pylance 12 panics on a buffer that is not aligned for its type, so the catalog must align it first."""
    body = encode_arrow_stream(_DECIMAL_AFTER_INT8)
    assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200

    created = real_ns_client.post("/v1/table/lance_catalog$db$d/create", content=body, headers=ARROW_STREAM)
    assert created.status_code == 200, created.text
    assert real_ns_client.post("/v1/table/lance_catalog$db$d/branches/create", json={"name": "work"}).status_code == 200
    for door in ("insert", "merge_insert?on=a&when_not_matched_insert_all=true"):
        for query in ("", "branch=work"):
            separator = "&" if "?" in door else "?"
            written = real_ns_client.post(f"/v1/table/lance_catalog$db$d/{door}{separator + query if query else ''}", content=body, headers=ARROW_STREAM)
            assert written.status_code == 200, f"{door} {query or 'main'}: {written.status_code} {written.text[:300]}"

    counted = real_ns_client.post("/v1/table/lance_catalog$db$d/count_rows", json={"branch": "work"})
    assert (counted.status_code, counted.text) == (200, "6"), counted.text
