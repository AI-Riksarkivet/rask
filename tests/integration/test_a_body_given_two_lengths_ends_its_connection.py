"""A request giving its body two lengths, Content-Length and Transfer-Encoding, is answered 400 and its connection closed.

A server in front that reads Content-Length and one behind it that reads the chunks end the request at different bytes,
and what lies between is served as a request nobody in front saw (RFC 9112 § 6.1).
"""

import json
import socket
from pathlib import Path

import pytest
from lance_namespace import ErrorCode

from tests.integration.live_catalog import live_catalog


@pytest.mark.parametrize(
    ("path", "env"),
    [
        pytest.param(b"/v1/table/lance_catalog$db$t/insert", {}, id="a-write-door"),
        # No route carries this path, so a layer refuses it before any door.
        pytest.param(b"/v1/table/lance_catalog$db$a%2Fb/insert", {}, id="an-escaped-slash"),
        # Nothing listens at the address, so a request passed on to it would be answered 503.
        pytest.param(b"/v1/table/lance_catalog$db$t/insert", {"LANCE_ROWS_ADDRESS": "127.0.0.1:1"}, id="a-door-the-rows-pods-answer"),
    ],
)
def test_a_body_given_two_lengths_is_refused_and_the_request_sent_behind_it_is_never_served(
    path: bytes, env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_lengths = b"POST " + path + b" HTTP/1.1\r\nhost: x\r\ncontent-length: 6\r\ntransfer-encoding: chunked\r\n\r\n1\r\na\r\n0\r\n\r\n"
    behind_it = b"GET /livez HTTP/1.1\r\nhost: x\r\n\r\n"

    with live_catalog(tmp_path, monkeypatch, **env) as url, socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=30) as client:
        client.sendall(two_lengths + behind_it)
        answered = b"".join(iter(lambda: client.recv(65536), b""))

    head, _, body = answered.partition(b"\r\n\r\n")
    status, *headers = head.split(b"\r\n")
    assert (answered.count(b"HTTP/1.1 "), status, b"connection: close" in headers) == (1, b"HTTP/1.1 400 Bad Request", True), answered
    assert (b"content-type: application/problem+json" in headers, json.loads(body)["code"]) == (True, int(ErrorCode.INVALID_INPUT))
