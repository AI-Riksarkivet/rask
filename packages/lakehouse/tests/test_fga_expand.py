"""The tree an estate admin reads to see why somebody has access, and the list of who has it.

A walk that stopped early is marked in the tree, because an admin would act on a partial answer as if it were whole.
"""

import asyncio
from typing import Any, cast

import pytest
from openfga_sdk import OpenFgaClient
from openfga_sdk.models import ExpandResponse, ListUsersResponse, ReadResponse

from lakehouse.governed import fga_reads
from tests.fga_answers import answer, tuple_json


#: An expand tree as the server's JSON spells it, which `tests/fga_answers.py` has the SDK decode.
type _Json = dict[str, Any]


def _present(**fields: Any) -> _Json:
    """The fields the server sends: it leaves out an arm a node does not have."""
    return {name: value for name, value in fields.items() if value is not None}


def _node(name: str, *, leaf: _Json | None = None, union: _Json | None = None, intersection: _Json | None = None, difference: _Json | None = None) -> _Json:
    return _present(name=name, leaf=leaf, union=union, intersection=intersection, difference=difference)


def _leaf(*, users: list[str] | None = None, computed: str | None = None, ttu: _Json | None = None) -> _Json:
    return _present(
        users={"users": users} if users is not None else None,
        computed={"userset": computed} if computed is not None else None,
        tupleToUserset=ttu,
    )


def _ttu(tupleset: str, computed: list[str]) -> _Json:
    return {"tupleset": tupleset, "computed": [{"userset": c} for c in computed]}


def _nodes(*children: _Json) -> _Json:
    return {"nodes": list(children)}


class _ExpandClient:
    """Serves a canned tree per `object#relation` and canned tuples per object."""

    def __init__(self, trees: dict[str, _Json], tuples: dict[str, list[tuple[str, str, str]]] | None = None) -> None:
        self.trees = trees
        self.tuples = tuples or {}
        self.expanded: list[str] = []
        self.reads: list[str] = []

    async def expand(self, body: Any, options: Any = None) -> ExpandResponse:
        key = f"{body.object}#{body.relation}"
        self.expanded.append(key)
        root = self.trees.get(key)
        return answer({"tree": {"root": root}} if root is not None else {}, ExpandResponse)

    async def read(self, tuple_key: Any, options: Any = None) -> ReadResponse:
        del options
        self.reads.append(tuple_key.object)
        rows = self.tuples.get(tuple_key.object, [])
        return answer({"tuples": [tuple_json(u, r, o) for u, r, o in rows], "continuation_token": ""}, ReadResponse)


def _client(trees: dict[str, _Json], tuples: dict[str, list[tuple[str, str, str]]] | None = None) -> OpenFgaClient:
    return cast(OpenFgaClient, _ExpandClient(trees, tuples))


def test_expand_normalises_every_leaf_kind() -> None:
    tree = _node(
        "table:t#reader",
        union=_nodes(
            _node("direct", leaf=_leaf(users=["user:alice", "user:*"])),
            _node("same-object", leaf=_leaf(computed="writer")),
            _node("from-parent", leaf=_leaf(ttu=_ttu("table:t#parent", ["reader"]))),
        ),
    )
    result = asyncio.run(fga_reads.expand(_client({"table:t#reader": tree}), relation="reader", obj="table:t"))

    assert result["name"] == "table:t#reader"
    kinds = [child["leaf"] for child in result["union"]]
    assert kinds[0]["users"] == ["user:alice", "user:*"]
    assert kinds[1]["computed"] == "writer"
    assert kinds[2]["tuple_to_userset"] == {"tupleset": "table:t#parent", "computed": ["reader"]}


def test_expand_preserves_intersection_and_difference() -> None:
    # A `but not` lost here would show an excluded subject as one who has access.
    tree = _node(
        "table:t#can_classify",
        intersection=_nodes(
            _node("a", leaf=_leaf(computed="writer")),
            _node(
                "b",
                difference={
                    "base": _node("base", leaf=_leaf(computed="classifier")),
                    "subtract": _node("sub", leaf=_leaf(users=["user:banned"])),
                },
            ),
        ),
    )
    result = asyncio.run(fga_reads.expand(_client({"table:t#can_classify": tree}), relation="can_classify", obj="table:t"))

    assert [c["name"] for c in result["intersection"]] == ["a", "b"]
    difference = result["intersection"][1]["difference"]
    assert difference["base"]["leaf"]["computed"] == "classifier"
    assert difference["subtract"]["leaf"]["users"] == ["user:banned"]


def test_expand_returns_empty_dict_when_the_relation_resolves_to_nothing() -> None:
    assert asyncio.run(fga_reads.expand(_client({}), relation="reader", obj="table:t")) == {}


def test_expand_depth_cap_marks_rather_than_drops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fga_reads, "_MAX_EXPAND_DEPTH", 1)
    tree = _node("root", union=_nodes(_node("deep", union=_nodes(_node("deeper")))))
    result = asyncio.run(fga_reads.expand(_client({"table:t#reader": tree}), relation="reader", obj="table:t"))
    assert result["union"][0]["truncated"] is True


def test_expand_tree_depth_one_costs_exactly_one_expand_and_flags_what_continues() -> None:
    client = _ExpandClient({"table:t#reader": _node("table:t#reader", leaf=_leaf(computed="writer"))})
    result = asyncio.run(fga_reads.expand_tree(cast(OpenFgaClient, client), relation="reader", obj="table:t"))
    assert result["leaf"].get("expanded") is None
    assert result["leaf"]["continues"] is True
    assert client.expanded == ["table:t#reader"]


def test_expand_tree_does_not_read_tuples_it_cannot_use() -> None:
    # The leaf is `reader from parent` at the last level the call may expand.
    client = _ExpandClient(
        trees={"table:t#reader": _node("table:t#reader", leaf=_leaf(ttu=_ttu("table:t#parent", ["reader"])))},
        tuples={"table:t": [("namespace:db1", "parent", "table:t")]},
    )
    result = asyncio.run(fga_reads.expand_tree(cast(OpenFgaClient, client), relation="reader", obj="table:t"))
    assert client.reads == []
    assert result["leaf"]["continues"] is True


def test_expand_tree_marks_a_cycle_instead_of_spinning() -> None:
    # A namespace may be the parent of a namespace, so wrong parent tuples can make a loop.
    client = _ExpandClient(
        trees={
            "namespace:a#reader": _node("namespace:a#reader", leaf=_leaf(ttu=_ttu("namespace:a#parent", ["reader"]))),
            "namespace:b#reader": _node("namespace:b#reader", leaf=_leaf(ttu=_ttu("namespace:b#parent", ["reader"]))),
        },
        tuples={"namespace:a": [("namespace:b", "parent", "namespace:a")], "namespace:b": [("namespace:a", "parent", "namespace:b")]},
    )
    result = asyncio.run(fga_reads.expand_tree(cast(OpenFgaClient, client), relation="reader", obj="namespace:a", max_depth=6))

    hop = result["leaf"]["expanded"][0]
    assert hop["name"] == "namespace:b#reader"
    assert hop["leaf"]["expanded"][0] == {"name": "namespace:a#reader", "cycle": True}


def test_expand_tree_clamps_max_depth_to_the_module_ceiling() -> None:
    chain = {f"table:t#r{i}": _node(f"table:t#r{i}", leaf=_leaf(computed=f"r{i + 1}")) for i in range(20)}
    client = _ExpandClient(chain)
    asyncio.run(fga_reads.expand_tree(cast(OpenFgaClient, client), relation="r0", obj="table:t", max_depth=999))
    assert len(client.expanded) == fga_reads.MAX_EXPAND_TREE_DEPTH


def test_list_users_returns_a_userset_as_its_objects_id() -> None:
    class _Client:
        async def list_users(self, body: Any, options: Any = None) -> ListUsersResponse:
            del body
            return answer(
                {
                    "users": [
                        {"userset": {"type": "role", "id": "stewards", "relation": "assignee"}},
                        {"object": {"type": "user", "id": "alice"}},
                        {"wildcard": {"type": "user"}},
                    ]
                },
                ListUsersResponse,
            )

    result = asyncio.run(fga_reads.list_fga_users(cast(OpenFgaClient, _Client()), relation="reader", obj="table:t", deadline_seconds=3)).users
    assert result == ["role:stewards#assignee", "user:*", "user:alice"]
