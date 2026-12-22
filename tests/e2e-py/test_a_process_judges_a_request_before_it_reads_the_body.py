"""The catalog refuses an upload with no token from its headers, before it waits for the body.

The catalog has a fixed number of write seats. If such an upload held one while its body never came, anyone could keep
every writer out.
"""

import json
import socket
from collections.abc import Iterator
from contextlib import ExitStack
from urllib.parse import urlsplit

import pyarrow as pa
import pytest
from byo_scenario import CATALOG, DEX, ok
from chaos import CATALOG as CATALOG_DEPLOYMENT
from chaos import kubectl
from scratch_tenant import Tenant, provisioned

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


#: How long a door is given to answer a request from its headers.
HEADERS_ANSWER_SECONDS = 10.0

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not (CATALOG and DEX), reason="set LANCE_E2E_CATALOG_URL and LANCE_E2E_DEX (a deployed estate)"),
]


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    yield from provisioned("judge", grants=())


def _rows() -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array([1, 2, 3], pa.int64())}))


def _headers_only(base: str, path: str, headers: dict[str, str]) -> socket.socket:
    """A connection to `base` that has sent a POST's headers and none of its body."""
    url = urlsplit(base)
    held = socket.create_connection((url.hostname or "", url.port or 80), timeout=HEADERS_ANSWER_SECONDS)
    lines = [f"POST {path} HTTP/1.1", f"Host: {url.netloc}", *(f"{name}: {value}" for name, value in headers.items())]
    held.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
    return held


def _status(held: socket.socket) -> int | None:
    """The status a held request was answered with, or None when none came within the time a door is given."""
    try:
        line = held.recv(64).split(b"\r\n", 1)[0].decode()
    except TimeoutError:
        return None
    return int(line.split()[1]) if line.startswith("HTTP/") else None


def _write_seats() -> int:
    """The catalog's bulk-write seats, over all its replicas, as the release declares them."""
    deployment = json.loads(kubectl("get", f"deployment/{CATALOG_DEPLOYMENT}", "-o", "json"))
    container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "catalog")
    seats = next(int(e["value"]) for e in container["env"] if e["name"] == "LANCE_MAX_CONCURRENT_WRITES")
    return seats * int(deployment["spec"]["replicas"])


def test_uploads_with_no_token_hold_no_write_seat(tenant: Tenant) -> None:
    """As many uploads as there are seats send their headers and no body, and an authenticated insert still lands.

    With several replicas the connections spread at random, so one replica may keep a free seat.
    """
    table = f"{tenant.namespace}$seats"
    ok(tenant.admin.http.post(f"{CATALOG}/v1/table/{table}/create", data=_rows(), headers={"content-type": ARROW_STREAM_MEDIA_TYPE}, timeout=60))
    upload = {"Content-Type": ARROW_STREAM_MEDIA_TYPE, "Content-Length": str(1 << 20)}
    with ExitStack() as stack:
        held = [stack.enter_context(_headers_only(CATALOG, f"/v1/table/{table}/insert?mode=append", upload)) for _ in range(_write_seats())]
        # Read before the insert is sent, so the catalog has judged every upload by then.
        answers = [_status(each) for each in held]

        landed = tenant.admin.http.post(
            f"{CATALOG}/v1/table/{table}/insert", params={"mode": "append"}, data=_rows(), headers={"content-type": ARROW_STREAM_MEDIA_TYPE}, timeout=60
        )

    assert (answers, landed.status_code) == ([401] * len(held), 200), (
        f"{len(held)} uploads with no token were answered {answers}, and an authenticated insert beside them {landed.status_code}: {landed.text[:300]}"
    )
