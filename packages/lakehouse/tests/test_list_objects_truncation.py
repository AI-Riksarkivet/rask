"""A listing OpenFGA cut at its cap or at its deadline says so to its caller.

OpenFGA's ListObjects and ListUsers have no pages and do not say they stopped, so an answer as long as the cap, or one that
took the deadline, is read as cut.
"""

import asyncio
import logging
from typing import cast

import pytest
from openfga_sdk.client import OpenFgaClient
from openfga_sdk.exceptions import ApiException

from lakehouse.governed import fga_reads
from lakehouse.governed.fga_resilience import RetryPolicy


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
            cast(OpenFgaClient, client),
            user="dex~gina",
            relation="can_get_metadata",
            object_type="table",
            deadline_seconds=_DEADLINE,
            retry=RetryPolicy(attempts=2),
        )

    assert (listing.truncated, listing.timed_out) == (truncated, timed_out)
    assert ("openfga_list_objects_possibly_truncated" in caplog.text) is truncated
