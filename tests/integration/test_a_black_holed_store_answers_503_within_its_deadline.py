"""A read from a store that stops answering gets a prompt 503, and a slow store still completes a large write.

object_store's default timeouts hold a read for minutes, so the catalog sets its own, which are small here. The store is
moto behind a proxy that can hold every connection open and forward nothing.
"""

import socket
import threading
import time
from collections.abc import Iterator

import boto3
import pyarrow as pa
import pyarrow.ipc as ipc
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


_BUCKET = "black-hole"
_ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
_CONNECT_S, _REQUEST_S = 0.5, 1.0
#: The most the bounds above allow one read: Lance sends a failed listing six times per open, and a read makes a few calls.
_DEADLINE_S = 20.0
#: 4 MB/s shared by every connection, and a 16 MB table. At that rate one 5 MiB upload part takes longer than
#: `_REQUEST_S`, so the write needs the data plane's longer bound.
_RATE_BYTES_S = 4_000_000
_THROTTLED_ROWS, _DIM = 4_000, 1024


class _BlackHoleProxy:
    """A TCP proxy to `upstream` that, once black-holed, accepts every connection and forwards nothing."""

    def __init__(self, upstream: tuple[str, int]) -> None:
        self._upstream = upstream
        self._dark = threading.Event()
        self._rate: float | None = None
        self._paced_until = 0.0
        self._pace = threading.Lock()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._held: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def black_hole(self) -> None:
        self._dark.set()

    def throttle(self, bytes_per_second: float) -> None:
        """Cap all traffic through the proxy, both ways together, at `bytes_per_second`."""
        self._rate = bytes_per_second

    def _wait_for_bandwidth(self, size: int) -> None:
        if self._rate is None:
            return
        with self._pace:
            start = max(time.monotonic(), self._paced_until)
            self._paced_until = start + size / self._rate
        time.sleep(max(0.0, start - time.monotonic()))

    def close(self) -> None:
        self._listener.close()
        for held in self._held:
            held.close()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            self._held.append(client)
            if self._dark.is_set():
                continue
            upstream = socket.create_connection(self._upstream)
            self._held.append(upstream)
            threading.Thread(target=self._pipe, args=(client, upstream), daemon=True).start()
            threading.Thread(target=self._pipe, args=(upstream, client), daemon=True).start()

    def _pipe(self, source: socket.socket, sink: socket.socket) -> None:
        while True:
            try:
                data = source.recv(65536)
            except OSError:
                return
            if not data:
                return
            if self._dark.is_set():
                continue
            self._wait_for_bandwidth(len(data))
            try:
                sink.sendall(data)
            except OSError:
                return


@pytest.fixture
def proxy(moto_url: str) -> Iterator[_BlackHoleProxy]:
    host, port = moto_url.removeprefix("http://").rsplit(":", 1)
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=_BUCKET)
    black_hole = _BlackHoleProxy((host, int(port)))
    yield black_hole
    black_hole.close()


@pytest.fixture
def client(proxy: _BlackHoleProxy, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{_BUCKET}",
        "LANCE_S3_ENDPOINT": f"http://127.0.0.1:{proxy.port}",
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "RASK_OIDC_ENABLED": "false",
        "RASK_FGA_ENABLED": "false",
        "LANCE_STORE_CONNECT_TIMEOUT_S": str(_CONNECT_S),
        "LANCE_STORE_REQUEST_TIMEOUT_S": str(_REQUEST_S),
    }.items():
        monkeypatch.setenv(key, value)

    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


def test_a_read_against_a_black_holed_store_answers_503_within_the_deadline(client: TestClient, proxy: _BlackHoleProxy) -> None:
    assert client.post("/v1/namespace/lance_catalog$bh/create", json={}).status_code == 200
    created = client.post("/v1/table/lance_catalog$bh$t/create", content=encode_arrow_stream(pa.table({"id": pa.array([1, 2, 3], pa.int64())})), headers=_ARROW)
    assert created.status_code == 200, created.text

    proxy.black_hole()
    started = time.monotonic()
    response = client.post("/management/v1/table/lance_catalog$bh$t/changes", json={"begin_version": 0, "kind": "inserted"})
    elapsed = time.monotonic() - started

    assert (response.status_code, response.json()["code"]) == (503, 17), response.text
    assert elapsed < _DEADLINE_S, f"the store's silence held the request {elapsed:.1f} s, past the {_DEADLINE_S} s its bounds promise"


def test_a_slow_store_still_completes_a_large_write_and_full_read(client: TestClient, proxy: _BlackHoleProxy) -> None:
    assert client.post("/v1/namespace/lance_catalog$slow/create", json={}).status_code == 200
    values = pa.array([0.5] * (_THROTTLED_ROWS * _DIM), pa.float32())
    table = pa.table({"id": pa.array(range(_THROTTLED_ROWS), pa.int64()), "vec": pa.FixedSizeListArray.from_arrays(values, _DIM)})

    proxy.throttle(_RATE_BYTES_S)
    caller = TestClient(client.app, raise_server_exceptions=False)
    created = caller.post("/v1/table/lance_catalog$slow$t/create", content=encode_arrow_stream(table), headers=_ARROW)
    feed = caller.post("/management/v1/table/lance_catalog$slow$t/changes", json={"begin_version": 0, "kind": "inserted"})

    assert created.status_code == 200, created.text[:300]
    assert feed.status_code == 200, feed.text[:300]
    assert ipc.open_file(pa.py_buffer(feed.content)).read_all().num_rows == _THROTTLED_ROWS
