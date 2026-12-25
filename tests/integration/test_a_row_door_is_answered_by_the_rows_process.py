"""A catalog that is given the address of the rows pods passes every row door's request on to them whole, and runs none itself.

The rows process here is a real one beside the test's own, on the same root, database and OpenFGA.
"""

import json
import logging
import os
import re
import socket
from collections.abc import Generator
from contextlib import contextmanager
from http.client import HTTPResponse
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from tests.governed_catalog import governed_app
from tests.integration.live_catalog import live_catalog
from tests.live_process import catalog_process
from tests.live_server import serve


_TABLE = "lance_catalog$db$t"
_ARROW = {"Content-Type": ARROW_STREAM_MEDIA_TYPE}
_ROWS = encode_arrow_stream(pa.table({"id": pa.array([1, 2], pa.int64())}))


@contextmanager
def _rows_process(log: Path, **env: str) -> Generator[str]:
    """A catalog process as the chart runs the rows pods, on the environment the test has set; yields its `host:port`."""
    with catalog_process(log, {**os.environ, "LANCE_BACKGROUND_WORK": "false", **env}) as (address, _):
        yield address


def _read_by_a_client(answer: httpx.Response) -> tuple[int, bytes, dict[str, str]]:
    """What a client reads of an answer, without what differs between any two: the time and the trace."""
    body = re.sub(rb'"(?:trace_id|traceId|instance)":"[^"]*"', b"", answer.content)
    return answer.status_code, body, {name: value for name, value in answer.headers.items() if name not in {"date", "traceparent", "x-trace-id"}}


def test_a_request_passed_on_is_answered_and_audited_as_by_the_rows_process(  # noqa: PLR0913 — fixtures
    openfga_store: Any, dex_issuer: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def signed_in(user: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {dex_issuer.mint(user, connector='local', audience='lance-catalog')}"}

    alice, stranger = signed_in("alice"), signed_in("stranger")
    openfga_store.write(("user:dex~alice", "writer", "warehouse:lance_catalog"))
    keyed = {**alice, **_ARROW, "Idempotency-Key": "0190b3c4-5d6e-7f80-9a1b-2c3d4e5f6071"}
    log = tmp_path / "rows.log"
    with governed_app(openfga_store, dex_issuer, tmp_path / "root", monkeypatch) as app, _rows_process(log) as rows:
        monkeypatch.setenv("LANCE_ROWS_ADDRESS", rows)
        from catalog.core.config import get_settings

        get_settings.cache_clear()
        with serve(app) as url, caplog.at_level(logging.INFO, logger="lance.audit"), httpx.Client(timeout=60) as client:

            def ask(at: str, door: str, headers: dict[str, str], **sent: Any) -> httpx.Response:
                return client.post(f"{at}/v1/table/{_TABLE}/{door}", headers=headers, **sent)

            made = client.post(f"{url}/v1/namespace/lance_catalog$db/create", json={}, headers=alice)
            assert made.status_code == 200, made.text
            created = ask(url, "create", {**alice, **_ARROW}, content=_ROWS)
            assert created.status_code == 200, created.text
            caplog.clear()
            # The insert is resent under its key, so that the rows process answers what it answered the first time.
            asked: list[tuple[str, dict[str, str], dict[str, Any]]] = [
                ("insert", keyed, {"content": _ROWS}),
                ("query", alice, {"json": {"k": 10, "vector": {}}}),
                ("query", stranger, {"json": {"k": 10, "vector": {}}}),
                ("query", {}, {"json": {"k": 10, "vector": {}}}),
                # httpx ends a URL at a `#`, so each request line is given as it is to be sent.
                ("index/i/stats", alice, {"json": {}, "extensions": {"target": f"/v1/table/{_TABLE}/index/i#/stats".encode()}}),
                ("count_rows", alice, {"json": {}, "extensions": {"target": f"/v1/table/{_TABLE}/count_rows?delimiter=$#.".encode()}}),
            ]
            passed_on = [_read_by_a_client(ask(url, door, headers, **sent)) for door, headers, sent in asked]
            before = log.read_text()
            direct = [_read_by_a_client(ask(f"http://{rows}", door, headers, **sent)) for door, headers, sent in asked]
            counted = ask(url, "count_rows", alice, json={}).text
            # aiohttp would send a value that is not UTF-8 as an empty one.
            unsendable = client.post(f"{url}/v1/table/{_TABLE}/count_rows", headers=[(b"x-note", b"\xff")], json={})

    assert (unsendable.status_code, unsendable.json()["code"], "x-note" in unsendable.json()["detail"]) == (400, 13, True)
    assert [status for status, _, _ in passed_on] == [200, 200, 403, 401, 404, 400]
    assert passed_on == direct
    assert counted == "4"
    audited = [line for line in before.splitlines() if "lance.audit" in line and "'insert'" in line]
    assert len(audited) == 1, before[-3000:]
    assert "dex~alice" in audited[0]
    assert [record.getMessage() for record in caplog.records if record.name == "lance.audit"] == []


@pytest.mark.parametrize(
    ("expects", "sent"),
    [
        pytest.param(b"", 0, id="only-the-headers-sent"),
        pytest.param(b"", 65_536, id="part-of-the-body-sent"),
        pytest.param(b"expect: 100-continue\r\n", 0, id="waiting-to-be-told-to-send"),
    ],
)
def test_a_refusal_before_the_body_is_read_reaches_a_caller_still_sending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expects: bytes, sent: int) -> None:
    root = {"LANCE_REST_IMPL": "dir", "LANCE_REST_ROOT": str(tmp_path), "LANCE_S3_ACCESS_KEY_ID": "test", "LANCE_S3_SECRET_ACCESS_KEY": "test"}
    head = f"POST /v1/table/{_TABLE}/insert HTTP/1.1\r\nhost: x\r\ncontent-type: {ARROW_STREAM_MEDIA_TYPE}\r\ncontent-length: 33554432\r\n".encode()
    # Only the rows process holds a body to 1 MiB. Its process takes the settings of the test's own beside that.
    with (
        _rows_process(tmp_path / "rows.log", **root, RASK_OIDC_ENABLED="false", RASK_FGA_ENABLED="false", LANCE_MAX_BODY_BYTES="1048576") as rows,
        live_catalog(tmp_path, monkeypatch, LANCE_ROWS_ADDRESS=rows) as url,
        socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=2) as caller,
    ):
        caller.sendall(head + expects + b"\r\n" + b"x" * sent)
        answer = HTTPResponse(caller)
        try:
            answer.begin()
            answered = (answer.status, json.loads(answer.read())["status"])
        except TimeoutError:
            answered = None

    assert answered == (413, 413)
