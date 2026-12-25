"""The cap on the bulk table writes holding their bodies at once, by number and by bytes: a write over it is answered 429.

A bulk write is known by its route, since the handlers buffer the body whatever its Content-Type says. The tests call
the middleware as an ASGI app, so one write can be held in flight while a second is sent.
"""

import asyncio
from typing import Annotated

import pytest
from fastapi import Body, FastAPI
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from catalog.api.load_shed import WriteConcurrencyLimitMiddleware
from catalog.core import write_load
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE


_ARROW = ARROW_STREAM_MEDIA_TYPE.encode()


def _limited(app: ASGIApp, *, max_concurrent: int, max_bytes: int = 1000) -> WriteConcurrencyLimitMiddleware:
    """`app` behind the limits, whose bytes hold far more writes than a test sends unless it says otherwise."""
    return WriteConcurrencyLimitMiddleware(app, max_concurrent=max_concurrent, max_bytes=max_bytes)


def _scope(method: str, path: str, content_type: bytes | None = None, *, framing: tuple[bytes, bytes] = (b"content-length", b"4")) -> Scope:
    headers = [framing, *([(b"content-type", content_type)] if content_type else [])]
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("catalog", 80),
    }


def _write(path: str = "/v1/table/t/insert") -> Scope:
    """The scope of a bulk write sending an Arrow body."""
    return _scope("POST", path, _ARROW)


async def _drive(mw: WriteConcurrencyLimitMiddleware, scope: Scope, *, pieces: tuple[bytes, ...] = (b"rows",)) -> tuple[int, int]:
    """Send one request through the middleware, and answer its status and how many times its body was read."""
    status = 0
    reads = 0

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": pieces[reads - 1], "more_body": reads < len(pieces)}

    async def send(msg: Message) -> None:
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])

    await mw(scope, receive, send)
    return status, reads


async def _answer(send: Send, status: int) -> None:
    await send({"type": "http.response.start", "status": status, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def _reading_app(release: asyncio.Event, entered: asyncio.Event) -> ASGIApp:
    """An app that reads its body first, as every write handler does, and holds an insert until `release` is set."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        while (await receive())["more_body"]:
            pass
        if str(scope["path"]).endswith("/insert"):
            entered.set()
            await release.wait()
        await _answer(send, 200)

    return app


def _counted(reader: InMemoryMetricReader) -> dict[str, int]:
    """The exported value of each of the middleware's instruments."""
    data = reader.get_metrics_data()
    return {
        metric.name: int(point.value)
        for resource in (data.resource_metrics if data is not None else [])
        for scope in resource.scope_metrics
        for metric in scope.metrics
        for point in metric.data.data_points
        if isinstance(point, NumberDataPoint)
    }


def test_a_write_over_the_cap_is_shed_with_429_before_its_body_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both counters exist at 0 from the start, so an alert sees the first shed write as an increase."""
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("lance.catalog")
    monkeypatch.setattr(write_load, "_writes_shed", meter.create_counter("catalog.writes.shed"))
    monkeypatch.setattr(write_load, "_writes_in_flight", meter.create_up_down_counter("catalog.writes.in_flight"))
    counted: list[dict[str, int]] = []

    async def scenario() -> tuple[tuple[int, int], tuple[int, int]]:
        release, entered = asyncio.Event(), asyncio.Event()
        mw = _limited(_reading_app(release, entered), max_concurrent=1)
        counted.append(_counted(reader))
        seated = asyncio.create_task(_drive(mw, _write("/v1/table/t/insert")))
        await entered.wait()
        shed = await _drive(mw, _write("/v1/table/t/merge_insert"))
        counted.append(_counted(reader))
        release.set()
        return await seated, shed

    assert asyncio.run(scenario()) == ((200, 1), (429, 0))
    assert [*counted, _counted(reader)] == [
        {"catalog.writes.shed": 0, "catalog.writes.in_flight": 0},
        {"catalog.writes.shed": 1, "catalog.writes.in_flight": 1},
        {"catalog.writes.shed": 1, "catalog.writes.in_flight": 0},
    ]


def test_a_write_whose_body_would_take_those_held_past_the_bytes_is_shed() -> None:
    """A body of undeclared length counts as it arrives. The last write shows that the others gave every byte back."""

    def sized(door: str, length: bytes) -> Scope:
        return _scope("POST", f"/v1/table/t/{door}", _ARROW, framing=(b"content-length", length))

    def chunked(door: str) -> Scope:
        return _scope("POST", f"/v1/table/t/{door}", _ARROW, framing=(b"transfer-encoding", b"chunked"))

    async def scenario() -> tuple[list[tuple[int, int]], list[tuple[int, int]], tuple[int, int]]:
        release, entered = asyncio.Event(), asyncio.Event()
        mw = _limited(_reading_app(release, entered), max_concurrent=8, max_bytes=10)
        holding = []
        for scope in (sized("insert", b"4"), chunked("insert"), chunked("insert")):
            entered.clear()
            holding.append(asyncio.create_task(_drive(mw, scope, pieces=(b"ab",))))
            await entered.wait()
        beside = [
            await _drive(mw, sized("merge_insert", b"2")),
            await _drive(mw, sized("merge_insert", b"4")),
            await _drive(mw, chunked("merge_insert"), pieces=(b"a", b"b", b"c", b"d")),
        ]
        release.set()
        return [await held for held in holding], beside, await _drive(mw, sized("merge_insert", b"10"))

    assert asyncio.run(scenario()) == ([(200, 1)] * 3, [(200, 1), (429, 0), (429, 3)], (200, 1))


def test_a_write_alone_is_left_to_the_limit_on_one_body() -> None:
    """Shed, a body too large for its route would be told to try again, and never that it is too large."""

    async def scenario() -> tuple[int, int]:
        mw = _limited(_reading_app(asyncio.Event(), asyncio.Event()), max_concurrent=8, max_bytes=3)
        return await _drive(mw, _scope("POST", "/v1/table/t/create", _ARROW, framing=(b"transfer-encoding", b"chunked")), pieces=(b"ab", b"cd"))

    assert asyncio.run(scenario()) == (200, 2)


def test_a_write_not_yet_reading_its_body_holds_no_seat() -> None:
    """The first write is refused from its headers, and the one behind it is served."""

    async def scenario() -> tuple[tuple[int, int], tuple[int, int]]:
        judging, judged = asyncio.Event(), asyncio.Event()

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            if str(scope["path"]).endswith("/insert"):
                judging.set()
                await judged.wait()
                await _answer(send, 401)
                return
            await receive()
            await _answer(send, 200)

        mw = _limited(app, max_concurrent=1)
        refused = asyncio.create_task(_drive(mw, _write("/v1/table/t/insert")))
        await judging.wait()
        served = await _drive(mw, _write("/v1/table/t/merge_insert"))
        judged.set()
        return await refused, served

    assert asyncio.run(scenario()) == ((401, 0), (200, 1))


def test_a_write_whose_declared_body_fastapi_reads_is_shed_429() -> None:
    """FastAPI reads a declared body before the handler, and answers its own 400 when that read raises."""

    async def scenario() -> tuple[tuple[int, int], tuple[int, int]]:
        release, entered = asyncio.Event(), asyncio.Event()
        app = FastAPI()

        @app.post("/v1/table/{id}/insert")
        async def _insert(id: str, data: Annotated[bytes, Body(media_type=_ARROW.decode())]) -> dict[str, int]:
            if id == "held":
                entered.set()
                await release.wait()
            return {"rows": len(data)}

        mw = _limited(app, max_concurrent=1)
        seated = asyncio.create_task(_drive(mw, _write("/v1/table/held/insert")))
        await entered.wait()
        shed = await _drive(mw, _write("/v1/table/other/insert"))
        release.set()
        return await seated, shed

    assert asyncio.run(scenario()) == ((200, 1), (429, 0))


def test_metadata_creates_are_not_shed_even_at_capacity() -> None:
    # Creates of a namespace, tag, version or materialized view also end in `/create`, but send a small JSON body.
    async def scenario() -> list[tuple[int, int]]:
        release, entered = asyncio.Event(), asyncio.Event()
        mw = _limited(_reading_app(release, entered), max_concurrent=1)
        seated = asyncio.create_task(_drive(mw, _write("/v1/table/t/insert")))
        await entered.wait()
        codes = [
            await _drive(mw, _scope("POST", "/v1/namespace/analytics/create", b"application/json")),
            await _drive(mw, _scope("POST", "/v1/table/t/tags/create", b"application/json")),
            await _drive(mw, _scope("POST", "/v1/materialized_view/mv/create", b"application/json")),
            await _drive(mw, _scope("POST", "/v1/table/t/version/create", _ARROW)),
        ]
        release.set()
        await seated
        return codes

    assert asyncio.run(scenario()) == [(200, 1)] * 4


@pytest.mark.parametrize(
    "content_type",
    [
        pytest.param(b"application/octet-stream", id="another-media-type"),
        pytest.param(None, id="no-content-type"),
    ],
)
def test_table_create_is_shed_whatever_its_content_type(content_type: bytes | None) -> None:
    async def scenario() -> tuple[int, int]:
        release, entered = asyncio.Event(), asyncio.Event()
        mw = _limited(_reading_app(release, entered), max_concurrent=1)
        seated = asyncio.create_task(_drive(mw, _write("/v1/table/t/insert")))
        await entered.wait()
        shed = await _drive(mw, _scope("POST", "/v1/table/t2/create", content_type))
        release.set()
        await seated
        return shed

    assert asyncio.run(scenario()) == (429, 0)


def test_zero_disables_the_limit() -> None:
    mw = _limited(_reading_app(asyncio.Event(), asyncio.Event()), max_concurrent=0)

    assert asyncio.run(_drive(mw, _write("/v1/table/t/merge_insert"))) == (200, 1)
