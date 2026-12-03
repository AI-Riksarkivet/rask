"""A table's records are keyed by its uuid, so a rename moves none of them and a new table under an old name inherits none.

The catalog mints a table's uuid when the table comes into being and a rename keeps it ([[LH-519]], ADR 0173 §2). Every
record kept for the table names that uuid (ADR 0173 §8, [[LH-523]], ADR 0230): on the control root its protection,
maintenance's due record and an erasure obligation, and in the catalog's database its maintenance policy and its data
contract. A rename changes the table's name and writes no record, and every surface that lists one names the table by
its name now. A table created later under a name another table gave up is given a new uuid, so nothing kept for the old
table governs it, even when the drop that ended the old table failed to end its records.

Grants are keyed by the uuid too, so a rename writes no tuple; that half is pinned against a real OpenFGA by
``services/catalog/tests/test_a_grant_is_held_by_the_objects_uuid.py``.

The real catalog app over a real `dir` namespace on pylance, the in-memory `TupleStore` behind the real
`lakehouse.governed.fga_writes` seed and revoke; maintenance's own policy resolution over the same control root and its
own pool on the same database.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from catalog.api.dependencies import request_settings
from catalog.services import object_endings
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.database import Database
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import location_claims, maintenance_due
from lakehouse.records.maintenance_due import CompactionDue, CompactJob, DueRecord
from lakehouse.storage.options import StorageOptions
from maintenance.core.config import MaintenanceSettings
from maintenance.services.naming import policy_owners
from maintenance.services.plan import resolve_plan
from maintenance.services.table_pass import read_for
from tests.app_state import app_of
from tests.catalog_settings import governed_settings
from tests.governed_catalog import ROWS
from tests.integration.openfga_grants import TupleStore, act_as


#: The control-root registries a table's own records live in.
_RECORD_PREFIXES = ("_protection", "_maintenance_due", "_erasure_obligations")
#: A contract naming the one column `ROWS` holds.
_CONTRACT = {
    "apiVersion": "v3.0.2",
    "kind": "DataContract",
    "id": "src",
    "version": "1.0.0",
    "status": "active",
    "schema": [{"name": "src", "properties": [{"name": "id", "physicalType": "int64"}]}],
}


@pytest.fixture
def governed(real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Iterator[TupleStore]:
    """The real catalog with OIDC and FGA on, as the person `dex~alice`, over an in-memory tuple store, with one table ``db$src``."""
    app = app_of(real_ns_client)
    settings = governed_settings()
    app.dependency_overrides[request_settings] = lambda: settings
    monkeypatch.setattr(app.state, "oidc", MagicMock())
    act_as(real_ns_client, "alice")
    store = TupleStore()
    monkeypatch.setattr(app.state, "fga", store)
    real_ns_client.headers["Authorization"] = "Bearer t"
    _create(real_ns_client, "lance_catalog$db$src", namespace=True)
    yield store


def _ok(client: TestClient, path: str, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401 — the request's own keywords
    answer = client.post(path, **kwargs)
    assert answer.status_code == 200, f"{path}: {answer.text}"
    return answer.json()


def _create(client: TestClient, table: str, *, namespace: bool = False) -> None:
    if namespace:
        _ok(client, f"/v1/namespace/{table.rsplit('$', 1)[0]}/create", json={})
    _ok(client, f"/v1/table/{table}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})


def _protected(client: TestClient, table: str) -> bool:
    answer = client.get(f"/management/v1/table/{table}/protection")
    assert answer.status_code == 200, answer.text
    return bool(answer.json()["protected"])


def _described(client: TestClient, table: str) -> tuple[str, str]:
    """The table's uuid and location, as DescribeTable answers them."""
    described = _ok(client, f"/v1/table/{table}/describe", json={})
    properties = described.get("properties") or {}
    assert UUID_PROPERTY in properties, f"{table} answers no uuid: {properties}"
    return str(properties[UUID_PROPERTY]), str(described["location"])


def _record_keys(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for prefix in _RECORD_PREFIXES for path in (root / prefix).rglob("*.json")}


def _listed(client: TestClient, path: str, field: str) -> list[str]:
    answer = client.get(path)
    assert answer.status_code == 200, f"{path}: {answer.text}"
    return [str(entry["table"]) for entry in answer.json()[field]]


def test_a_rename_keeps_the_tables_protection_policy_and_contract_and_writes_no_record(
    real_ns_client: TestClient, governed: TupleStore, tmp_path: Path, maintenance_database: Database
) -> None:
    _ok(real_ns_client, "/management/v1/table/lance_catalog$db$src/protection", json={"protected": True})
    _ok(real_ns_client, "/management/v1/table/lance_catalog$db$src/policy/set", json={"retention_days": 7})
    _ok(real_ns_client, "/management/v1/table/lance_catalog$db$src/contract/set", json=_CONTRACT)
    minted, location = _described(real_ns_client, "lance_catalog$db$src")
    records = _record_keys(tmp_path)

    _ok(real_ns_client, "/v1/table/lance_catalog$db$src/rename", params={"force": "true"}, json={"new_table_name": "dst"})

    assert _record_keys(tmp_path) == records, "the rename wrote or removed a record"
    assert _described(real_ns_client, "lance_catalog$db$dst")[0] == minted, "the renamed table answers another uuid"
    assert _protected(real_ns_client, "lance_catalog$db$dst"), "the renamed table arrived unprotected"
    assert _ok(real_ns_client, "/management/v1/table/lance_catalog$db$dst/policy/describe")["retention_days"] == 7
    assert _ok(real_ns_client, "/management/v1/table/lance_catalog$db$dst/contract/describe")["contract"] == _CONTRACT
    gone = real_ns_client.post("/management/v1/table/lance_catalog$db$src/policy/describe")
    assert (gone.status_code, gone.json()["code"]) == (404, 4), "the name the rename left answers a policy read as a table"
    settings = MaintenanceSettings.model_validate({"MAINTENANCE_POLICY_ROOT": str(tmp_path), "MAINTENANCE_CONTROL_ROOT": str(tmp_path)})
    claims = location_claims.ClaimStore(control_root=str(tmp_path))
    held = location_claims.holder(claims, location)
    assert held is not None, "no claim holds the renamed table's location"
    readings = read_for(location, held, settings, database=maintenance_database, now=datetime.now(UTC))
    assert readings is not None, "maintenance cannot read what a pass on the renamed table reads"
    owners = policy_owners(readings.table_ids, "lance_catalog$db$dst", claims=claims)
    assert owners is not None, "maintenance reads no uuid for the renamed table"
    namespace = _ok(real_ns_client, "/v1/namespace/lance_catalog$db/describe")["properties"][UUID_PROPERTY]
    assert owners.namespace_uuids == [namespace], "a policy above the table is looked for under something other than its namespaces"
    plan = resolve_plan(location, context=readings.context, owners=owners)
    assert plan.policy is not None and plan.policy.uuid == minted, f"maintenance resolves another policy for the renamed table: {plan.policy}"
    assert plan.older_than == timedelta(days=7)


@pytest.mark.usefixtures("governed")
def test_a_due_record_and_an_erasure_obligation_are_listed_under_the_tables_new_name(real_ns_client: TestClient, tmp_path: Path) -> None:
    root = str(tmp_path)
    minted, location = _described(real_ns_client, "lance_catalog$db$src")
    now = datetime.now(UTC)
    due = DueRecord(
        table="lance_catalog$db$src",
        uuid=minted,
        location=location,
        version=1,
        compaction=CompactionDue(fragments=4, candidate_fragments=4, tasks=1),
        jobs=[CompactJob(table="lance_catalog$db$src")],
        evaluated_at=now,
    )
    maintenance_due.write_due(root, StorageOptions(), due)
    recorded = real_ns_client.post("/management/v1/table/lance_catalog$db$src/erasure", json={"predicate": "id = 1", "retain_days": 0})
    assert recorded.status_code == 202, recorded.text

    _ok(real_ns_client, "/v1/table/lance_catalog$db$src/rename", json={"new_table_name": "dst"})

    assert _listed(real_ns_client, "/management/v1/maintenance/due", "tables") == ["lance_catalog$db$dst"]
    due_now = real_ns_client.get("/management/v1/maintenance/due").json()["tables"]
    assert [job["table"] for table in due_now for job in table["jobs"]] == ["lance_catalog$db$dst"], "a job named the table's old name"
    assert _listed(real_ns_client, "/management/v1/erasures", "obligations") == ["lance_catalog$db$dst"]


@pytest.mark.usefixtures("governed")
def test_a_table_created_under_a_dropped_name_inherits_none_of_the_old_tables_records(real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Even when the drop's own ending of the old table's records is lost: no record names the new table's uuid."""
    _ok(real_ns_client, "/management/v1/table/lance_catalog$db$src/protection", json={"protected": True})
    _ok(real_ns_client, "/management/v1/table/lance_catalog$db$src/policy/set", json={"retention_days": 7})

    async def _lost(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(object_endings, "end_what_it_keeps", _lost)
    _ok(real_ns_client, "/v1/table/lance_catalog$db$src/drop", params={"force": "true"}, json={})

    _create(real_ns_client, "lance_catalog$db$src")

    assert not _protected(real_ns_client, "lance_catalog$db$src"), "the new table was born protected by the dropped one's record"
    unset = real_ns_client.post("/management/v1/table/lance_catalog$db$src/policy/describe")
    expected = {"kind": "table", "id": "lance_catalog$db$src", "uuid": _described(real_ns_client, "lance_catalog$db$src")[0], "set": False}
    assert (unset.status_code, unset.json()) == (200, expected), "the new table inherited the dropped one's policy"


def test_a_rename_into_another_warehouse_is_refused_before_anything_moves(real_ns_client: TestClient, governed: TupleStore) -> None:
    """A grant stays on the table's uuid and so follows it, and a tenant is a warehouse's project ([[LH-593]]): a rename
    keeps a table in its own warehouse, whose root holds its bytes, so a destination in another warehouse is refused
    InvalidInput (13) and no role of one tenant is carried into another's."""
    table = f"table:{_described(real_ns_client, 'lance_catalog$db$src')[0]}"
    governed.tuples |= {("project:acme", "project", "role:analyst"), ("role:analyst#assignee", "reader", table)}

    refused = real_ns_client.post("/v1/table/lance_catalog$db$src/rename", json={"new_table_name": "dst", "new_namespace_id": ["wh-beta", "other"]})

    assert (refused.status_code, refused.headers["content-type"], refused.json()["code"]) == (400, "application/problem+json", 13), refused.text
    assert real_ns_client.post("/v1/table/lance_catalog$db$src/describe", json={}).status_code == 200, "the refused rename moved the table"
