"""`authorize_grant`: a grant or a revoke is allowed or refused for the rung its body names.

The gate reads the body before Pydantic does, so it must answer every malformed shape itself.
"""

import asyncio
import json
from typing import Any, cast

import pytest
from fastapi import Request
from lance_namespace import InvalidInputError, PermissionDeniedError
from starlette.types import Message

from catalog.api.authz import grant_authority
from catalog.api.authz.context import AuthzContext
from lakehouse.naming import UUID_PROPERTY
from tests.callers import person
from tests.catalog_settings import governed_settings
from tests.unit.named_resolver import NamedResolver


def _run(body: Any) -> None:
    """Drive the gate on a grant of the namespace `gold`. The client is a bare object, so a gate that asked OpenFGA anything
    would fail with an `AttributeError`."""
    asyncio.run(
        grant_authority.authorize_grant(
            _request(body),
            cast(Any, object()),
            NamedResolver(),
            context=_context(),
            user="dex~alice",
            fga_type="namespace",
            segments=["gold"],
        )
    )


def _context() -> AuthzContext:
    """alice's request on a governed catalog whose client answers no question."""
    return AuthzContext(client=cast(Any, object()), settings=governed_settings(), token=person("alice"))


def _request(body: Any) -> Request:  # noqa: ANN401 — any JSON the client sends
    """A POST whose body is `body` as JSON, as the server receives it."""
    payload = json.dumps(body).encode()

    async def _receive() -> Message:
        return {"type": "http.request", "body": payload, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/", "headers": []}, _receive)


#: alice's namespace, the object every grant below is asked on.
_GRANTED_ON = "lance_catalog$db"


@pytest.mark.parametrize(
    ("caller", "held", "door", "body", "status", "detail"),
    [
        pytest.param(
            "kevin",
            [("reader", None), ("pass_grants", None)],
            "grant",
            {"user": "dex~bob", "relation": "reader"},
            200,
            None,
            id="a-delegate-may-grant-the-rung-it-holds",
        ),
        pytest.param(
            "kevin",
            [("reader", None), ("pass_grants", None)],
            "grant",
            {"user": "dex~bob", "relation": "writer"},
            403,
            None,
            id="and-is-refused-the-rung-above-it",
        ),
        pytest.param(
            "kevin",
            [("reader", None), ("pass_grants", None)],
            "revoke",
            {"user": "dex~alice", "relation": "reader"},
            403,
            None,
            id="nor-may-it-revoke-the-rung-it-may-grant",
        ),
        pytest.param("mallory", [], "grant", {"user": "dex~bob", "relation": "owner"}, 403, None, id="a-caller-holding-nothing-is-refused"),
        pytest.param("alice", [], "grant", {"user": "dex~alice", "relation": "owner"}, 200, None, id="re-granting-yourself-what-you-hold-is-allowed"),
        pytest.param(
            "judy",
            [("manage_grants", None), ("assignee", "role:stewards")],
            "grant",
            {"user": "role:stewards#assignee", "relation": "owner"},
            403,
            "may not raise your own access",
            id="a-grant-to-a-userset-you-are-inside-raises-your-own-access",
        ),
        pytest.param(
            "judy",
            [("manage_grants", None), ("owner", None)],
            "revoke",
            {"user": "dex~judy", "relation": "owner"},
            200,
            None,
            id="revoking-your-own-rung-is-never-an-elevation",
        ),
        pytest.param(
            "judy",
            [("manage_grants", None)],
            "revoke",
            {"user": "dex~judy", "relation": "writer"},
            200,
            None,
            id="revoking-a-rung-you-do-not-hold-is-no-elevation-either",
        ),
    ],
)
def test_a_grant_is_gated_on_the_rung_in_its_body_and_never_raises_its_callers_own_access(
    governed_catalog: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    caller: str,
    held: list[tuple[str, str | None]],
    door: str,
    body: dict[str, str],
    status: int,
    detail: str | None,
) -> None:
    """A caller may not grant themselves a rung they do not hold, directly or through a group they are in. OpenFGA cannot
    express "the grantee is not the caller", so the door has to check it.

    Each caller holds the tuples `held` names on alice's namespace, or on the object a pair names.
    """
    catalog = governed_catalog
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    described = catalog.client.post(f"/v1/namespace/{_GRANTED_ON}/describe", json={}, headers=catalog.bearer("alice"))
    namespace = f"namespace:{described.json()['properties'][UUID_PROPERTY]}"
    if held:
        catalog.store.write(*((catalog.person(caller), relation, obj or namespace) for relation, obj in held))
    before = catalog.store.tuples()

    answered = catalog.client.post(f"/management/v1/namespace/{_GRANTED_ON}/access/{door}", json=body, headers=catalog.bearer(caller))

    assert answered.status_code == status, answered.text
    if status == 403:
        assert answered.json()["code"] == 15, answered.text
    if detail is not None:
        assert detail in answered.json()["detail"], answered.text
    grantee = body["user"] if body["user"].startswith("role:") else f"user:{body['user']}"
    changed = catalog.store.tuples() ^ before
    named = (grantee, body["relation"], namespace)
    expected = {named} if status == 200 and (door == "grant") != (named in before) else set()
    assert changed == expected, f"the door changed {changed}, not {expected}"


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        pytest.param([], r"^malformed access request body$", id="a-body-that-is-no-object"),
        pytest.param({"user": "dex~bob"}, r"^malformed access request body: 'relation' must be a string$", id="no-relation"),
    ],
)
def test_a_malformed_body_is_a_malformed_request(body: Any, refusal: str) -> None:  # noqa: ANN401 — any JSON the client sends
    with pytest.raises(InvalidInputError, match=refusal):
        _run(body)


@pytest.mark.parametrize("gate", [pytest.param(grant_authority.authorize_grant, id="grant"), pytest.param(grant_authority.authorize_revoke, id="revoke")])
def test_a_phantom_rung_is_refused_before_reaching_openfga(gate: Any) -> None:
    """`parent` is a relation of the model and no rung, so there is no `can_grant_parent`. OpenFGA refuses a relation the model
    does not define, which the catalog would answer as a 503."""
    request = _request({"user": "dex~bob", "relation": "parent"})

    with pytest.raises(PermissionDeniedError, match=r"^'parent' is not a grantable rung on namespace$"):
        asyncio.run(gate(request, cast(Any, object()), NamedResolver(), context=_context(), user="dex~alice", fga_type="namespace", segments=["gold"]))
