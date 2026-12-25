"""What `mode` does when a namespace that exists is created again, or one that is gone is dropped.

alice and bob may each create a namespace in the warehouse, and only a namespace's owner may drop it.
"""

import logging
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from lakehouse.governed.audit import AUDIT_LOGGER
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.warehouse_records import WarehouseRecord
from tests import seeding
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import GovernedCatalog
from tests.postgres_server import PostgresDatabase


WAREHOUSE = "acme-bucket"
WAREHOUSE_OBJECT = f"warehouse:{WAREHOUSE}"

type Triple = tuple[str, str, str]


@pytest.fixture
def warehouse(governed_catalog: GovernedCatalog) -> WarehouseRecord:
    """Warehouse `WAREHOUSE` of project acme."""
    return governed_catalog.serve_warehouse({"id": WAREHOUSE, "project": "acme"})


@pytest.fixture
def governed(governed_catalog: GovernedCatalog, warehouse: WarehouseRecord) -> GovernedCatalog:
    """The catalog, acting as alice."""
    del warehouse
    governed_catalog.store.write((governed_catalog.person("alice"), "writer", WAREHOUSE_OBJECT))
    governed_catalog.act_as("alice")
    return governed_catalog


def _naming(catalog: GovernedCatalog, obj: str) -> set[Triple]:
    """Every tuple that names `obj` as its object or its user."""
    return {t for t in catalog.store.tuples() if obj in (t[0], t[2])}


def _create_top_level(client: TestClient, name: str) -> None:
    """Create namespace `name` directly in the warehouse."""
    resp = client.post(f"/v1/namespace/{WAREHOUSE}${name}/create", json={})
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize(
    ("caller", "name", "mode", "answer", "denials"),
    [
        pytest.param("bob", "ghost", "Skip", (200, None), [], id="a-missing-namespace-is-skipped"),
        pytest.param("bob", "hidden", "skip", (200, None), [None], id="one-the-caller-cannot-see-is-answered-as-missing"),
        pytest.param("bob", "shown", "Skip", (403, 15), [None], id="one-the-caller-sees-and-may-not-drop-is-refused"),
        pytest.param("carol", "ghost", "Skip", (403, 15), ["no_such_object"], id="a-caller-who-sees-nothing-above-the-name-is-refused"),
        pytest.param("bob", "ghost", "Fail", (404, 1), ["no_such_object"], id="fail-says-it-is-missing"),
    ],
)
def test_a_drop_that_skips_succeeds_on_a_namespace_missing_to_its_caller_and_drops_nothing(  # noqa: PLR0913 - parametrized
    governed: GovernedCatalog, caplog: pytest.LogCaptureFixture, caller: str, name: str, mode: str, answer: tuple[int, int | None], denials: list[str | None]
) -> None:
    """bob reads `shown`, so he sees the warehouse, and holds nothing on `hidden`. carol holds nothing.

    `denials` holds the reason of each denial the trail records. Dropping what is not there denies bob nothing, and
    dropping what he cannot see does, though he is not told.
    """
    objects = {}
    for made in ("shown", "hidden"):
        _create_top_level(governed.client, made)
        objects[made] = f"namespace:{_properties(governed.client, made)[UUID_PROPERTY]}"
    governed.store.write((governed.person("bob"), "reader", objects["shown"]))
    held = governed.store.tuples()
    # The app module reads its settings at import, so it is imported after the fixture has set the environment.
    from catalog.api.dependencies import get_control_emitter
    from catalog.main import app

    control = ControlEmitterDouble()
    app.dependency_overrides[get_control_emitter] = lambda: control
    governed.act_as(caller)
    caplog.clear()

    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        resp = governed.client.post(f"/v1/namespace/{WAREHOUSE}${name}/drop?force=true", json={"mode": mode})

    assert (resp.status_code, resp.json().get("code")) == answer, resp.text
    assert resp.status_code != 200 or resp.json() == {}, "a skipped drop tells what it skipped"
    denied = [r for r in caplog.records if (getattr(r, "audit.action", None), getattr(r, "audit.outcome", None)) == ("authz", "deny")]
    obj = objects.get(name, f"namespace:{WAREHOUSE}${name}")
    assert [(getattr(r, "audit.relation"), getattr(r, "audit.resource"), getattr(r, "audit.reason", None)) for r in denied] == [
        ("can_delete", obj, reason) for reason in denials
    ]
    governed.act_as("alice")
    for made in ("shown", "hidden"):
        _properties(governed.client, made)
    assert governed.store.tuples() == held, f"the drop changed who holds what: {governed.store.tuples() ^ held}"
    assert control.events == [], "a drop that dropped nothing was announced"


def test_a_skipped_drop_resent_under_its_key_leaves_the_namespace_made_since(governed: GovernedCatalog) -> None:
    """The first answer is the one the key keeps, so the resend is no drop of a namespace bob made in between."""
    _create_top_level(governed.client, "shown")
    shown = f"namespace:{_properties(governed.client, 'shown')[UUID_PROPERTY]}"
    governed.store.write((governed.person("bob"), "reader", shown))
    governed.act_as("bob")
    keyed = {"Idempotency-Key": str(uuid4())}
    first = governed.client.post(f"/v1/namespace/{WAREHOUSE}$late/drop", json={"mode": "Skip"}, headers=keyed)
    assert first.status_code == 200, first.text
    governed.store.write((governed.person("bob"), "writer", WAREHOUSE_OBJECT))
    _create_top_level(governed.client, "late")

    resent = governed.client.post(f"/v1/namespace/{WAREHOUSE}$late/drop", json={"mode": "Skip"}, headers=keyed)

    assert (resent.status_code, resent.json()) == (200, first.json()), resent.text
    _properties(governed.client, "late")


def _properties(client: TestClient, namespace: str) -> dict[str, str]:
    """The properties of `namespace` in the warehouse."""
    described = client.post(f"/v1/namespace/{WAREHOUSE}${namespace}/describe", json={})
    assert described.status_code == 200, described.text
    return described.json().get("properties") or {}


def test_overwrite_replaces_an_empty_namespace_with_fresh_ownership_and_a_new_uuid(governed: GovernedCatalog, catalog_database: PostgresDatabase) -> None:
    """The old namespace's owner, grants and policy end with it. Whoever overwrote it owns the new one, in the same
    warehouse."""
    _create_top_level(governed.client, "ghost")
    assert governed.client.post(f"/management/v1/namespace/{WAREHOUSE}$ghost/policy/set", json={"retention_days": 7}).status_code == 200
    replaced = _properties(governed.client, "ghost")[UUID_PROPERTY]
    old = f"namespace:{replaced}"
    governed.store.write(
        (governed.person("carol"), "reader", old), (governed.person("bob"), "owner", old), (governed.person("bob"), "writer", WAREHOUSE_OBJECT)
    )
    edges = {t for t in _naming(governed, old) if t[1] in ("parent", "child")}
    assert edges, "the create seeded no edge to the warehouse"
    governed.act_as("bob")
    # The app module reads its settings at import, so it is imported after the fixture has set the environment.
    from catalog.api.dependencies import get_control_emitter
    from catalog.main import app

    control = ControlEmitterDouble()
    app.dependency_overrides[get_control_emitter] = lambda: control

    resp = governed.client.post(f"/v1/namespace/{WAREHOUSE}$ghost/create", json={"mode": "Overwrite", "properties": {"team": "b"}})

    assert resp.status_code == 200, resp.text
    properties = _properties(governed.client, "ghost")
    assert properties.get(UUID_PROPERTY) not in (None, replaced), f"the replacement answers the replaced namespace's uuid: {properties}"
    assert {key: value for key, value in properties.items() if key != UUID_PROPERTY} == {"team": "b"}
    new = f"namespace:{properties[UUID_PROPERTY]}"
    assert [(event.action, event.object_id) for event in control.events] == [("namespace_dropped", old), ("namespace_created", new)]
    assert _naming(governed, old) == set(), "a grant on the replaced namespace survived it"
    policy = governed.client.post(f"/management/v1/namespace/{WAREHOUSE}$ghost/policy/describe")
    assert (policy.status_code, policy.json()) == (200, {"kind": "namespace", "id": f"{WAREHOUSE}$ghost", "uuid": properties[UUID_PROPERTY], "set": False})
    assert _naming(governed, new) == {(governed.person("bob"), "owner", new), *{tuple(new if part == old else part for part in edge) for edge in edges}}
    assert seeding.read_policy(catalog_database.url, "namespace", replaced) is None


@pytest.mark.parametrize(("mode", "status"), [pytest.param("ExistOk", 200, id="exist-ok-keeps-it"), pytest.param("Create", 409, id="create-conflicts")])
def test_a_create_over_a_standing_namespace_keeps_it_and_grants_its_caller_nothing(governed: GovernedCatalog, mode: str, status: int) -> None:
    """bob asks for a namespace alice already has. It keeps its own properties, and bob gains nothing on it."""
    _create_top_level(governed.client, "kept")
    standing = _properties(governed.client, "kept")
    governed.store.write((governed.person("bob"), "writer", WAREHOUSE_OBJECT))
    held = governed.store.tuples()
    governed.act_as("bob")

    resp = governed.client.post(f"/v1/namespace/{WAREHOUSE}$kept/create", json={"mode": mode, "properties": {"asked": "by bob"}})

    assert resp.status_code == status, resp.text
    assert _properties(governed.client, "kept") == standing
    if status == 200:
        assert resp.json()["properties"] == standing, "a kept namespace is answered as it stands, not as it was asked for"
    assert governed.store.tuples() == held, f"the create changed who holds what: {governed.store.tuples() ^ held}"


def test_overwrite_by_a_caller_who_may_not_delete_the_namespace_is_refused(governed: GovernedCatalog) -> None:
    """Overwrite drops the namespace first, so it needs the right to delete it. bob may create in the warehouse and does
    not own alice's namespace."""
    _create_top_level(governed.client, "kept")
    kept = _properties(governed.client, "kept")[UUID_PROPERTY]
    governed.store.write((governed.person("bob"), "writer", WAREHOUSE_OBJECT))
    held = governed.store.tuples()
    governed.act_as("bob")

    resp = governed.client.post(f"/v1/namespace/{WAREHOUSE}$kept/create", json={"mode": "Overwrite"})

    assert (resp.status_code, resp.json()["code"]) == (403, 15), resp.text
    governed.act_as("alice")
    assert _properties(governed.client, "kept")[UUID_PROPERTY] == kept, "a refused overwrite replaced the namespace"
    assert governed.store.tuples() == held, "a refused overwrite changed a grant"


def test_overwrite_refuses_a_namespace_that_holds_anything(governed: GovernedCatalog) -> None:
    """The refusal, NamespaceNotEmpty, names the child."""
    _create_top_level(governed.client, "full")
    assert governed.client.post(f"/v1/namespace/{WAREHOUSE}$full$inner/create", json={}).status_code == 200
    held = governed.store.tuples()

    resp = governed.client.post(f"/v1/namespace/{WAREHOUSE}$full/create", json={"mode": "Overwrite"})

    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == 3
    assert "inner" in body["detail"]
    assert governed.client.post(f"/v1/namespace/{WAREHOUSE}$full$inner/exists", json={}).status_code == 200
    assert governed.store.tuples() == held, "a refused overwrite revoked grants"
