"""The hierarchy tuples written when an object is created and removed when it goes.

`parent` lets a grant on a namespace reach its tables. `child` lets whoever may read one table see the namespace and
warehouse that hold it.
"""

import asyncio
from typing import Any, cast

from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import ClientTuple
from openfga_sdk.models import ReadResponse

from lakehouse.governed import fga_writes
from tests.fga_answers import answer, tuple_json


def _tuple(user: str, relation: str, obj: str) -> dict[str, Any]:
    """A stored tuple as a `Read` answer lists it."""
    return tuple_json(user, relation, obj)


def _keys(tuples: list[ClientTuple]) -> set[tuple[str, str, str]]:
    return {(t.user, t.relation, t.object) for t in tuples}


#: Grants are held by an object's uuid.
_TABLE = "table:0b6f8a52-4c1e-4f7a-9d3e-2a1c5b7e9f01"
_NAMESPACE = "namespace:7d2e4c19-8a3b-4e6f-b1d0-5c9a2e8f3b47"


def _client(c: object) -> OpenFgaClient:
    """Cast a fake to the SDK client type (it only needs the called methods)."""
    return cast(OpenFgaClient, c)


class _WriteClient:
    """Records the tuples it is asked to write."""

    def __init__(self) -> None:
        self.written: list[ClientTuple] = []

    async def write(self, body: Any, *_a: object, **_k: object) -> None:
        self.written.extend(body.writes or [])


class _ReadDeleteClient:
    """Serves one canned read page and accumulates the per-tuple deletes."""

    def __init__(self, tuples: list[dict[str, Any]]) -> None:
        self._tuples = tuples
        self.deleted: list[ClientTuple] = []

    async def read(self, _body: Any = None, options: Any = None, *_a: object, **_k: object) -> ReadResponse:
        return answer({"tuples": self._tuples, "continuation_token": ""}, ReadResponse)

    async def write(self, body: Any, *_a: object, **_k: object) -> None:
        self.deleted.extend(body.deletes)


def test_grant_on_create_writes_no_edges_for_a_root_object() -> None:
    fake = _WriteClient()
    asyncio.run(fga_writes.grant_on_create(_client(fake), owner="dex~alice", obj=_TABLE, actor="dex~alice", origin="create"))
    assert _keys(fake.written) == {("user:dex~alice", "owner", _TABLE)}


def test_grant_on_create_skips_the_inverse_when_the_parent_type_declares_no_child() -> None:
    """A `classification`'s parent is the `estate`, which declares no `child` relation for a rule to read."""
    fake = _WriteClient()
    asyncio.run(
        fga_writes.grant_on_create(
            _client(fake),
            owner="dex~alice",
            obj="classification:pii",
            actor="dex~alice",
            origin="create",
            parent_object="estate:rask",
        )
    )
    assert _keys(fake.written) == {
        ("user:dex~alice", "owner", "classification:pii"),
        ("estate:rask", "parent", "classification:pii"),
    }


def test_revoke_skips_the_inverse_edge_for_a_parent_type_that_declares_no_child() -> None:
    """A create and a drop must agree on which tuples there are, or the drop leaves some behind."""
    fake = _ReadDeleteClient([_tuple("estate:rask", "parent", "classification:pii")])
    removed = asyncio.run(fga_writes.revoke_object_tuples(_client(fake), "classification:pii", actor="test", origin="create"))
    assert len(removed) == 1
    assert _keys(fake.deleted) == {("estate:rask", "parent", "classification:pii")}
