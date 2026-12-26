"""A listing OpenFGA cut at its cap or at its deadline says so to its caller.

OpenFGA's ListObjects and ListUsers have no pages and do not say they stopped, so an answer as long as the cap, or one that
took the deadline, is read as cut.
"""

import asyncio
import logging
from typing import cast

import pytest
from lance_namespace import ServiceUnavailableError
from openfga_sdk.client import OpenFgaClient
from openfga_sdk.client.models import ClientBatchCheckRequest, ClientBatchCheckResponse, ClientCheckRequest, ClientTuple
from openfga_sdk.client.models.batch_check_single_response import ClientBatchCheckSingleResponse
from openfga_sdk.exceptions import ApiException
from openfga_sdk.models import CheckResponse

from lakehouse.governed import fga_reads
from lakehouse.governed.fga_resilience import RetryPolicy, expect_list_deadline


#: Far above the time a double answers in, unless it waits it out.
_DEADLINE = 0.2


class _Response:
    def __init__(self, objects: list[str]) -> None:
        self.objects = objects


class _Client:
    """Answers `objects`, at the deadline when `slow`, once `failures` attempts have each failed at the deadline."""

    def __init__(self, objects: list[str], *, slow: bool = False, failures: int = 0) -> None:
        self._objects = objects
        self._slow = slow
        self._failures = failures

    async def list_objects(self, _request: object, options: object = None) -> _Response:
        if self._failures:
            self._failures -= 1
            await asyncio.sleep(_DEADLINE)
            raise ApiException(status=503, reason="Service Unavailable")
        if self._slow:
            await asyncio.sleep(_DEADLINE)
        return _Response(self._objects)

    async def check(self, body: ClientCheckRequest, options: object = None) -> CheckResponse:
        """No grant above the object, and one beneath it."""
        return CheckResponse(allowed=body.relation == "can_get_metadata")

    async def batch_check(self, body: ClientBatchCheckRequest, options: object = None) -> ClientBatchCheckResponse:
        return ClientBatchCheckResponse(
            result=[
                ClientBatchCheckSingleResponse(
                    allowed=item.relation == "can_get_metadata",
                    request=ClientTuple(user=item.user, relation=item.relation, object=item.object),
                    correlation_id=item.correlation_id or "",
                )
                for item in body.checks
            ]
        )


def _run_under_the_deadline(double: _Client) -> OpenFgaClient:
    client = cast(OpenFgaClient, double)
    expect_list_deadline(client, _DEADLINE)
    return client


_AT_THE_CAP = [f"warehouse:w{i}" for i in range(fga_reads.LIST_OBJECTS_SERVER_CAP)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client", "truncated", "timed_out"),
    [
        pytest.param(_Client([f"table:t{i}" for i in range(fga_reads.LIST_OBJECTS_SERVER_CAP)]), True, False, id="at-the-cap"),
        pytest.param(_Client([f"table:t{i}" for i in range(fga_reads.LIST_OBJECTS_SERVER_CAP - 1)]), False, False, id="one-under-the-cap"),
        pytest.param(_Client(["table:t"], slow=True), True, True, id="at-the-deadline"),
        pytest.param(_Client(["table:t"], failures=1), False, False, id="answered-in-time-after-a-slow-failure"),
    ],
)
async def test_a_listing_openfga_may_have_cut_is_marked_truncated_and_logged(
    client: _Client, truncated: bool, timed_out: bool, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        listing = await fga_reads.list_objects(
            _run_under_the_deadline(client), user="dex~gina", relation="can_get_metadata", object_type="table", retry=RetryPolicy(attempts=2)
        )

    assert (listing.truncated, listing.timed_out) == (truncated, timed_out)
    assert ("openfga_list_objects_possibly_truncated" in caplog.text) is truncated


@pytest.mark.asyncio
async def test_a_container_a_list_at_the_cap_leaves_out_is_checked_by_itself() -> None:
    client = _run_under_the_deadline(_Client(_AT_THE_CAP))

    assert await fga_reads.check(client, user="dex~gina", relation="can_get_metadata", obj="warehouse:left-out") is True


@pytest.mark.asyncio
async def test_a_container_a_late_list_leaves_out_is_unanswered_and_not_refused() -> None:
    client = _run_under_the_deadline(_Client(["warehouse:found"], slow=True))

    with pytest.raises(ServiceUnavailableError, match="deadline"):
        await fga_reads.check(client, user="dex~gina", relation="can_get_metadata", obj="warehouse:left-out")
