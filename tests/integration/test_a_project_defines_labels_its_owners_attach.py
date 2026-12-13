"""A project defines its labels; an object's owner attaches them; a member finds the objects by them (ADR 0211).

Against the catalog as deployed over real pylance, a loopback Dex signing callers in and a real OpenFGA deciding on a store
of the test's own, in a registered warehouse of project ``acme``. Who may act IS the claim here, so each caller holds
only the rungs named: alice administers the project and owns everything in it, bob owns one table and is a member,
carol is a member who reads one table.
"""

from collections.abc import Mapping
from functools import partial
from typing import Any
from uuid import uuid4

import anyio.to_thread
import httpx2
import pytest
from fastapi.testclient import TestClient
from lance_namespace import DescribeTableRequest

from catalog.api.dependencies import get_control_emitter
from catalog.api.v1.endpoints import labels as label_doors
from catalog.core.config import get_settings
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
    """Warehouse ``WAREHOUSE`` of project ``PROJECT`` on its bucket, as its create door provisions one, drops under it
    kept a week."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    get_settings.cache_clear()
    return governed_catalog.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})


@pytest.fixture
def estate(governed_catalog: GovernedCatalog, warehouse: WarehouseRecord, catalog_database: PostgresDatabase) -> GovernedCatalog:
    """Project ``acme`` with ``warehouse``, namespace ``sales`` holding ``orders`` and ``refunds``.

    alice administers the project and owns everything in it, as the doors that made it seed her; bob owns ``orders``
    alone and is a member; carol is a member reading ``refunds`` alone. The warehouse's project edge is written as its
    create door writes it.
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
    """The FGA object the catalog governs the table ``name`` as, read where the catalog keeps its uuid: the row holding
    the location ``name`` resolves to (ADR 0173 §8)."""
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
#: Text no reader can be shown as written: a newline (a control character), a right-to-left override, and an `e` with
#: a combining acute accent, which Unicode NFC writes as one character.
UNSHOWABLE = ["ops\nfinance", "ops\u202eecnanif", "cafe\u0301"]


def test_only_the_projects_admin_defines_a_label_and_a_definition_only_grows(estate: GovernedCatalog) -> None:
    """bob, a member, is refused PermissionDenied (15); alice defines ``domain``, and applying it again as it stands
    announces nothing, as a producer declaring its labels on every reconcile does. Evolving it may add a value and a kind
    of object, never drop one or change its kind, and no description or allowed value holds text a reader cannot be
    shown as written (13); every member reads the definitions, and an outsider is answered the missing project's 404,
    code 1 (``ProjectNotFoundError``)."""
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
    assert _code(_define(client, {**PII, "name": "rask.tier"})) == (400, 13)
    standing = {**DOMAIN, "scope": ["namespace", "table"], "allowed_values": ["finance", "ops", "hr"]}
    for text in UNSHOWABLE:
        assert _code(_define(client, {**standing, "description": text})) == (400, 13), text
        assert _code(_define(client, {**standing, "allowed_values": ["finance", "ops", "hr", text]})) == (400, 13), text
    assert _define(client, {**standing, "description": "the business domain"}).status_code == 200

    estate.act_as("carol")
    assert [d["name"] for d in client.get(f"/management/v1/projects/{PROJECT}/labels").json()] == ["domain"]
    estate.act_as("dave")
    missing = client.get(f"/management/v1/projects/{PROJECT}/labels")
    assert (_code(missing), missing.json()["title"]) == ((404, 1), "ProjectNotFoundError")


def test_an_owner_attaches_a_label_the_project_defines_with_a_value_it_allows(
    estate: GovernedCatalog, warehouse: WarehouseRecord, catalog_database: PostgresDatabase
) -> None:
    """bob owns ``orders``: he attaches ``domain=finance``, is refused a value the label does not allow, a label the
    project does not define, a marker with a value and a free-text value no reader can be shown as written (13), and
    ``refunds``, which he does not own (15). A rename keeps the labels, since they are kept under the table's uuid."""
    client = estate.client
    estate.act_as("alice")
    assert _define(client, DOMAIN).status_code == 200
    assert _define(client, PII).status_code == 200
    assert _define(client, NOTE).status_code == 200

    estate.act_as("bob")
    attached = _set(client, "table", ORDERS, "domain", "finance")
    assert (attached.status_code, attached.json()["labels"]) == (200, {"domain": "finance"}), attached.text
    assert _code(_set(client, "table", ORDERS, "domain", "legal")) == (400, 13)
    assert _code(_set(client, "table", ORDERS, "tier", "cleaned")) == (400, 13)
    assert _code(_set(client, "table", ORDERS, "pii", "yes")) == (400, 13)
    for text in UNSHOWABLE:
        assert _code(_set(client, "table", ORDERS, "note", text)) == (400, 13), text
    assert _code(_set(client, "table", REFUNDS, "pii")) == (403, 15)
    assert _set(client, "table", ORDERS, "pii").json()["labels"] == {"domain": "finance", "pii": None}

    estate.act_as("alice")
    renamed = client.post(f"/v1/table/{ORDERS}/rename", json={"new_table_name": "ledger", "new_namespace_id": [WAREHOUSE, "sales"]})
    assert renamed.status_code == 200, renamed.text
    described = client.post(f"/management/v1/table/{SALES}$ledger/labels/describe", json={})
    assert described.json()["labels"] == {"domain": "finance", "pii": None}
    # An owner who is no member of the project still reads what it may attach, on the object it reads.
    estate.store.write((estate.person("erin"), "owner", _table_object(warehouse, f"{SALES}$ledger", catalog_database.url)))
    estate.act_as("erin")
    offered = client.post(f"/management/v1/table/{SALES}$ledger/labels/describe", json={}).json()["available"]
    assert sorted(d["name"] for d in offered) == ["domain", "note", "pii"]


def test_a_member_finds_the_objects_carrying_a_label_among_those_it_may_see(
    estate: GovernedCatalog, warehouse: WarehouseRecord, catalog_database: PostgresDatabase
) -> None:
    """alice labels both tables and the namespace ``pii``. carol, who reads only ``refunds``, is listed it and the namespace
    her grant on it lets her see (`model.fga`: `can_get_metadata from child`), never ``orders``; alice is listed all three,
    one a page by the key the last page served, and filtering by ``domain`` narrows to the table carrying it. The listing
    reads only the project's rows: a label another project defines, on ``orders`` and on a namespace alice owns that
    carries no label of ``acme``, is neither listed nor shown. A table dropped to the trash leaves the list, and a
    table's end deletes its labels with its row."""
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

    # A table in the trash is addressed by nobody, so it is listed to nobody.
    estate.act_as("alice")
    assert client.post(f"/v1/table/{REFUNDS}/drop", json={}).status_code == 200
    # The table's grants are kept in the trash for its undrop, so carol still sees the namespace her grant on it lights.
    assert listed("carol") == [("namespace", SALES)]
    assert listed("alice") == [("namespace", SALES), ("table", ORDERS)]

    orders = _table_object(warehouse, ORDERS, catalog_database.url).removeprefix("table:")
    assert {name for held, name, _ in seeding.labels(catalog_database.url) if held == orders} == {"domain", "pii", "secret"}
    assert client.post(f"/v1/table/{ORDERS}/deregister", json={}).status_code == 200
    assert [held for held, _, _ in seeding.labels(catalog_database.url) if held == orders] == []
    assert listed("alice") == [("namespace", SALES)]


def test_a_label_is_deleted_once_no_standing_object_carries_it_and_never_comes_back(estate: GovernedCatalog, catalog_database: PostgresDatabase) -> None:
    """Deleting ``pii`` while a table carries it is refused NamespaceNotEmpty (409, 3) naming the table as it is named
    now, and a member is refused the delete (15). A table in the trash does not hold the definition: once the standing
    table's label is removed the delete lands and deletes the label the trashed table kept, so that table, restored after
    ``pii`` is defined again, shows no label. Nor does a namespace its name no longer holds, which an attach that stopped
    left the label on: nobody can address it to remove it."""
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
    # An attach that stopped before it could take back its label leaves it on a namespace no name holds.
    gone = str(uuid4())
    seeding.put_label(catalog_database.url, gone, project=PROJECT, name="pii", kind="namespace", object_name=f"{WAREHOUSE}$gone")
    assert [name for _, name, _ in seeding.labels(catalog_database.url)] == ["pii", "pii"]
    assert client.post(f"/management/v1/projects/{PROJECT}/labels/pii/delete").status_code == 200
    assert seeding.object_row(catalog_database.url, gone) is None
    assert seeding.labels(catalog_database.url) == []
    assert client.get(f"/management/v1/projects/{PROJECT}/labels").json() == []

    assert _define(client, PII).status_code == 200
    assert client.post(f"/management/v1/table/{REFUNDS}/undrop", json={}).status_code == 200
    assert client.post(f"/management/v1/table/{REFUNDS}/labels/describe", json={}).json()["labels"] == {}


def test_a_label_attached_as_its_namespace_ended_is_taken_back_and_a_tables_is_kept(
    estate: GovernedCatalog, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name read after an attach's write no longer holds its object, as when a drop lands between the door's resolve
    and its write (staged by answering that read with no object). A namespace's attach then answers 404 (1) and leaves
    neither its label nor the row it wrote, unless a drop marked the namespace meanwhile: it is then in the trash, where
    it keeps its labels for an undrop. A namespace dropped and undropped between the write and the read carries the
    label its undrop restored, so the attach answers it set. A table's row was held for the write and a rename or a drop
    to the trash keeps it, so a table's label is set and the value it carried replaced, never taken back."""
    client = estate.client
    estate.act_as("alice")
    assert _define(client, DOMAIN).status_code == 200
    assert _define(client, PII).status_code == 200
    assert _set(client, "table", ORDERS, "domain", "finance").status_code == 200
    sales = client.post(f"/management/v1/namespace/{SALES}/labels/describe", json={}).json()["uuid"]
    assert client.post(f"/v1/namespace/{HR}/create", json={}).status_code == 200
    hr = client.post(f"/management/v1/namespace/{HR}/labels/describe", json={}).json()["uuid"]
    restored = f"{WAREHOUSE}$restored"
    assert client.post(f"/v1/namespace/{restored}/create", json={}).status_code == 200
    real = label_doors._uuid_now
    moved: list[int] = []

    async def dropped_and_undropped_first(*args: Any, **kwargs: Any) -> str | None:  # noqa: ANN401 — the read's own arguments
        if moved:
            return await real(*args, **kwargs)
        for path, body in ((f"/v1/namespace/{restored}/drop", {"behavior": "Cascade"}), (f"/management/v1/namespace/{restored}/undrop", {})):
            moved.append((await anyio.to_thread.run_sync(partial(client.post, path, json=body))).status_code)
        return None

    monkeypatch.setattr(label_doors, "_uuid_now", dropped_and_undropped_first)
    kept = _set(client, "namespace", restored, "pii")
    assert (moved, kept.status_code, kept.json().get("labels")) == ([200, 200], 200, {"pii": None}), kept.text
    seeding.put_trash(catalog_database.url, hr, name=HR, kind="namespace")

    async def name_holds_nothing(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(label_doors, "_uuid_now", name_holds_nothing)
    assert _code(_set(client, "namespace", SALES, "pii")) == (404, 1)
    assert [held for held, _, _ in seeding.labels(catalog_database.url) if held == sales] == []
    assert seeding.object_row(catalog_database.url, sales) is None
    assert _code(_set(client, "namespace", HR, "pii")) == (404, 1)
    assert [(held, name) for held, name, _ in seeding.labels(catalog_database.url) if held == hr] == [(hr, "pii")]
    relabelled = _set(client, "table", ORDERS, "domain", "ops")
    assert relabelled.status_code == 200, relabelled.text
    assert relabelled.json()["labels"] == {"domain": "ops"}
