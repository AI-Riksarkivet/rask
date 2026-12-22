"""The audit of a revoke that failed part way, and the access tree when two of its branches meet."""

import asyncio
import logging
from typing import Any, ClassVar, cast

import aiohttp
import pytest
from lance_namespace import ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import ClientTuple
from openfga_sdk.models import ExpandResponse

from lakehouse.governed import fga_reads, fga_resilience, fga_writes
from lakehouse.governed.audit import AUDIT_LOGGER
from tests.fga_answers import answer


def _client(c: object) -> OpenFgaClient:
    return cast(OpenFgaClient, c)


def test_delete_tuples_audits_the_tuples_that_landed_before_it_fails(caplog: pytest.LogCaptureFixture) -> None:
    """Grants are deleted one at a time. The first is gone from OpenFGA when the second fails, so the trail must say so."""

    class _FlakyDeleteClient:
        def __init__(self) -> None:
            self.writes = 0

        async def write(self, body: Any, *_a: object, **_k: object) -> None:
            del body
            self.writes += 1
            if self.writes > 1:
                raise aiohttp.ClientConnectionError("connection refused")

    doomed = [
        ClientTuple(user="user:alice", relation="owner", object="table:t"),
        ClientTuple(user="user:bob", relation="reader", object="table:t"),
    ]
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER), pytest.raises(ServiceUnavailableError):
        asyncio.run(
            fga_writes.delete_tuples(
                _client(_FlakyDeleteClient()),
                doomed,
                actor="admin",
                origin="admin_api",
                retry=fga_resilience.RetryPolicy(attempts=1, backoff_seconds=0.0, max_backoff_seconds=0.0),
            )
        )

    removed = [r for r in caplog.records if r.name == AUDIT_LOGGER and getattr(r, "audit.action", None) == "access_tuple_delete"]
    assert [getattr(r, "audit.grantee") for r in removed] == ["user:alice"], (
        "the tuple OpenFGA confirmed removed must be audited even though a later tuple failed"
    )


def _leaf_node(name: str, *, computed: str | None = None, users: list[str] | None = None) -> dict[str, Any]:
    """A leaf as the server's expand JSON spells it, which leaves out the arms a leaf does not have."""
    leaf = {"computed": {"userset": computed}} if computed else {"users": {"users": users}} if users is not None else {}
    return {"name": name, "leaf": leaf}


class _DiamondClient:
    """`can_read` reaches `owner` through both `writer` and `reader`."""

    _TREE: ClassVar[frozendict[str, Any]] = frozendict(
        {
            "can_read": None,  # union, built below
            "writer": _leaf_node("table:t#writer", computed="table:t#owner"),
            "reader": _leaf_node("table:t#reader", computed="table:t#owner"),
            "owner": _leaf_node("table:t#owner", users=["user:alice"]),
        }
    )

    async def expand(self, body: Any, *_a: object, **_k: object) -> object:
        relation = body.relation
        if relation == "can_read":
            root = {
                "name": "table:t#can_read",
                "union": {
                    "nodes": [
                        _leaf_node("table:t#can_read", computed="table:t#writer"),
                        _leaf_node("table:t#can_read", computed="table:t#reader"),
                    ]
                },
            }
        else:
            root = self._TREE[relation]
        return answer({"tree": {"root": root}}, ExpandResponse)


def test_expand_tree_does_not_call_a_diamond_a_cycle() -> None:
    """Two branches reach the same relation. Marked a cycle, the second would lose the person who holds it."""
    tree = asyncio.run(
        fga_reads.expand_tree(
            _client(_DiamondClient()),
            relation="can_read",
            obj="table:t",
            max_depth=4,
            retry=fga_resilience.RetryPolicy(attempts=1, backoff_seconds=0.0, max_backoff_seconds=0.0),
        )
    )
    branches = tree["union"]
    assert len(branches) == 2
    holders = []
    for branch in branches:
        rung = branch["leaf"]["expanded"][0]
        assert not rung.get("cycle"), f"a diamond arm was mislabelled a cycle: {rung}"
        owner = rung["leaf"]["expanded"][0]
        assert not owner.get("cycle"), f"the shared rung was mislabelled a cycle: {owner}"
        holders.append(owner["leaf"]["users"])
    assert holders == [["user:alice"], ["user:alice"]]
