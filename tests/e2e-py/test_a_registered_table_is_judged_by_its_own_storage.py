"""[[LH-528]], [[LH-532]] A table registered at a nested location is judged, and destroyed, by its own storage on the estate.

The `dir` backend judges whether a table holds storage by probing ``base_path.join(location)``, and its drop deletes
there, which object_store encodes as one segment, so a table registered over data at ``<namespace>-outside/held`` reads
to it as only declared, and a drop deletes none of its bytes (lance-format/lance#10281). The catalog judges and destroys
each table's storage itself (``table_objects.holds_a_version``, ``tables.destroy.destroy_table``), so on the deployed estate a
stock client finds such a table among the tables that hold storage, every door that asks keeps it, and a destructive
drop has it deleted:

- ``ListTables`` with ``include_declared=false`` lists it;
- ``DescribeTable`` with ``check_declared`` answers ``is_only_declared`` false;
- ``CreateTable`` with ``mode=exist_ok`` keeps it, its version and its rows;
- ``RenameTable`` moves the name and keeps the table at its location;
- ``DropTable`` with ``purge=true`` answers the id its deletion is tracked by, and maintenance's task of the table then
  leaves no object under its location on the estate's store.

Driven as the estate's admin in a scratch tenant of its own, removed at the end with its bucket. The dataset is written
outside the catalog's doors as the suites' own store identity, as a pipeline writes one. Run with
`bash scripts/e2e_live.sh tests/e2e-py/test_a_registered_table_is_judged_by_its_own_storage.py`.
"""

from collections.abc import Iterator

import correctness
import lance
import lance_namespace as ln
import pyarrow as pa
import pytest
from byo_scenario import CATALOG, COMMIT_PASS_SECONDS, DEX, ok
from chaos import until
from scratch_tenant import Tenant, provisioned

from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.naming import CATALOG_DELIMITER
from maintenance.services.purge import objects_held


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        not (CATALOG and DEX and correctness.STORE),
        reason="set LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX and LANCE_E2E_S3 (a deployed estate)",
    ),
]


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    yield from provisioned("lh528", grants=())


def test_a_table_registered_at_a_nested_location_is_judged_and_destroyed_by_its_own_storage(tenant: Tenant) -> None:
    admin, client = tenant.admin, tenant.admin.namespace()
    held, moved = [*tenant.namespace.split("$"), "held"], [*tenant.namespace.split("$"), "moved"]
    bucket = ok(admin.http.get(f"{CATALOG}/management/v1/warehouses/{tenant.project}"))["bucket"]
    # The suites' store identity writes outside the catalog's layout only under `<namespace>-outside/` (deploy/values-e2e-suites.yaml).
    location = f"{held[-2]}-outside/held"
    lance.write_dataset(
        pa.table({"id": pa.array([1, 2], pa.int64())}),
        f"s3://{bucket}/{location}",
        storage_options=correctness.store_options().in_clear(),
        data_storage_version="2.2",
        enable_stable_row_ids=True,
    )
    client.register_table(ln.RegisterTableRequest(id=held, location=location))
    tenant.tables.append(CATALOG_DELIMITER.join(held))

    # It is among the tables that hold storage, and described as holding a version.
    assert client.list_tables(ln.ListTablesRequest(id=tenant.namespace.split("$"), include_declared=False)).tables == ["held"]
    described = client.describe_table(ln.DescribeTableRequest(id=held, check_declared=True))
    assert described.is_only_declared is False

    # A create that may find it existing keeps it.
    kept = client.create_table(ln.CreateTableRequest(id=held, mode="exist_ok"), encode_arrow_stream(pa.table({"id": pa.array([9], pa.int64())})))
    assert kept.version == 1

    # A rename moves its name and keeps it where it is, with its rows.
    client.rename_table(ln.RenameTableRequest(id=held, new_table_name=moved[-1]))
    tenant.tables[-1] = CATALOG_DELIMITER.join(moved)
    assert admin.http.post(f"{CATALOG}/v1/table/{CATALOG_DELIMITER.join(held)}/describe", json={}).status_code == 404
    assert client.describe_table(ln.DescribeTableRequest(id=moved)).location == described.location
    assert sorted(lance.dataset(namespace_client=client, table_id=moved).to_table(columns=["id"]).column("id").to_pylist()) == [1, 2]

    # A destructive drop has every object under its location deleted, listed as the suites' own store identity: no
    # request deletes a table's bytes, so the drop answers the id its deletion is tracked by and maintenance's task of
    # the table deletes them.
    assert objects_held(str(described.location), correctness.store_options()) > 0, "the table holds no object, so the drop would prove nothing"
    dropped = ok(admin.http.post(f"{CATALOG}/v1/table/{CATALOG_DELIMITER.join(moved)}/drop", params={"purge": "true"}, json={}))
    tenant.tables.remove(CATALOG_DELIMITER.join(moved))
    assert str(dropped["transaction_id"]).startswith(f"{CATALOG_DELIMITER.join(moved)}{CATALOG_DELIMITER}"), dropped
    until(
        lambda: objects_held(str(described.location), correctness.store_options()) == 0,
        "the destructive drop's objects stayed under the table's location",
        within=COMMIT_PASS_SECONDS,
    )
