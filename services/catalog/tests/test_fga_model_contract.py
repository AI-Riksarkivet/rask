"""Every object type and relation the catalog can check is defined in the compiled OpenFGA model.

OpenFGA answers a check of an undefined relation 400, which the catalog fails closed as a 503 for every caller, owners
included. The pairs are enumerated by driving the resolvers of `catalog.api.authz`.
"""

import asyncio
from typing import Any, cast

import httpx
import pyarrow as pa
import pytest
from fastapi import Request
from lance_namespace import InternalError
from openfga_sdk import OpenFgaClient
from starlette.datastructures import State

from catalog.api import read_actions
from catalog.api.authz import grant_authority, route_guard, rungs
from catalog.api.authz.context import AuthzContext
from catalog.api.dependencies import Resolver
from catalog.core import write_judge
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed import fga_model, fga_reads
from tests.callers import person
from tests.catalog_settings import governed_settings
from tests.unit.named_resolver import NamedResolver


#: Stands in for the OpenFGA client. The resolvers only hand it to the two calls the recording fakes below replace.
_CLIENT = cast("OpenFgaClient", object())


def _model_relations() -> dict[str, set[str]]:
    """The relations each object type defines in the compiled `model.json`."""
    model = fga_model.load_model()
    return {td["type"]: set(td.get("relations") or {}) for td in model["type_definitions"]}


class _FakeRequest:
    """What the authorizers read of a request: its JSON body, and the state a grant gate keeps its verdict on."""

    def __init__(self, body: dict[str, Any]) -> None:
        self._body = body
        self.state = State()

    async def json(self) -> dict[str, Any]:
        return self._body


def _rung_type(rung: write_judge.Rung) -> str:
    """The object type a rung is asked on: a named table's or namespace's kind, else its object's type."""
    return rung.on.kind if isinstance(rung.on, write_judge.Named) else _obj_type(rung.on)


def _obj_type(obj: str) -> str:
    return obj.split(":", 1)[0]


def _catalog_pairs(monkeypatch: pytest.MonkeyPatch) -> set[tuple[str, str]]:
    """Every `(object_type, relation)` that `catalog.api.authz` can send to OpenFGA."""
    pairs: set[tuple[str, str]] = set()
    settings = governed_settings()

    # 1. Every guarded type with every suffix the rung maps declare. A suffix the type does not declare is refused before
    #    OpenFGA is asked, so it adds no pair. `transaction` never routes through here.
    suffixes = (
        {*m for m in rungs.OWNER_SUFFIX_RELATION.values()}
        | {*m for m in rungs.WRITER_SUFFIX_RELATION.values()}
        | set(read_actions.META_READ_ACTIONS)
        | set(read_actions.DATA_READ_ACTIONS)
    )
    # `authorize` handles `classification` before it reads the suffix maps, so the maps say nothing about that type.
    for fga_type in set(rungs.FGA_TYPE.values()) - {"classification"}:
        for suffix in suffixes:
            for method in ("POST", "GET"):
                try:
                    relation = rungs.action_relation(fga_type, suffix, method=method)
                except InternalError:
                    continue
                pairs.add((fga_type, relation))

    # 2. A create is asked on the parent, a namespace or a warehouse, so each `can_create_*` must resolve on both types.
    resolver = Resolver(cast("Request", None), settings)
    for resource, suffix in ((resource, suffix) for resource, suffixes in rungs.CREATE_ON_PARENT_SUFFIXES.items() for suffix in suffixes):
        nested = rungs.create_parent_rung(resource, ["acme-wh", "parent_ns", "child"], suffix=suffix)
        assert nested is not None
        pairs.add((_rung_type(nested), nested.relation))
        top = rungs.create_parent_rung(resource, ["acme-wh", "child"], suffix=suffix)
        assert top is not None and isinstance(top.on, write_judge.Named)
        warehouse = asyncio.run(resolver.object(top.on.kind, list(top.on.segments)))
        assert warehouse is not None and _obj_type(warehouse) == "warehouse", f"a create directly in a warehouse is asked on {warehouse!r}"
        # A weaker relation, such as `can_get_metadata`, would resolve on the warehouse too, so the relation is compared.
        assert top.relation == nested.relation, (
            f"the create in a warehouse for {resource!r} asks for {top.relation!r} while the nested create asks "
            f"for {nested.relation!r}: a warehouse parent must not downgrade the tier it demands"
        )
        pairs.add((_obj_type(warehouse), top.relation))

    # 3. Transactions, asked on the table their id names, and the batch routes.
    checked: list[tuple[str, str]] = []

    async def rec_check(_client: object, *, user: str, relation: str, obj: str, context: object = None) -> bool:
        checked.append((_obj_type(obj), relation))
        return True

    async def rec_batch(_client: object, *, user: str, relation: str, objects: list[str]) -> dict[str, bool]:
        checked.extend((_obj_type(o), relation) for o in objects)
        return dict.fromkeys(objects, True)

    monkeypatch.setattr(fga_reads, "check", rec_check)
    monkeypatch.setattr(fga_reads, "batch_check", rec_batch)

    token = person("alice")
    for suffix in ("describe", "alter"):
        asyncio.run(route_guard.authorize_transaction(_CLIENT, NamedResolver(), ["acme-wh", "db1", "t", "txn1"], suffix=suffix, token=token))

    body = {
        "entries": [{"id": ["acme-wh", "db1", "users"]}],
        "operations": [
            {"declare_table": {"id": ["acme-wh", "db1", "new"]}},  # create-on-parent
            *[{op: {"id": ["acme-wh", "db1", "a"]}} for op in rungs.BATCH_OWNER_OPS],  # owner tier
            {"commit_table": {"id": ["acme-wh", "db1", "b"]}},  # generic writer tier
        ],
    }
    asyncio.run(route_guard.authorize_batch(cast("Request", _FakeRequest(body)), _CLIENT, NamedResolver(), user="dex~alice"))

    # 4. A rename asks one rung on its source and one where the table lands, in the same namespace or in another.
    for destination in (["acme-wh", "db1", "renamed"], ["acme-wh", "db2", "child"]):
        pairs.add(("table", rungs.rename_relation(["acme-wh", "db1", "child"], destination)))
        landing = rungs.rename_landing_rung(["acme-wh", "db1", "child"], destination)
        pairs.add((_rung_type(landing), landing.relation))

    pairs.update(checked)
    return pairs


def test_every_relation_the_catalog_checks_exists_in_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model_relations()
    pairs = _catalog_pairs(monkeypatch)
    assert pairs, "enumeration produced no pairs — the resolvers are not being driven"

    phantom = sorted(f"{t}#{r}" for t, r in pairs if t not in model or r not in model.get(t, set()))
    assert not phantom, (
        f"the app can check relations that do NOT exist in lakehouse/governed/auth/model.json: {phantom}. "
        "OpenFGA rejects these (relation not found) and lakehouse.governed.fga_resilience fails closed → 503 for every caller."
    )


#: alice's table and namespace, on which bob holds one rung when he sends a door's request.
_TIER_TABLE, _TIER_NAMESPACE = "lance_catalog$db$t", "lance_catalog$db"
_TIER_ROWS = encode_arrow_stream(pa.table({"id": pa.array([1, 2], pa.int64()), "v": pa.array([10, 20], pa.int64())}))
_TIER_QUERY = {"k": 10, "vector": {"single_vector": []}}

#: Each door: the type bob is granted on, the rung that refuses him (none for a read), the rung that admits him, then the
#: method, path and keywords.
_TIERED: list[Any] = [
    *[
        pytest.param("table", "writer", "owner", "POST", f"/management/v1/table/{_TIER_TABLE}/{suffix}", {"json": body}, id=f"table-{suffix}")
        for suffix, body in (("access/check", {"user": "dex~carol", "relation": "can_read_data"}), ("access/graph", {}))
    ],
    *[
        pytest.param("namespace", "writer", "owner", "POST", f"/management/v1/namespace/{_TIER_NAMESPACE}/{suffix}", {"json": body}, id=f"namespace-{suffix}")
        for suffix, body in (("access/check", {"user": "dex~carol", "relation": "can_get_metadata"}), ("access/graph", {}))
    ],
    pytest.param("table", "writer", "owner", "POST", f"/v1/table/{_TIER_TABLE}/branches/delete", {"json": {"name": "b"}}, id="branches-delete"),
    pytest.param("table", "writer", "owner", "POST", f"/v1/table/{_TIER_TABLE}/tags/delete", {"json": {"tag": "t"}}, id="tags-delete"),
    *[
        pytest.param("table", None, "reader", method, path, sent, id=name)
        for name, method, path, sent in (
            ("query", "POST", f"/v1/table/{_TIER_TABLE}/query", {"json": _TIER_QUERY}),
            ("count-rows", "POST", f"/v1/table/{_TIER_TABLE}/count_rows", {"json": {}}),
            ("explain-plan", "POST", f"/v1/table/{_TIER_TABLE}/explain_plan", {"json": {"query": _TIER_QUERY}}),
            ("analyze-plan", "POST", f"/v1/table/{_TIER_TABLE}/analyze_plan", {"json": _TIER_QUERY}),
            ("changes", "POST", f"/management/v1/table/{_TIER_TABLE}/changes", {"json": {"begin_version": 0, "end_version": 1}}),
            ("credentials", "POST", f"/management/v1/table/{_TIER_TABLE}/credentials", {"json": {}}),
            ("stats", "POST", f"/v1/table/{_TIER_TABLE}/stats", {"json": {}}),
            ("tags-version", "POST", f"/v1/table/{_TIER_TABLE}/tags/version", {"json": {"tag": "t"}}),
            ("version-list", "POST", f"/v1/table/{_TIER_TABLE}/version/list", {"json": {}}),
            ("history", "GET", f"/management/v1/table/{_TIER_TABLE}/history", {}),
            ("size", "GET", f"/management/v1/table/{_TIER_TABLE}/size", {}),
        )
    ],
]


@pytest.mark.parametrize(("on", "below", "rung", "method", "path", "sent"), _TIERED)
def test_a_door_admits_the_rung_its_tier_names_and_refuses_the_one_below(
    governed_catalog: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    on: str,
    below: str | None,
    rung: str,
    method: str,
    path: str,
    sent: dict[str, Any],
) -> None:
    """A door that discloses who holds what, or destroys versions or their pins, needs the owner's rung.

    A door that returns data or metadata, the change feed included, needs only the reader's.
    """
    catalog, alice = governed_catalog, governed_catalog.bearer("alice")
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    created = catalog.client.post(f"/v1/table/{_TIER_TABLE}/create", content=_TIER_ROWS, headers={**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert created.status_code == 200, created.text
    for ref, body in (("tags/create", {"tag": "t", "version": 1}), ("branches/create", {"name": "b"})):
        assert catalog.client.post(f"/v1/table/{_TIER_TABLE}/{ref}", json=body, headers=alice).status_code == 200
    grant_door = f"/management/v1/{on}/{_TIER_TABLE if on == 'table' else _TIER_NAMESPACE}/access/grant"

    def _as_bob_holding(relation: str | None) -> httpx.Response:
        if relation is not None:
            granted = catalog.client.post(grant_door, json={"user": "dex~bob", "relation": relation}, headers=alice)
            assert granted.status_code == 200, granted.text
        return catalog.client.request(method, path, headers=catalog.bearer("bob"), **sent)

    refused = _as_bob_holding(below)
    assert (refused.status_code, refused.json()["code"]) in {(403, 15), (404, 4)}, f"{path} admitted bob holding {below!r}: {refused.text}"
    assert below is None or refused.status_code == 403, f"{path} hid itself from bob holding {below!r}: {refused.text}"
    admitted = _as_bob_holding(rung)
    assert admitted.status_code not in {401, 403, 404}, f"{path} refused bob holding {rung!r}: {admitted.status_code} {admitted.text}"


def _types_served_by(suffix: str) -> set[str]:
    """The OpenFGA types whose `<type>_router` carries a route ending in `suffix`."""
    from catalog.api.v1.endpoints import access as access_module

    return {
        name.removesuffix("_router")
        for name, obj in vars(access_module).items()
        if name.endswith("_router") and any(r.path.endswith(f"/{suffix}") for r in obj.routes)
    }


def test_grant_routes_are_intercepted_before_the_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """`access/grant` and `access/revoke` are authorized on the rung their body names, and no suffix map declares them.

    Without the interception every grant and revoke would be refused for every caller. A type that lacks the relation
    the revoke gate checks would answer 503 to every revoke.
    """
    from catalog.api.authz.rungs import GRANT_SUFFIXES
    from catalog.api.v1.endpoints.access import _grantable_relations

    assert frozenset({"access/grant", "access/revoke"}) == GRANT_SUFFIXES
    # The types are read off the routes: `estate` declares `owner` but has no grant route, so it needs no grantable rung.
    served = _types_served_by("access/grant")
    assert served == {"table", "namespace", "warehouse", "project", "classification"}, f"the grant doors changed: {sorted(served)}"
    for fga_type in sorted(served):
        assert _grantable_relations(fga_type), f"{fga_type} has a grant route and no grantable rung — the door admits nothing"

    # A grant door with no revoke door would hand out grants nothing could take back.
    revoked = _types_served_by("access/revoke")
    assert revoked == served, f"each grant door needs its revoke door: grant serves {sorted(served)}, revoke {sorted(revoked)}"
    checked: set[tuple[str, str]] = set()

    async def rec_check(_client: object, *, user: str, relation: str, obj: str, context: object = None) -> bool:
        checked.add((_obj_type(obj), relation))
        # alice is not the declaring identity, whom the gate admits before it asks the object's own rung.
        return relation != grant_authority.DECLARE_GRANTS

    monkeypatch.setattr(fga_reads, "check", rec_check)
    context = AuthzContext(client=_CLIENT, settings=governed_settings(), token=person("alice"))
    for fga_type in sorted(revoked):
        for rung in _grantable_relations(fga_type):
            request = cast("Request", _FakeRequest({"user": "dex~bob", "relation": rung}))
            asyncio.run(
                grant_authority.authorize_revoke(request, _CLIENT, NamedResolver(), context=context, user="dex~alice", fga_type=fga_type, segments=["x"])
            )
    model = _model_relations()
    undefined = sorted(f"{t}#{r}" for t, r in checked if r not in model[t])
    assert not undefined, f"the revoke gate checks {undefined}, which the model does not define: OpenFGA refuses each, and every revoke there answers 503"
