"""When the rows pods do not answer, the caller is told 503 where sending the request again is safe, and else that the write
may have applied, which a retry would then apply twice.

The rows pod here is a socket that takes a part of a request and then closes the connection or falls silent.
"""

import json
import logging
import socket
import threading
import time
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from http.client import HTTPResponse, IncompleteRead
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest

from catalog.api import row_doors
from tests.integration.live_catalog import live_catalog
from tests.loopback import free_ports


_KEY = "idempotency-key: 0190b3c4-5d6e-7f80-9a1b-2c3d4e5f6071\r\n"
_LENGTH = 1000
_AGAIN = (503, 17, "5")
#: Once the lost attempt no longer holds the key (`idempotency_records.LEASE`).
_AGAIN_UNDER_THE_KEY = (503, 17, "60")
_MAY_HAVE_APPLIED = (500, 18, None)
_CUT_SHORT = (200, None, None)


class _Heard:
    """What a rows pod heard of a request: that all it was to take has arrived, and that its connection then ended."""

    def __init__(self) -> None:
        self.taken = threading.Event()
        self.left = threading.Event()


@contextmanager
def _rows_pod(*, takes: int, then: Literal["closes", "breaks-off", "is-silent"], heard: _Heard | None = None) -> Generator[str]:
    """A rows pod that takes `takes` bytes of a request's body and then does what `then` says; yields its address.

    It closes the connection, does so in the middle of its answer, or says nothing until the other side closes it.
    """
    done = threading.Event()
    heard = heard or _Heard()

    def take(connection: socket.socket) -> None:
        with connection:
            taken = b""
            while b"\r\n\r\n" not in taken or len(taken.partition(b"\r\n\r\n")[2]) < takes:
                if not (more := connection.recv(65536)):
                    return
                taken += more
            heard.taken.set()
            if then == "breaks-off":
                connection.sendall(b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n4\r\nrows\r\n")
            if then == "is-silent" and not connection.recv(1):
                heard.left.set()

    def listen() -> None:
        while not done.is_set():
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            # The catalog's health watch asks beside the test's own request.
            threading.Thread(target=take, args=(connection,), daemon=True).start()

    with socket.create_server(("127.0.0.1", 0)) as listener:
        threading.Thread(target=listen, daemon=True).start()
        try:
            yield f"127.0.0.1:{listener.getsockname()[1]}"
        finally:
            done.set()
            listener.shutdown(socket.SHUT_RDWR)


@contextmanager
def _no_pod() -> Generator[str]:
    yield f"127.0.0.1:{free_ports(1)[0]}"


def _once_ready(url: str) -> dict[str, Any]:
    """What `/readyz` says once it answers 200, or its last answer after 10 s: a start has not read its database yet."""
    deadline = time.monotonic() + 10
    while (answer := httpx.get(f"{url}/readyz")).status_code != 200 and time.monotonic() < deadline:
        time.sleep(0.1)
    return answer.json()


def _head(door: str, headers: str = "") -> bytes:
    return f"POST /v1/table/lance_catalog$db$private/{door} HTTP/1.1\r\nhost: x\r\n{headers}content-length: {_LENGTH}\r\n\r\n".encode()


def _told(caller: socket.socket) -> tuple[int, int | None, str | None]:
    """The status, the spec code and the `Retry-After` of the answer on `caller`; no code when the answer is cut short."""
    answer = HTTPResponse(caller)
    answer.begin()
    try:
        code = json.loads(answer.read())["code"]
    except IncompleteRead:
        code = None
    return answer.status, code, answer.headers["Retry-After"]


@pytest.mark.parametrize(
    ("door", "key", "sent", "pod", "told"),
    [
        pytest.param("insert", "", _LENGTH, _no_pod(), _AGAIN, id="nothing-listens"),
        pytest.param("query", "", _LENGTH, _rows_pod(takes=_LENGTH, then="closes"), _AGAIN, id="a-read"),
        pytest.param("insert", "", _LENGTH, _rows_pod(takes=_LENGTH, then="closes"), _MAY_HAVE_APPLIED, id="a-write-sent-whole"),
        pytest.param("insert", "", _LENGTH, _rows_pod(takes=_LENGTH, then="is-silent"), _MAY_HAVE_APPLIED, id="a-write-sent-whole-and-no-answer-in-time"),
        pytest.param("insert", _KEY, _LENGTH, _rows_pod(takes=_LENGTH, then="closes"), _AGAIN_UNDER_THE_KEY, id="a-write-under-a-key"),
        pytest.param("insert", _KEY, 10, _rows_pod(takes=10, then="closes"), _AGAIN, id="a-write-under-a-key-not-sent-whole"),
        # The pod is not sent a header that `Connection` names, so it knows of no key.
        pytest.param(
            "insert",
            f"connection: idempotency-key\r\n{_KEY}",
            _LENGTH,
            _rows_pod(takes=_LENGTH, then="closes"),
            _MAY_HAVE_APPLIED,
            id="a-key-the-pod-was-not-sent",
        ),
        pytest.param("add_columns", _KEY, _LENGTH, _rows_pod(takes=_LENGTH, then="closes"), _MAY_HAVE_APPLIED, id="a-key-the-door-does-not-honour"),
        # The door refuses its key for good once the first attempt is lost.
        pytest.param("create?mode=OverWrite", _KEY, _LENGTH, _rows_pod(takes=_LENGTH, then="closes"), _MAY_HAVE_APPLIED, id="an-overwrite-under-a-key"),
        pytest.param("insert", "", 10, _rows_pod(takes=10, then="closes"), _AGAIN, id="a-write-not-sent-whole"),
        pytest.param("insert", "", 10, _rows_pod(takes=10, then="is-silent"), _AGAIN, id="a-write-not-sent-whole-and-no-answer-in-time"),
        pytest.param("query", "", _LENGTH, _rows_pod(takes=_LENGTH, then="breaks-off"), _CUT_SHORT, id="an-answer-that-had-begun"),
    ],
)
def test_a_caller_whose_answer_is_lost_is_told_whether_the_write_may_have_applied(  # noqa: PLR0913 — the case and the fixtures
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    door: str,
    key: str,
    sent: int,
    pod: AbstractContextManager[str],
    told: tuple[int, int | None, str | None],
) -> None:
    monkeypatch.setattr(row_doors, "_PAST_THE_DEADLINE_SECONDS", 1.0)
    with (
        pod as address,
        live_catalog(tmp_path, monkeypatch, LANCE_ROWS_ADDRESS=address, LANCE_REQUEST_DEADLINE_SECONDS="1") as url,
        socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=30) as caller,
    ):
        caller.sendall(_head(door, key) + b"b" * sent)
        answered = _told(caller)
        ready = _once_ready(url)

    assert answered == told
    assert (ready["status"], ready["components"]["rows"]) == ("degraded", "unavailable")
    (lost,) = [record for record in caplog.records if record.name == row_doors.__name__]
    said = {name: getattr(lost, name) for name in ("method", "route", "answer_begun")}
    route = f"/v1/table/{{id}}/{door.partition('?')[0]}"
    assert (lost.levelno, said) == (logging.WARNING, {"method": "POST", "route": route, "answer_begun": told == _CUT_SHORT})
    assert "private" not in str(vars(lost))


@pytest.mark.parametrize("sent", [pytest.param(_LENGTH, id="its-body-sent-whole"), pytest.param(10, id="a-part-of-its-body-sent")])
def test_a_caller_that_leaves_ends_its_request_at_the_rows_pod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, sent: int
) -> None:
    """The caller's own leaving is not logged as an answer the rows pods lost."""
    heard = _Heard()
    with _rows_pod(takes=sent, then="is-silent", heard=heard) as address, live_catalog(tmp_path, monkeypatch, LANCE_ROWS_ADDRESS=address) as url:
        with socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=30) as caller:
            caller.sendall(_head("insert") + b"b" * sent)
            assert heard.taken.wait(30), "the rows pod was not sent the request"
        ended = heard.left.wait(10)

    assert ended, "the rows pod's connection outlived its caller"
    assert [record.getMessage() for record in caplog.records if record.name == row_doors.__name__] == []
