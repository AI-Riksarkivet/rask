"""A door or a tick whose service lacks a piece its lifespan wires faults, never acts as though it were off ([[XC-219]]).

Each service's lifespan always sets what its doors and ticks read on ``app.state``, to a working object or to the
explicit off value its settings name (`catalog.main._build`): an off emitter or vendor, or the ``None`` it sets for a
process named no bus or a catalog that does not sign. Off is
what the setting says, never a missing wire (the rule `catalog.api.authz.decisions.wired` states for the authorization client,
[[LH-237]]): a door that read a missing emitter as "off" would commit, announce to nobody and answer 200; a signing gate
that read a missing key holder as "does not sign" would admit every write it exists to hold; a relay that read it so
would deliver owed events unverified. So each door depending on one refuses: 500 with the spec's ``InternalError``
(code 18, `lance_docs/ns_catalog/namespace/operations/errors.md`), and an ERROR line naming the wire, since the
caller's body is redacted. A tick, or a background task, raises instead, so its timer counts the turn failed or its
supervisor ends the process. Driven against the real apps with their lifespans run, one wire taken away at a time.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import InternalError, LanceNamespace

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from tests.app_state import app_of
from tests.governed_catalog import ROWS


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
NAMESPACE, TABLE = "lance_catalog$wire", "lance_catalog$wire$t"
#: The spec's InternalError.
_INTERNAL = (500, 18)


def _create_namespace(client: TestClient) -> httpx2.Response:
    return client.post(f"/v1/namespace/{NAMESPACE}$child/create", json={})


def _declare(client: TestClient) -> httpx2.Response:
    return client.post(f"/v1/table/{NAMESPACE}$declared/declare", json={})


def _count_rows(client: TestClient) -> httpx2.Response:
    return client.post(f"/v1/table/{TABLE}/count_rows", json={})


def _poll_events(client: TestClient) -> httpx2.Response:
    return client.get("/management/v1/events")


def _faulted(caplog: pytest.LogCaptureFixture, wire: str) -> bool:
    return any(record.levelno == logging.ERROR and getattr(record, "wire", None) == wire for record in caplog.records)


@pytest.mark.parametrize(
    ("wire", "door"),
    [
        pytest.param("control_emitter", _create_namespace, id="control-emitter"),
        pytest.param("lineage_emitter", _declare, id="lineage-emitter"),
        pytest.param("vendor", _declare, id="vendor"),
        pytest.param("connections", _count_rows, id="connections"),
        # The signing gate's holder and commit id key holder, and the settings the read-only window and the signing gate
        # read: a write the catalog would announce is refused, never admitted unsigned or outside a window it cannot see.
        pytest.param("signing", _create_namespace, id="signing-holder"),
        pytest.param("commit_ids", _create_namespace, id="commit-id-key-holder"),
        pytest.param("settings", _create_namespace, id="settings"),
        pytest.param("bus", _poll_events, id="bus"),
    ],
)
def test_a_door_refuses_as_a_server_fault_when_its_wire_is_missing(
    real_ns_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    wire: str,
    door: Callable[[TestClient], httpx.Response],
) -> None:
    assert real_ns_client.post(f"/v1/namespace/{NAMESPACE}/create", json={}).status_code == 200
    created = real_ns_client.post(f"/v1/table/{TABLE}/create", content=ROWS, headers=ARROW)
    assert created.status_code == 200, created.text
    monkeypatch.delattr(app_of(real_ns_client).state, wire)

    with caplog.at_level(logging.ERROR):
        answer = door(real_ns_client)

    assert answer.status_code == _INTERNAL[0], answer.text
    assert answer.json()["code"] == _INTERNAL[1], answer.text
    assert _faulted(caplog, wire), caplog.text
    # Refused before the door acted: neither the namespace nor the declared table was made.
    assert real_ns_client.post(f"/v1/namespace/{NAMESPACE}$child/exists", json={}).status_code == 404
    assert real_ns_client.post(f"/v1/table/{NAMESPACE}$declared/exists", json={}).status_code == 404


def _events_relay_tick(app: FastAPI) -> Awaitable[object]:
    from catalog.api import events_relay
    from catalog.api.ticks import Tick
    from catalog.core.config import get_settings

    return events_relay.tick(Tick(app, get_settings()))


@pytest.mark.parametrize(
    ("wire", "work"),
    [
        # Read as "does not sign", the relay would deliver every owed control event unverified.
        pytest.param("signing", _events_relay_tick, id="events-relay-signing-holder"),
        pytest.param("bus", _events_relay_tick, id="events-relay-bus"),
    ],
)
def test_a_tick_fails_when_its_wire_is_missing(
    real_ns_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    wire: str,
    work: Callable[[FastAPI], Awaitable[object]],
) -> None:
    from catalog.core.config import get_settings

    app = real_ns_client.app
    assert isinstance(app, FastAPI)
    assert real_ns_client.portal is not None
    get_settings.cache_clear()
    monkeypatch.delattr(app.state, wire)

    async def run() -> object:
        return await work(app)

    with caplog.at_level(logging.ERROR), pytest.raises(InternalError):
        real_ns_client.portal.call(run)

    assert _faulted(caplog, wire), caplog.text


#: What a `dir` connection that has opened its index answers when the store throttles it: the backend's Debug form of
#: the store's 429 under the spec's InternalError. Measured 2026-11-22 on pylance 14.0.3, a proxy in front of moto
#: answering every request 429 `TooManyRequests` after the connection made the estate warehouse's row.
_OPENED_CONNECTION_THROTTLED = (
    'Internal error: Failed to check dataset staleness: IO { source: Generic { store: "S3", source: RetryError(RetryErrorImpl { method: HEAD, '
    "uri: Some(http://127.0.0.1:37297/lance-moto/root429/__manifest/_versions/18446744073709551613.manifest), retries: 0, max_retries: 0, "
    'elapsed: 546.224µs, retry_timeout: 5s, inner: Status { status: 429, body: Some("") } }) }, location: Location { file: '
    '"/home/runner/work/lance/lance/rust/lance-table/src/io/commit.rs", line: 933, column: 29 }, backtrace: MaybeBacktrace }'
)


class _Tries:
    """The task's failed-tries counter, holding what each add counted."""

    def __init__(self) -> None:
        self.counted: list[dict[str, str]] = []

    def add(self, amount: int, attributes: dict[str, str]) -> None:
        if amount:
            self.counted.append(attributes)


def _held_tries(real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch, tries: _Tries) -> Callable[[], object]:
    """Run the estate-warehouse task on ``real_ns_client``'s app with no wait between tries, counting into ``tries``."""
    from catalog import main

    app = real_ns_client.app
    assert isinstance(app, FastAPI)
    portal = real_ns_client.portal
    assert portal is not None
    monkeypatch.setattr(main, "_ESTATE_RETRY_FIRST_SECONDS", 0.0)
    monkeypatch.setattr(main, "_failed_tries", tries)

    async def run() -> object:
        return await main._ensure_estate_warehouse(app)

    return partial(portal.call, run)


def _the_apps_own_run_has_ended(real_ns_client: TestClient) -> None:
    """Wait for the estate-warehouse run the app's lifespan started as a background task of that name."""
    portal = real_ns_client.portal
    assert portal is not None

    async def ended() -> None:
        async with asyncio.timeout(30):
            while any(task.get_name() == "estate-warehouse" and not task.done() for task in asyncio.all_tasks()):
                await asyncio.sleep(0.01)

    portal.call(ended)


def _logged(caplog: pytest.LogCaptureFixture) -> list[tuple[str, bool]]:
    """Each ``estate_warehouse_error`` line's kind, and whether it carries a traceback."""
    return [(getattr(record, "kind", ""), record.exc_info is not None) for record in caplog.records if record.getMessage() == "estate_warehouse_error"]


def _answered(status: int, code: str) -> ClientError:
    """The S3 client's report of a store that answered ``status``."""
    answer: Any = {"Error": {"Code": code, "Message": code}, "ResponseMetadata": {"HTTPStatusCode": status}}
    return ClientError(answer, "PutObject")


def _reworded(cause: Exception) -> OSError:
    """A record seam's ``OSError``, chained to the client's own failure as `record_store` chains it."""
    try:
        raise OSError("the store refused writing the record") from cause
    except OSError as reworded:
        return reworded


@pytest.mark.parametrize(
    ("raised", "kind"),
    [
        pytest.param(InternalError(_OPENED_CONNECTION_THROTTLED), "outage", id="a-429-on-an-opened-connection"),
        pytest.param(_answered(503, "ServiceUnavailable"), "outage", id="a-503-the-s3-client-reports"),
        pytest.param(ConnectionRefusedError(111, "Connection refused"), "outage", id="a-connection-refused"),
        pytest.param(_reworded(_answered(503, "SlowDown")), "outage", id="a-seam-rewording-a-503"),
        pytest.param(_answered(403, "AccessDenied"), "fault", id="a-403-the-s3-client-reports"),
        pytest.param(
            OSError("LanceError(IO): Generic S3 error: Error performing list request: Server returned non-2xx status code: 403 Forbidden"),
            "fault",
            id="a-403-on-a-fresh-connection",
        ),
    ],
)
def test_the_estate_warehouse_task_counts_a_failed_try_by_whether_a_dependency_answered(
    real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raised: Exception, kind: str
) -> None:
    """A failed try is retried whatever it is, and counted as an outage only where the store did not answer (no response,
    a 5xx, a 429 rate limit); a store that answered with a refusal is a fault. The traceback is logged with the first
    failure and not again while failures keep their type and kind."""
    from catalog.services import warehouses

    keep = warehouses.ensure_catalog_row
    calls: list[str] = []

    def failing_twice(ns: LanceNamespace, warehouse_id: str) -> None:
        calls.append(warehouse_id)
        if len(calls) <= 2:
            raise raised
        keep(ns, warehouse_id)

    # The app runs this task once at its own start, in the background: only once that run has ended is every call
    # counted below this test's.
    _the_apps_own_run_has_ended(real_ns_client)
    monkeypatch.setattr(warehouses, "ensure_catalog_row", failing_twice)
    tries = _Tries()
    task = _held_tries(real_ns_client, monkeypatch, tries)

    with caplog.at_level(logging.WARNING):
        task()

    assert (len(calls), tries.counted, _logged(caplog)) == (3, [{"lance.catalog.kind": kind}] * 2, [(kind, True), (kind, False)])
