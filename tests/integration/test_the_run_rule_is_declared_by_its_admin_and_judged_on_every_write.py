"""A project's admin can require that every write under a namespace names the run it came from (`rask.requires_run`)."""

import json
import logging
from typing import Final

import httpx2
import pytest
from fastapi.testclient import TestClient

from catalog.core.config import get_settings
from catalog.services import object_uuids
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AUDIT_LOGGER
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.warehouse_records import WarehouseRecord
from tests import served_warehouses
from tests.governed_catalog import ROWS, GovernedCatalog


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
WAREHOUSE = "acme-bucket"
PROJECT = "acme"
SALES = f"{WAREHOUSE}$sales"
LEDGER = f"{WAREHOUSE}$ledger"


@pytest.fixture
def warehouse(governed_catalog: GovernedCatalog, monkeypatch: pytest.MonkeyPatch) -> WarehouseRecord:
    """Warehouse `WAREHOUSE` of project `PROJECT`, where a drop can be undone for a week."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    get_settings.cache_clear()
    return governed_catalog.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})


@pytest.fixture
def grants(governed_catalog: GovernedCatalog, warehouse: WarehouseRecord) -> GovernedCatalog:
    """Alice administers the project. Bob may only create namespaces in its warehouse."""
    del warehouse
    catalog = governed_catalog
    catalog.store.write(
        (f"project:{PROJECT}", "project", f"warehouse:{WAREHOUSE}"),
        (catalog.person("alice"), "admin", f"project:{PROJECT}"),
        *((catalog.person(user), "writer", f"warehouse:{WAREHOUSE}") for user in ("alice", "bob")),
    )
    return catalog


def _namespace_object(warehouse: WarehouseRecord, name: str) -> str:
    """The namespace's object in OpenFGA, read from the store because the caller may not describe it yet."""
    ns = served_warehouses.catalog_of(get_settings(), warehouse)
    return fga_ids.namespace_object(object_uuids.require_namespace_uuid(ns, name.split("$")))


def _top_level(client: TestClient, name: str, properties: dict[str, str] | None = None) -> int:
    """Create the namespace `name` directly in the warehouse."""
    body: dict[str, object] = {"properties": properties} if properties is not None else {}
    return client.post(f"/v1/namespace/{name}/create", json=body).status_code


def _properties(client: TestClient, namespace: str) -> dict[str, str]:
    described = client.post(f"/v1/namespace/{namespace}/describe", json={})
    assert described.status_code == 200, described.text
    return described.json().get("properties") or {}


RULE = {"rask.requires_run": "true"}


def _rule(client: TestClient, namespace: str) -> str | None:
    return _properties(client, namespace).get("rask.requires_run")


def _refused(resp: httpx2.Response, code: int) -> None:
    assert resp.status_code in (400, 403), resp.text
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["code"] == code, resp.json()


def test_only_the_projects_admin_declares_or_drops_the_run_rule(grants: GovernedCatalog, warehouse: WarehouseRecord) -> None:
    """Bob is refused on a create in the warehouse, on one inside a namespace and on an Overwrite. Alice may do all three."""
    client = grants.client
    grants.act_as("bob")
    _refused(client.post(f"/v1/namespace/{SALES}/create", json={"properties": RULE}), 15)
    assert _top_level(client, SALES) == 200, "bob may still create the namespace without declaring the rule"
    _refused(client.post(f"/v1/namespace/{WAREHOUSE}$sales$lane/create", json={"properties": RULE}), 15)

    grants.act_as("alice")
    assert _top_level(client, LEDGER, RULE) == 200
    ledger = _namespace_object(warehouse, LEDGER)
    assert _rule(client, LEDGER) == "true"

    grants.act_as("bob")
    grants.store.write((grants.person("bob"), "owner", ledger))
    _refused(client.post(f"/v1/namespace/{WAREHOUSE}$ledger/create", json={"mode": "Overwrite", "properties": {}}), 15)
    assert _rule(client, LEDGER) == "true", "a refused Overwrite dropped the rule"


def test_a_declaration_names_no_reserved_key_but_the_run_rule_as_true(grants: GovernedCatalog) -> None:
    """A namespace may repeat the rule of the one above it.

    An `ExistOk` create that asks for the rule is refused when the namespace exists without it. Keeping the namespace and
    answering 200 would tell the caller that the rule holds.
    """
    client = grants.client
    grants.act_as("alice")
    forged = {UUID_PROPERTY: "00000000-0000-4000-8000-000000000000"}
    _refused(client.post(f"/v1/namespace/{SALES}/create", json={"properties": {"rask.requires_run": "false"}}), 13)
    _refused(client.post(f"/v1/namespace/{SALES}/create", json={"properties": {"rask.tier": "cleaned"}}), 13)
    _refused(client.post(f"/v1/namespace/{SALES}/create", json={"properties": forged}), 13)
    assert _top_level(client, SALES, RULE) == 200

    _refused(client.post(f"/v1/namespace/{WAREHOUSE}$sales$lane/create", json={"properties": forged}), 13)
    assert client.post(f"/v1/namespace/{WAREHOUSE}$sales$lane/create", json={"properties": RULE}).status_code == 200
    assert _top_level(client, f"{WAREHOUSE}$plain") == 200
    assert client.post(f"/v1/namespace/{WAREHOUSE}$plain$sub/create", json={}).status_code == 200
    kept = client.post(f"/v1/namespace/{WAREHOUSE}$plain$sub/create", json={"mode": "ExistOk", "properties": RULE})
    assert (kept.status_code, kept.json()["code"]) == (409, 2), "ExistOk kept the namespace, so the rule it named never landed"


#: The run a write names, with an input table and its version. The writer must be allowed to read the input.
_RUN: Final = frozendict(
    {
        "x-rask-run-id": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07",
        "x-rask-job-namespace": "pipelines",
        "x-rask-job": "nightly",
        "x-rask-inputs": json.dumps([{"table": [WAREHOUSE, "src", "a"], "version": 1}]),
    }
)


def test_a_write_names_its_run_where_a_namespace_above_it_requires_one(grants: GovernedCatalog, caplog: pytest.LogCaptureFixture) -> None:
    """`sales` declares the rule and `sales$lane` inherits it. `served` declares nothing, so it takes a write without a run."""
    client = grants.client
    grants.act_as("alice")
    assert _top_level(client, SALES, RULE) == 200
    assert _top_level(client, f"{WAREHOUSE}$served") == 200
    assert _top_level(client, f"{WAREHOUSE}$src") == 200
    assert client.post(f"/v1/namespace/{SALES}$lane/create", json={}).status_code == 200
    spaces = (SALES, f"{SALES}$lane", f"{WAREHOUSE}$served")
    # The input must exist, because nobody may read a table that does not.
    assert client.post(f"/v1/table/{WAREHOUSE}$src$a/create?mode=create", content=ROWS, headers=ARROW).status_code == 200
    for ns in spaces:
        assert client.post(f"/v1/table/{ns}$t/create?mode=create", content=ROWS, headers={**ARROW, **_RUN}).status_code == 200

    grants.act_as("dave")
    _refused(client.post(f"/v1/table/{SALES}$t/insert", content=ROWS, headers={**ARROW, **_RUN}), 15)

    grants.act_as("alice")
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    caplog.clear()
    for ns in (SALES, f"{SALES}$lane"):
        _refused(client.post(f"/v1/table/{ns}$t/insert", content=ROWS, headers=ARROW), 13)
    assert client.post(f"/v1/table/{WAREHOUSE}$served$t/insert", content=ROWS, headers=ARROW).status_code == 200
    for ns in spaces:
        assert client.post(f"/v1/table/{ns}$t/insert", content=ROWS, headers={**ARROW, **_RUN}).status_code == 200
    # A delete adds no data, so it names no run under the rule either.
    assert client.post(f"/v1/table/{SALES}$t/delete", json={"predicate": "id = 1"}).status_code == 200
    judged = [
        (r.__dict__["audit.op"], r.__dict__["audit.resource"], r.__dict__["audit.requires_run"], r.__dict__["audit.outcome"])
        for r in caplog.records
        if r.name == AUDIT_LOGGER and r.__dict__.get("audit.action") == "write_judge"
    ]
    assert judged == [
        ("insert", f"table:{SALES}$t", "true", "deny"),
        ("insert", f"table:{SALES}$lane$t", "true", "deny"),
        ("insert", f"table:{WAREHOUSE}$served$t", "false", "allow"),
        ("insert", f"table:{SALES}$t", "true", "allow"),
        ("insert", f"table:{SALES}$lane$t", "true", "allow"),
        ("insert", f"table:{WAREHOUSE}$served$t", "false", "allow"),
        ("delete", f"table:{SALES}$t", "false", "allow"),
    ]


def test_a_recoverable_drop_and_its_undrop_keep_the_run_rule_and_the_uuid(grants: GovernedCatalog, warehouse: WarehouseRecord) -> None:
    """The namespace's owner is no admin. If the rule were lost here, the owner could remove it with a drop and an undrop."""
    client = grants.client
    grants.act_as("alice")
    assert _top_level(client, LEDGER, RULE) == 200
    grants.act_as("bob")
    ledger = _namespace_object(warehouse, LEDGER)
    grants.store.write((grants.person("bob"), "owner", ledger))
    minted = _properties(client, LEDGER)[UUID_PROPERTY]

    assert client.post(f"/v1/namespace/{WAREHOUSE}$ledger/drop", json={"behavior": "Cascade"}).status_code == 200
    assert client.post(f"/management/v1/namespace/{WAREHOUSE}$ledger/undrop", json={}).status_code == 200

    assert _properties(client, LEDGER) == {"rask.requires_run": "true", UUID_PROPERTY: minted}
