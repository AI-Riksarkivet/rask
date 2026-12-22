"""A batch item OpenFGA could not answer is an outage, never a denial.

The OpenFGA SDK hands an item that failed (a timeout, a relation the model lacks) back as `allowed=False` beside a
`CheckError`, so code that reads only `allowed` would answer 403 where the caller should retry a 503.
"""

import asyncio
import logging
from typing import Any, cast

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from lance_namespace import ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import ClientBatchCheckRequest, ClientTuple
from openfga_sdk.client.models.batch_check_response import ClientBatchCheckResponse
from openfga_sdk.client.models.batch_check_single_response import ClientBatchCheckSingleResponse
from openfga_sdk.models.check_error import CheckError

from lakehouse.governed import fga_provision, fga_reads, fga_resilience


#: Two per-item faults, each as OpenFGA reports it.
_MISSING_RELATION = CheckError(input_error="validation_error", message="relation 'table#can_nope' not found")
_TIMED_OUT = CheckError(internal_error="deadline_exceeded", message="context deadline exceeded")
#: An item the answer leaves out altogether, which the SDK then hands back nothing for.
_LEFT_OUT = CheckError(internal_error="internal_error", message="left out of the answer")


class _BatchOpenFga:
    """An OpenFGA whose BatchCheck answers one scripted round per call: each object's verdict or its `CheckError`."""

    def __init__(self, *rounds: dict[str, bool | CheckError]) -> None:
        self._rounds = list(rounds)
        self.calls = 0
        self.asked: list[str] = []

    async def batch_check(self, body: ClientBatchCheckRequest, options: dict[str, Any] | None = None) -> ClientBatchCheckResponse:
        del options
        answers = self._rounds[min(self.calls, len(self._rounds) - 1)]
        self.calls += 1
        result = []
        for item in body.checks:
            self.asked.append(item.object)
            answer = answers[item.object]
            if answer is _LEFT_OUT:
                continue
            error = answer if isinstance(answer, CheckError) else None
            # The SDK hands the batch ITEM back as `request`, under the correlation id it was sent with (client.py
            # `map_response`); its annotation says ClientTuple.
            result.append(
                ClientBatchCheckSingleResponse(allowed=answer is True, request=cast("ClientTuple", item), correlation_id=item.correlation_id or "", error=error)
            )
        return ClientBatchCheckResponse(result)


def _ask(client: _BatchOpenFga, objects: list[str], *, attempts: int = 1) -> dict[str, bool]:
    return asyncio.run(
        fga_reads.batch_check(
            cast("OpenFgaClient", client),
            user="dex~alice",
            relation="can_read_data",
            objects=objects,
            retry=fga_resilience.RetryPolicy(attempts=attempts, backoff_seconds=0.0, max_backoff_seconds=0.0),
        )
    )


@pytest.mark.parametrize("fault", [_MISSING_RELATION, _TIMED_OUT, _LEFT_OUT], ids=["missing-relation", "timed-out", "left-out"])
def test_an_item_openfga_could_not_answer_is_a_503_not_a_deny(fault: CheckError, caplog: pytest.LogCaptureFixture) -> None:
    """The other item was answered. The 503's body names neither, so the log line has to name the item and its code."""
    caplog.set_level(logging.ERROR, logger=fga_resilience.log.name)
    client = _BatchOpenFga({"table:answered": True, "table:unanswered": fault})

    with pytest.raises(ServiceUnavailableError):
        _ask(client, ["table:answered", "table:unanswered"])

    [record] = [r for r in caplog.records if r.getMessage() == "openfga_batch_check_unavailable"]
    assert isinstance(record.exc_info, tuple)
    logged = str(record.exc_info[1])
    code = fault.input_error or fault.internal_error
    assert "table:unanswered" in logged and str(code) in logged, logged
    assert "table:answered" not in logged, logged


def test_a_server_side_item_fault_is_retried_like_a_5xx() -> None:
    client = _BatchOpenFga({"table:a": True, "table:b": _TIMED_OUT}, {"table:a": True, "table:b": True})

    assert _ask(client, ["table:a", "table:b"], attempts=3) == {"table:a": True, "table:b": True}
    assert client.calls == 2


@pytest.mark.parametrize("fault", [_MISSING_RELATION], ids=["missing-relation"])
def test_an_input_item_fault_is_not_retried_like_a_4xx(fault: CheckError) -> None:
    client = _BatchOpenFga({"table:a": True, "table:b": fault, "table:c": _TIMED_OUT})

    with pytest.raises(ServiceUnavailableError):
        _ask(client, ["table:a", "table:b", "table:c"], attempts=3)
    assert client.calls == 1


_STORE_ID = "01HVMMBCMGZNT3SED4Z17ECXCA"
_MODEL_ID = "01HVMMBD0B0BN8ZX5A9EZFYRWQ"


async def _wire_batch_check(request: web.Request) -> web.Response:
    """OpenFGA's BatchCheck wire answer: `check_result` is a oneof, so an errored item has no `allowed`."""
    assert request.match_info["store_id"] == _STORE_ID
    body = await request.json()
    result: dict[str, Any] = {}
    for check in body["checks"]:
        if check["tuple_key"]["object"] == "table:unanswered":
            result[check["correlation_id"]] = {"error": {"input_error": "validation_error", "message": "relation 'table#can_read_data' not found"}}
        else:
            result[check["correlation_id"]] = {"allowed": True}
    return web.json_response({"result": result})


def _over_the_wire(objects: list[str]) -> dict[str, bool]:
    async def drive() -> dict[str, bool]:
        app = web.Application()
        app.router.add_post("/stores/{store_id}/batch-check", _wire_batch_check)
        async with TestServer(app) as server:
            client = fga_provision.make_client(str(server.make_url("")).rstrip("/"), _STORE_ID, _MODEL_ID, token_file=None)
            try:
                return await fga_reads.batch_check(
                    client,
                    user="dex~alice",
                    relation="can_read_data",
                    objects=objects,
                    retry=fga_resilience.RetryPolicy(attempts=1, backoff_seconds=0.0, max_backoff_seconds=0.0),
                )
            finally:
                await client.close()

    return asyncio.run(drive())


def test_the_sdk_hands_a_wire_item_error_to_the_gate() -> None:
    """The real SDK client reads the wire answer here, which shows that the scripted double hands back what the SDK does."""
    with pytest.raises(ServiceUnavailableError):
        _over_the_wire(["table:answered", "table:unanswered"])


#: Object ids OpenFGA v1.18.3 refuses: the first five per item, the rest for the whole request.
_NOT_OBJECT_IDS = {
    "second-colon": "table:s3://images/run1",
    "hash": "table:a#b",
    "control-char": "table:file//scan\x0b01",
    "empty-id": "table:",
    "empty-type": ":db1$a",
    "space": "table:file//my scans",
    "257-runes": "table:" + "d" * 251,
}


@pytest.mark.parametrize("obj", list(_NOT_OBJECT_IDS.values()), ids=list(_NOT_OBJECT_IDS))
def test_an_object_openfga_cannot_parse_is_not_granted_and_never_sent(obj: str) -> None:
    """No grant can name such an object. Sent, it could fail the request for every object beside it."""
    client = _BatchOpenFga({"table:db1$a": True})

    assert _ask(client, ["table:db1$a", obj]) == {"table:db1$a": True, obj: False}
    assert client.asked == ["table:db1$a"]


def test_a_batch_of_only_unparseable_objects_asks_nothing() -> None:
    client = _BatchOpenFga({})

    assert _ask(client, [_NOT_OBJECT_IDS["hash"]]) == {_NOT_OBJECT_IDS["hash"]: False}
    assert client.calls == 0


def test_the_longest_object_openfga_accepts_is_still_asked() -> None:
    longest = "table:" + "d" * 250
    client = _BatchOpenFga({longest: True})

    assert _ask(client, [longest]) == {longest: True}
