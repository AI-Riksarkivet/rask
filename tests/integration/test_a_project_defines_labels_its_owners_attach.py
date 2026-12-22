"""A project's admin defines its labels, the owner of a table or namespace attaches them, and members search by them.

alice administers the project and owns everything in it, bob is a member who owns one table, and carol is a member who
reads another.
"""

from collections.abc import Mapping
from datetime import datetime
from functools import partial

import anyio.to_thread
import httpx2
import psycopg
import pytest
from fastapi.testclient import TestClient
from lance_namespace import DescribeTableRequest, LanceNamespace, ServiceUnavailableError

from catalog.api.authz import hierarchy
from catalog.api.authz.objects import GovernedObject
from catalog.api.dependencies import get_control_emitter
from catalog.core.config import get_settings
from catalog.services import object_uuids
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.governed import fga_ids
from lakehouse.records.warehouse_records import WarehouseRecord
from tests import seeding, served_warehouses
from tests.app_state import app_of
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import ROWS, GovernedCatalog
from tests.postgres_server import PostgresDatabase


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
WAREHOUSE = "acme-bucket"
PROJECT = "acme"
SALES = f"{WAREHOUSE}$sales"
ORDERS = f"{SALES}$orders"
REFUNDS = f"{SALES}$refunds"
HR = f"{WAREHOUSE}$hr"


@pytest.fixture
def warehouse(governed_catalog: GovernedCatalog, monkeypatch: pytest.MonkeyPatch) -> WarehouseRecord:
    """Warehouse `WAREHOUSE` of project `PROJECT`, which keeps what is dropped for a week."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    get_settings.cache_clear()
    return governed_catalog.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})


@pytest.fixture
def estate(governed_catalog: GovernedCatalog, warehouse: WarehouseRecord, catalog_database: PostgresDatabase) -> GovernedCatalog:
    """Project `acme` with namespace `sales`, which holds `orders` and `refunds`.

    alice administers the project and owns everything in it. bob owns `orders` and carol reads `refunds`; both are
    members.
    """
    catalog, client = governed_catalog, governed_catalog.client
    project = f"project:{PROJECT}"
    catalog.store.write(
        (project, "project", f"warehouse:{WAREHOUSE}"),
        (catalog.person("alice"), "admin", project),
        (catalog.person("alice"), "writer", f"warehouse:{WAREHOUSE}"),
    )
    catalog.act_as("alice")
    assert client.post(f"/v1/namespace/{SALES}/create", json={}).status_code == 200
    for table in (ORDERS, REFUNDS):
        assert client.post(f"/v1/table/{table}/create?mode=create", content=ROWS, headers=ARROW).status_code == 200
    orders, refunds = _table_object(warehouse, ORDERS, catalog_database.url), _table_object(warehouse, REFUNDS, catalog_database.url)
    catalog.store.write(
        (catalog.person("bob"), "owner", orders),
        (catalog.person("bob"), "member", project),
        (catalog.person("carol"), "reader", refunds),
        (catalog.person("carol"), "member", project),
    )
    return catalog


def _table_object(warehouse: WarehouseRecord, name: str, database_url: str) -> str:
    """The OpenFGA object of the table `name`, which its uuid names."""
    ns = served_warehouses.catalog_of(get_settings(), warehouse)
    location = ns.describe_table(DescribeTableRequest(id=name.split("$"))).location
    held = seeding.table_at(database_url, str(location))
    assert held is not None, f"no row holds table {name}"
    return fga_ids.table_object(held.uuid)


def _define(client: TestClient, body: Mapping[str, object]) -> httpx2.Response:
    return client.post(f"/management/v1/projects/{PROJECT}/labels/define", json=body)


def _set(client: TestClient, kind: str, name: str, label: str, value: str | None = None) -> httpx2.Response:
    return client.post(f"/management/v1/{kind}/{name}/labels/set", json={"name": label, "value": value})


def _code(resp: httpx2.Response) -> tuple[int, int]:
    assert resp.headers["content-type"] == "application/problem+json", resp.text
    return resp.status_code, resp.json()["code"]


DOMAIN = {"name": "domain", "scope": ["table"], "kind": "enumerated", "allowed_values": ["finance", "ops"]}
PII = {"name": "pii", "scope": ["namespace", "table"], "kind": "marker"}
NOTE = {"name": "note", "scope": ["table"], "kind": "free_text"}
#: Text that shows as something other than what was written: a newline, a right-to-left override, an `e` with a
#: combining accent, which NFC writes as one character, and a zero-width space.
UNSHOWABLE = ["ops\nfinance", "ops\u202eecnanif", "cafe\u0301", "ops\u200bfinance"]
#: Every label an object carries, with who set it and when.
_SET_LABELS = "SELECT definition, value, set_by, set_at FROM rask.labels ORDER BY definition"


def test_only_the_projects_admin_defines_a_label_and_a_definition_only_grows(estate: GovernedCatalog) -> None:
    """A later definition may add a value or a kind of object and take none away. Defining a label again unchanged
    announces nothing, so a pipeline may do it on every run. Somebody outside the project is told it does not exist."""
    client = estate.client
    estate.act_as("bob")
    assert _code(_define(client, DOMAIN)) == (403, 15)

    estate.act_as("alice")
    announced = ControlEmitterDouble()
    app_of(client).dependency_overrides[get_control_emitter] = lambda: announced
    defined = _define(client, DOMAIN)
    assert defined.status_code == 200, defined.text
    assert _define(client, DOMAIN).json() == defined.json()
    assert [event.action for event in announced.events] == ["label_defined"]
    grown = _define(client, {**DOMAIN, "scope": ["namespace", "table"], "allowed_values": ["finance", "ops", "hr"]})
    assert (grown.json()["uuid"], grown.json()["scope"], grown.json()["allowed_values"]) == (
        defined.json()["uuid"],
        ["namespace", "table"],
        ["finance", "ops", "hr"],
    )
    assert _code(_define(client, {**DOMAIN, "allowed_values": ["finance"]})) == (400, 13)
    assert _code(_define(client, {**DOMAIN, "scope": ["table"], "allowed_values": ["finance", "ops", "hr"]})) == (400, 13)
    assert _code(_define(client, {**DOMAIN, "kind": "free_text", "allowed_values": None})) == (400, 13)
    for name in ("rask.tier", "rask\n", "pii\n"):
        assert _code(_define(client, {**PII, "name": name})) == (400, 13), repr(name)
    standing = {**DOMAIN, "scope": ["namespace", "table"], "allowed_values": ["finance", "ops", "hr"]}
    for text in UNSHOWABLE:
        assert _code(_define(client, {**standing, "description": text})) == (400, 13), text
        assert _code(_define(client, {**standing, "allowed_values": ["finance", "ops", "hr", text]})) == (400, 13), text
    assert _define(client, {**standing, "description": "the business domain"}).status_code == 200
    # A definition has a size limit, since every describe of a labelled object answers all of the project's.
    regions = {**DOMAIN, "name": "region", "description": "d" * 1024, "allowed_values": [f"r{n}" for n in range(1000)]}
    assert _define(client, regions).status_code == 200
    assert _code(_define(client, {**regions, "description": "d" * 1025})) == (400, 13)
    assert _code(_define(client, {**regions, "allowed_values": [f"r{n}" for n in range(1001)]})) == (400, 13)

    estate.act_as("carol")
    assert [d["name"] for d in client.get(f"/management/v1/projects/{PROJECT}/labels").json()] == ["domain", "region"]
    estate.act_as("dave")
    missing = client.get(f"/management/v1/projects/{PROJECT}/labels")
    assert (_code(missing), missing.json()["title"]) == ((404, 1), "ProjectNotFoundError")


def test_an_owner_attaches_a_label_the_project_defines_with_a_value_it_allows(
    estate: GovernedCatalog, warehouse: WarehouseRecord, catalog_database: PostgresDatabase
) -> None:
    """bob labels `orders`, which bob owns, and not `refunds`. A renamed table keeps its labels, and so does a table whose
    label is renamed. `tier` is another project's."""
    client = estate.client
    estate.serve_warehouse({"id": "beta-bucket", "project": "beta"})
    estate.store.write((estate.person("alice"), "admin", "project:beta"))
    estate.act_as("alice")
    elsewhere = client.post("/management/v1/projects/beta/labels/define", json={**DOMAIN, "name": "tier", "allowed_values": ["cleaned"]})
    assert elsewhere.status_code == 200, elsewhere.text
    assert _define(client, DOMAIN).status_code == 200
    assert _define(client, PII).status_code == 200
    assert _define(client, NOTE).status_code == 200

    estate.act_as("bob")
    assert _set(client, "table", ORDERS, "domain", "ops").status_code == 200
    attached = _set(client, "table", ORDERS, "domain", "finance")
    assert (attached.status_code, attached.json()["labels"]) == (200, {"domain": "finance"}), attached.text
    assert _code(_set(client, "table", ORDERS, "domain", "legal")) == (400, 13)
    assert _code(_set(client, "table", ORDERS, "tier", "cleaned")) == (400, 13)
    assert _code(_set(client, "table", ORDERS, "pii", "yes")) == (400, 13)
    for text in UNSHOWABLE:
        assert _code(_set(client, "table", ORDERS, "note", text)) == (400, 13), text
    # bob sees the namespace and not this table in it.
    assert _code(_set(client, "table", REFUNDS, "pii")) == (404, 4)
    assert _set(client, "table", ORDERS, "pii").json()["labels"] == {"domain": "finance", "pii": None}

    # alice sets the labels to the values they have, one of them no value, which writes nothing and announces nothing.
    announced = ControlEmitterDouble()
    app_of(client).dependency_overrides[get_control_emitter] = lambda: announced
    estate.act_as("alice")
    with psycopg.connect(catalog_database.url) as reader:
        stood = reader.execute(_SET_LABELS).fetchall()
        assert [_set(client, "table", ORDERS, *label).status_code for label in (("domain", "finance"), ("pii", None))] == [200, 200]
        assert (announced.events, reader.execute(_SET_LABELS).fetchall()) == ([], stood)

    renamed = client.post(f"/v1/table/{ORDERS}/rename", json={"new_table_name": "ledger", "new_namespace_id": [WAREHOUSE, "sales"]})
    assert renamed.status_code == 200, renamed.text
    described = client.post(f"/management/v1/table/{SALES}$ledger/labels/describe", json={}).json()
    assert described["labels"] == {"domain": "finance", "pii": None}
    # bob set both. Each says when, as its row holds it.
    shown = client.get(f"/management/v1/projects/{PROJECT}/labels/objects", params={"label": "pii"}).json()["objects"]
    set_at = {str(definition): at for definition, _, _, at in stood}
    for attachments in (described["attachments"], shown[0]["attachments"]):
        assert {name: (by.get("set_by"), datetime.fromisoformat(by["set_at"])) for name, by in attachments.items()} == {
            d["name"]: (estate.person("bob"), set_at[d["uuid"]]) for d in described["available"] if d["uuid"] in set_at
        }

    # A renamed label stays on the table. bob may not rename one.
    renaming = {**PII, "name": "personal", "renamed_from": "pii"}
    estate.act_as("bob")
    assert _code(_define(client, renaming)) == (403, 15)
    estate.act_as("alice")
    assert _code(_define(client, {**renaming, "name": "note"})) == (409, 2)
    assert _code(_define(client, {**renaming, "scope": ["table"]})) == (400, 13)
    assert _code(_define(client, {**renaming, "renamed_from": "absent"})) == (404, 1)
    assert _define(client, renaming).json()["name"] == "personal"
    assert [(event.action, event.extra) for event in announced.events if event.object_type == "label"] == [
        ("label_defined", {"project": PROJECT, "name": "personal", "renamed_from": "pii"})
    ]
    assert client.post(f"/management/v1/table/{SALES}$ledger/labels/describe", json={}).json()["labels"] == {"domain": "finance", "personal": None}
    # The old name is free again, and what is defined under it is another label.
    assert _define(client, PII).status_code == 200
    # An owner outside the project sees, on its own object, which labels it may attach.
    estate.store.write((estate.person("erin"), "owner", _table_object(warehouse, f"{SALES}$ledger", catalog_database.url)))
    estate.act_as("erin")
    offered = client.post(f"/management/v1/table/{SALES}$ledger/labels/describe", json={}).json()["available"]
    assert sorted(d["name"] for d in offered) == ["domain", "note", "personal", "pii"]


def test_a_member_finds_the_objects_carrying_a_label_among_those_it_may_see(
    estate: GovernedCatalog, warehouse: WarehouseRecord, catalog_database: PostgresDatabase
) -> None:
    """alice labels both tables and the namespace `pii` and is listed all three. carol reads only `refunds`, and is listed
    that table and the namespace that holds it. Another project's labels are never shown."""
    client = estate.client
    estate.act_as("alice")
    assert _define(client, DOMAIN).status_code == 200
    assert _define(client, PII).status_code == 200
    for kind, name in (("table", ORDERS), ("table", REFUNDS), ("namespace", SALES)):
        assert _set(client, kind, name, "pii").status_code == 200
    assert _set(client, "table", ORDERS, "domain", "ops").status_code == 200
    assert client.post(f"/v1/namespace/{HR}/create", json={}).status_code == 200
    hr = client.post(f"/management/v1/namespace/{HR}/labels/describe", json={}).json()["uuid"]
    seeding.put_project(catalog_database.url, {"id": "other"})
    orders_uuid = _table_object(warehouse, ORDERS, catalog_database.url).removeprefix("table:")
    for held, kind, name in ((hr, "namespace", HR), (orders_uuid, "table", ORDERS)):
        seeding.put_label(catalog_database.url, held, project="other", name="secret", kind=kind, object_name=name)

    def listed(user: str, query: str = "") -> list[tuple[str, str]]:
        estate.act_as(user)
        resp = client.get(f"/management/v1/projects/{PROJECT}/labels/objects{query}")
        assert resp.status_code == 200, resp.text
        return sorted((o["kind"], o["id"]) for o in resp.json()["objects"])

    assert listed("carol") == [("namespace", SALES), ("table", REFUNDS)]
    assert listed("alice") == [("namespace", SALES), ("table", ORDERS), ("table", REFUNDS)]
    assert listed("alice", "?label=domain") == [("table", ORDERS)]
    shown = client.get(f"/management/v1/projects/{PROJECT}/labels/objects", params={"label": "domain"}).json()["objects"]
    assert [o["labels"] for o in shown] == [{"domain": "ops", "pii": None}]
    paged, token = [], None
    for _ in range(4):
        page = client.get(f"/management/v1/projects/{PROJECT}/labels/objects", params={"limit": 1, **({"page_token": token} if token else {})}).json()
        paged += [(o["kind"], o["id"]) for o in page["objects"]]
        if (token := page.get("page_token")) is None:
            break
    assert sorted(paged) == listed("alice")
    assert len(paged) == 3
    assert _code(client.get(f"/management/v1/projects/{PROJECT}/labels/objects", params={"page_token": "table:not-a-uuid"})) == (400, 13)

    # A table in the trash is listed to nobody.
    estate.act_as("alice")
    assert client.post(f"/v1/table/{REFUNDS}/drop", json={}).status_code == 200
    # Its grants are kept for an undrop, so carol still sees the namespace through hers.
    assert listed("carol") == [("namespace", SALES)]
    assert listed("alice") == [("namespace", SALES), ("table", ORDERS)]

    orders = _table_object(warehouse, ORDERS, catalog_database.url).removeprefix("table:")
    assert {name for held, name, _ in seeding.labels(catalog_database.url) if held == orders} == {"domain", "pii", "secret"}
    assert client.post(f"/v1/table/{ORDERS}/deregister", json={}).status_code == 200
    assert [held for held, _, _ in seeding.labels(catalog_database.url) if held == orders] == []
    assert listed("alice") == [("namespace", SALES)]


def test_a_label_is_deleted_once_no_standing_object_carries_it_and_never_comes_back(estate: GovernedCatalog, catalog_database: PostgresDatabase) -> None:
    """The refusal names the table that carries it. A table in the trash does not count, and restored after the label is
    deleted and defined again it has no label."""
    client = estate.client
    estate.act_as("alice")
    assert _define(client, PII).status_code == 200
    assert _set(client, "table", REFUNDS, "pii").status_code == 200
    estate.act_as("bob")
    assert _set(client, "table", ORDERS, "pii").status_code == 200
    assert _code(client.post(f"/management/v1/projects/{PROJECT}/labels/pii/delete")) == (403, 15)

    estate.act_as("alice")
    renamed = client.post(f"/v1/table/{ORDERS}/rename", json={"new_table_name": "ledger", "new_namespace_id": [WAREHOUSE, "sales"]})
    assert renamed.status_code == 200, renamed.text
    assert client.post(f"/v1/table/{REFUNDS}/drop", json={}).status_code == 200
    refused = client.post(f"/management/v1/projects/{PROJECT}/labels/pii/delete")
    assert _code(refused) == (409, 3)
    assert refused.json()["detail"] == f"label 'pii' is attached to 1 object(s) ({SALES}$ledger); remove it from each first"

    estate.act_as("bob")
    removed = client.post(f"/management/v1/table/{SALES}$ledger/labels/remove", json={"name": "pii"})
    assert removed.json()["labels"] == {}
    estate.act_as("alice")
    assert [name for _, name, _ in seeding.labels(catalog_database.url)] == ["pii"]
    assert client.post(f"/management/v1/projects/{PROJECT}/labels/pii/delete").status_code == 200
    assert seeding.labels(catalog_database.url) == []
    assert client.get(f"/management/v1/projects/{PROJECT}/labels").json() == []

    assert _define(client, PII).status_code == 200
    assert client.post(f"/management/v1/table/{REFUNDS}/undrop", json={}).status_code == 200
    assert client.post(f"/management/v1/table/{REFUNDS}/labels/describe", json={}).json()["labels"] == {}


@pytest.mark.parametrize(
    ("moves", "status", "kept"),
    [
        pytest.param([("/v1/namespace", "drop", {})], 409, [], id="ended"),
        pytest.param([("/v1/namespace", "drop", {"behavior": "Cascade"})], 200, ["pii"], id="trashed"),
        pytest.param([("/v1/namespace", "drop", {"behavior": "Cascade"}), ("/management/v1/namespace", "undrop", {})], 200, ["pii"], id="restored"),
    ],
)
def test_a_label_set_as_its_namespace_is_dropped_lands_only_while_the_namespace_has_its_row(  # noqa: PLR0913 — the case and its fixtures
    estate: GovernedCatalog,
    catalog_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    moves: list[tuple[str, str, dict[str, str]]],
    status: int,
    kept: list[str],
) -> None:
    """`moves` happen after the attach has read its namespace's name and before it writes. A namespace that ended keeps
    nothing. One in the trash keeps its label for an undrop."""
    client = estate.client
    estate.act_as("alice")
    assert _define(client, PII).status_code == 200
    assert client.post(f"/v1/namespace/{HR}/create", json={}).status_code == 200
    hr = client.post(f"/management/v1/namespace/{HR}/labels/describe", json={}).json()["uuid"]
    checked = hierarchy.require_namespace_as_identified
    moved: list[int] = []

    def unanswered(*_: object) -> None:
        raise ServiceUnavailableError("the store did not answer")

    async def checked_then_moved(ns: LanceNamespace, namespace: GovernedObject) -> None:
        await checked(ns, namespace)
        # The drop asks the same check.
        monkeypatch.setattr(hierarchy, "require_namespace_as_identified", checked)
        for mount, action, body in moves:
            moved.append((await anyio.to_thread.run_sync(partial(client.post, f"{mount}/{HR}/{action}", json=body))).status_code)
        monkeypatch.setattr(object_uuids, "resolve_namespace_uuid", unanswered)

    monkeypatch.setattr(hierarchy, "require_namespace_as_identified", checked_then_moved)
    answered = _set(client, "namespace", HR, "pii")

    assert moved == [200] * len(moves)
    assert [name for held, name, _ in seeding.labels(catalog_database.url) if held == hr] == kept
    assert (seeding.object_row(catalog_database.url, hr) is not None) == bool(kept)
    assert answered.status_code == status, answered.text
