"""A request sent again, which finds everything as it asks, is answered as the first was and announces nothing."""

from secrets import token_hex
from typing import Any

import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import ROWS, GovernedCatalog


NAMESPACE = "lance_catalog$db"
TABLE = f"{NAMESPACE}$t"
_CONTRACT = {
    "apiVersion": "v3.0.2",
    "kind": "DataContract",
    "id": "t",
    "version": "1.0.0",
    "status": "active",
    "schema": [{"name": "t", "properties": [{"name": "id", "physicalType": "int64"}]}],
}


@pytest.fixture
def estate(administered: tuple[GovernedCatalog, ControlEmitterDouble]) -> tuple[GovernedCatalog, ControlEmitterDouble]:
    """Project `acme` with warehouse `acme-wh`, and in the estate's own warehouse a table with a tag and a policy on its
    namespace. root administers it all."""
    catalog, _ = administered
    catalog.ok("/management/v1/projects", "root", json={"id": "acme"})
    catalog.ok("/management/v1/warehouses", "root", json={"id": "acme-wh", "project": "acme", "bucket": f"lake-{token_hex(4)}"})
    assert catalog.create_in_the_estate("root", "db").status_code == 200
    catalog.create_table("root", TABLE)
    catalog.ok(f"/v1/table/{TABLE}/insert", "root", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    catalog.ok(f"/v1/table/{TABLE}/tags/create", "root", json={"tag": "ready", "version": 1})
    catalog.ok(f"/management/v1/namespace/{NAMESPACE}/policy/set", "root", json={"retain_versions": 3})
    catalog.store.write((catalog.person("leaver"), "member", "project:acme"))
    return administered


@pytest.mark.parametrize(
    ("method", "path", "body", "action"),
    [
        pytest.param("POST", "/management/v1/warehouses/acme-wh/deactivate", None, "warehouse_deactivated", id="warehouse-status"),
        pytest.param("POST", "/management/v1/warehouses/acme-wh/protection", {"protected": True}, "warehouse_protected", id="warehouse-protection"),
        pytest.param("POST", "/management/v1/projects/acme/protection", {"protected": True}, "project_protected", id="project-protection"),
        pytest.param("POST", f"/management/v1/table/{TABLE}/protection", {"protected": True}, "table_protected", id="table-protection"),
        pytest.param("POST", f"/management/v1/table/{TABLE}/policy/set", {"retain_versions": 3}, "policy_set", id="policy-set"),
        pytest.param("POST", f"/management/v1/namespace/{NAMESPACE}/policy/delete", {}, "policy_deleted", id="policy-delete"),
        pytest.param("POST", f"/management/v1/table/{TABLE}/contract/set", _CONTRACT, "table_contract_set", id="contract"),
        pytest.param("POST", f"/v1/table/{TABLE}/tags/update", {"tag": "ready", "version": 2}, "table_tag_updated", id="tag"),
        pytest.param("POST", f"/management/v1/namespace/{NAMESPACE}/managed-access/set", {"enabled": True}, "grant_added", id="managed-access"),
        pytest.param("POST", f"/management/v1/table/{TABLE}/access/grant", {"user": "dex~bob", "relation": "reader"}, "grant_added", id="access-grant"),
        pytest.param(
            "POST", "/management/v1/access/tuples", {"user": "dex~bob", "relation": "member", "object": "project:acme"}, "grant_added", id="tuple-write"
        ),
        pytest.param("DELETE", "/management/v1/access/principals/dex~leaver", None, "principal_deleted", id="offboarding"),
    ],
)
def test_a_request_that_changes_nothing_is_not_announced(
    estate: tuple[GovernedCatalog, ControlEmitterDouble], method: str, path: str, body: dict[str, Any] | None, action: str
) -> None:
    catalog, announced = estate
    announced.events.clear()

    answers = [catalog.client.request(method, path, json=body, headers=catalog.bearer("root")) for _ in range(2)]

    assert [answer.status_code for answer in answers] == [200, 200], [answer.text for answer in answers]
    assert [event.action for event in announced.events] == [action]
