"""A listing OpenFGA cut at its cap says so to its caller.

ListObjects has no pagination: a result at the server's cap is more likely its ceiling than the true count. The five
governed listings intersect their rows against this call and mint a page cursor from it, so each must be able to learn
the answer was cut. The client is a stand-in for the transport alone: the cap is 1,000 objects of one subject.
"""

import logging
from typing import cast

import pytest
from openfga_sdk.client import OpenFgaClient

from lakehouse.governed import fga_reads


class _Response:
    def __init__(self, objects: list[str]) -> None:
        self.objects = objects


class _Client:
    def __init__(self, objects: list[str]) -> None:
        self._objects = objects

    async def list_objects(self, _request: object, options: object = None) -> _Response:
        return _Response(self._objects)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("count", "truncated"),
    [
        pytest.param(fga_reads.LIST_OBJECTS_SERVER_CAP, True, id="at-the-cap"),
        pytest.param(fga_reads.LIST_OBJECTS_SERVER_CAP - 1, False, id="one-under-the-cap"),
    ],
)
async def test_a_listing_at_the_servers_cap_is_marked_truncated_and_logged(count: int, truncated: bool, caplog: pytest.LogCaptureFixture) -> None:
    objects = [f"table:t{i}" for i in range(count)]

    with caplog.at_level(logging.WARNING):
        listing = await fga_reads.list_objects(cast(OpenFgaClient, _Client(objects)), user="dex~gina", relation="can_get_metadata", object_type="table")

    assert (len(listing.objects), listing.truncated) == (count, truncated)
    assert ("openfga_list_objects_possibly_truncated" in caplog.text) is truncated
