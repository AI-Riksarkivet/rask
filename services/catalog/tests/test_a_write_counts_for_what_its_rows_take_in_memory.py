"""A bulk write counts against the writes' bytes with what its rows take unpacked and cast, not with what was sent."""

import importlib
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx2
import psycopg
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.postgres_server import PostgresDatabase
from tests.shared_views import shared_views


_LIMIT = 1 << 20
#: As int64 these rows take 700 kB: one such write fits under the limit, and two do not.
_ROWS = 87_500
#: 4 kB of text, which counts for 170 times that while Lance converts it.
_JSON_VALUE = pa.array(["[" + ",".join(["{}"] * 1_350) + "]"], pa.json_(pa.string()))


@pytest.fixture
def narrow_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The catalog on a local root with `_LIMIT` bytes for its writes, which is read at import, so the module is reloaded."""
    import catalog.main
    from catalog.core.config import get_settings

    limits = {"LANCE_MAX_BODY_BYTES": str(_LIMIT), "LANCE_MAX_CONCURRENT_WRITE_BYTES": str(_LIMIT)}
    # A connection for each of the two writes, and one for what the process itself asks.
    wiring = {"LANCE_REST_IMPL": "dir", "LANCE_REST_ROOT": str(tmp_path / "root"), "RASK_DATABASE_POOL_SIZE": "3"}
    keys = {"LANCE_S3_ACCESS_KEY_ID": "test", "LANCE_S3_SECRET_ACCESS_KEY": "test"}
    try:
        with pytest.MonkeyPatch.context() as narrowed:
            for name, value in {**limits, **wiring, **keys}.items():
                narrowed.setenv(name, value)
            get_settings.cache_clear()
            importlib.reload(catalog.main)
            with TestClient(catalog.main.app) as client:
                yield client
    finally:
        get_settings.cache_clear()
        importlib.reload(catalog.main)
        get_settings.cache_clear()


def _compressed(rows: pa.Table) -> bytes:
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, rows.schema, options=pa.ipc.IpcWriteOptions(compression="zstd")) as writer:
        writer.write_table(rows)
    return bytes(sink.getvalue())


def _numbers(count: int, of_type: pa.DataType) -> pa.Table:
    return pa.table({"n": pa.array([0] * count, of_type)})


def _send(client: TestClient, table: str, door: str, body: bytes, key: str) -> httpx2.Response:
    headers = {"content-type": ARROW_STREAM_MEDIA_TYPE, "idempotency-key": key}
    return client.post(f"/v1/table/lance_catalog$db${table}/{door}", content=body, headers=headers)


def _rows_in(client: TestClient, table: str) -> int | None:
    """How many rows `table` has; `None` when there is no such table."""
    answer = client.post(f"/v1/table/lance_catalog$db${table}/count_rows", json={})
    return None if answer.status_code == 404 else answer.json()


@pytest.mark.parametrize(
    ("door", "body", "sent", "standing", "waits_on"),
    [
        # A create unpacks its rows before it claims its key.
        pytest.param("create", _compressed(_numbers(_ROWS, pa.int64())), _ROWS, None, "idempotency_keys", id="a-compressed-body-unpacked"),
        # An insert casts its rows once it has opened the table, and records the files it wrote after that.
        pytest.param(
            "insert",
            encode_arrow_stream(_numbers(_ROWS, pa.int8())),
            _ROWS,
            _numbers(1, pa.int64()),
            "committed_files",
            id="rows-cast-to-the-tables-type",
        ),
        pytest.param(
            "create", encode_arrow_stream(pa.table({"t": shared_views("x" * 10_000, 70)})), 70, None, "idempotency_keys", id="rows-that-share-one-text"
        ),
        pytest.param("create", encode_arrow_stream(pa.table({"j": _JSON_VALUE})), 1, None, "idempotency_keys", id="a-json-value"),
    ],
)
def test_a_write_whose_rows_would_take_those_held_past_the_bytes_is_refused_until_they_are_given_back(
    narrow_catalog: TestClient, catalog_database: PostgresDatabase, door: str, body: bytes, sent: int, standing: pa.Table | None, waits_on: str
) -> None:
    client = narrow_catalog
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    if standing is not None:
        for table in ("first", "second"):
            assert _send(client, table, "create", encode_arrow_stream(standing), str(uuid.uuid4())).status_code == 200
    rows_before = None if standing is None else standing.num_rows
    key = str(uuid.uuid4())

    with psycopg.connect(catalog_database.url) as holder, ThreadPoolExecutor(max_workers=2) as pool:
        # The write waits here holding its rows.
        holder.execute(sql.SQL("LOCK TABLE rask.{} IN SHARE MODE").format(sql.Identifier(waits_on)))
        first = pool.submit(_send, client, "first", door, body, str(uuid.uuid4()))
        until_waiting_on_a_lock(catalog_database, 1, unless=first.done)
        second = pool.submit(_send, client, "second", door, body, key)
        until_waiting_on_a_lock(catalog_database, 2, unless=second.done)
        before_its_wait = second.done()
        holder.commit()
        held, refused = first.result(timeout=60), second.result(timeout=60)

    assert (before_its_wait, refused.status_code, refused.json().get("code"), refused.headers.get("retry-after")) == (True, 429, 21, "1")
    assert (held.status_code, _rows_in(client, "second")) == (200, rows_before)
    assert _send(client, "second", door, body, key).status_code == 200
    assert _rows_in(client, "second") == (rows_before or 0) + sent


_MERGE = "merge_insert?on=n&when_not_matched_insert_all=true"


def _json_text(*values: str, of_type: pa.DataType | None = None) -> pa.Table:
    return pa.table({"n": pa.array(range(1, len(values) + 1), pa.int64()), "j": pa.array(values, of_type or pa.string())})


@pytest.mark.parametrize(
    ("door", "rows", "beside", "alone"),
    [
        pytest.param(_MERGE, pa.table({"n": range(1, 37_501)}), 429, 200, id="a-merge"),
        pytest.param(_MERGE, _json_text(*["[" + ",".join(["{}"] * 400) + "]"] * 2, of_type=pa.json_(pa.string())), 429, 200, id="a-merge-of-two-json-values"),
        pytest.param("insert", _json_text(*["[" + "1," * 48 + "10]"] * 2_700), 429, 200, id="many-json-values"),
        pytest.param("insert", _json_text("[" + ",".join(["{}"] * 20_000) + "]"), 400, 400, id="json-of-many-objects"),
        pytest.param("insert", _json_text('"' + "x" * 60_000 + '"'), 200, 200, id="json-of-one-text-as-long"),
    ],
)
def test_rows_beside_a_held_write_count_for_what_they_take_beyond_their_bytes(
    narrow_catalog: TestClient, catalog_database: PostgresDatabase, door: str, rows: pa.Table, beside: int, alone: int
) -> None:
    """With 700 kB of 1 MiB held, these rows would all fit by their bytes, 300 kB at most. The JSON is inserted as text."""
    client = narrow_catalog
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    standing = _json_text("0", of_type=pa.json_(pa.string())).select(rows.column_names).set_column(0, "n", pa.array([0], pa.int64()))
    assert _send(client, "second", "create", encode_arrow_stream(standing), str(uuid.uuid4())).status_code == 200

    def write() -> httpx2.Response:
        # Without a key, or it would wait where the first does.
        content, headers = encode_arrow_stream(rows), {"content-type": ARROW_STREAM_MEDIA_TYPE}
        return client.post(f"/v1/table/lance_catalog$db$second/{door}", content=content, headers=headers)

    with psycopg.connect(catalog_database.url) as holder, ThreadPoolExecutor(max_workers=1) as pool:
        holder.execute("LOCK TABLE rask.idempotency_keys IN SHARE MODE")
        first = pool.submit(_send, client, "first", "create", encode_arrow_stream(_numbers(_ROWS, pa.int64())), str(uuid.uuid4()))
        until_waiting_on_a_lock(catalog_database, 1, unless=first.done)
        answered = write()
        written = _rows_in(client, "second")
        holder.commit()
        assert first.result(timeout=60).status_code == 200

    assert (answered.status_code, answered.json().get("code")) == (beside, {200: None, 400: 13, 429: 21}[beside]), answered.text
    assert written == (1 + rows.num_rows if beside == 200 else 1)
    assert write().status_code == alone
