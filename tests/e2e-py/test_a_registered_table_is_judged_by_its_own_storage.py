"""A table registered at a nested location is served, renamed and destroyed like any other table that holds data.

Lance's `dir` namespace encodes such a location as one path segment and finds nothing there (lance-format/lance#10281),
which would list the table as only declared and leave its bytes behind on a drop. The catalog reads the storage itself.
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
    yield from provisioned("registered", grants=())


def test_a_table_registered_at_a_nested_location_is_judged_and_destroyed_by_its_own_storage(tenant: Tenant) -> None:
    admin, client = tenant.admin, tenant.admin.namespace()
    held, moved = [*tenant.namespace.split("$"), "held"], [*tenant.namespace.split("$"), "moved"]
    bucket = ok(admin.http.get(f"{CATALOG}/management/v1/warehouses/{tenant.project}"))["bucket"]
    # The suites' own store identity may write only under `<namespace>-outside/` (deploy/values-e2e-suites.yaml).
    location = f"{held[-2]}-outside/held"
    lance.write_dataset(
        pa.table({"id": pa.array([1, 2], pa.int64())}),
        f"s3://{bucket}/{location}",
        storage_options=correctness.store_options().in_clear(),
        data_storage_version="2.2",
        enable_stable_row_ids=True,
    )
    client.register_table(ln.RegisterTableRequest(id=held, location=location))

    assert client.list_tables(ln.ListTablesRequest(id=tenant.namespace.split("$"), include_declared=False)).tables == ["held"]
    described = client.describe_table(ln.DescribeTableRequest(id=held, check_declared=True))
    assert described.is_only_declared is False

    kept = client.create_table(ln.CreateTableRequest(id=held, mode="exist_ok"), encode_arrow_stream(pa.table({"id": pa.array([9], pa.int64())})))
    assert kept.version == 1

    # A rename moves the name alone: the location and the rows stay.
    client.rename_table(ln.RenameTableRequest(id=held, new_table_name=moved[-1]))
    assert admin.http.post(f"{CATALOG}/v1/table/{CATALOG_DELIMITER.join(held)}/describe", json={}).status_code == 404
    assert client.describe_table(ln.DescribeTableRequest(id=moved)).location == described.location
    assert sorted(lance.dataset(namespace_client=client, table_id=moved).to_table(columns=["id"]).column("id").to_pylist()) == [1, 2]

    # The drop only answers the id its deletion is tracked by, and maintenance deletes the objects afterwards.
    assert objects_held(str(described.location), correctness.store_options()) > 0, "the table holds no object, so the drop would prove nothing"
    dropped = ok(admin.http.post(f"{CATALOG}/v1/table/{CATALOG_DELIMITER.join(moved)}/drop", params={"purge": "true"}, json={}))
    assert str(dropped["transaction_id"]).startswith(f"{CATALOG_DELIMITER.join(moved)}{CATALOG_DELIMITER}"), dropped
    until(
        lambda: objects_held(str(described.location), correctness.store_options()) == 0,
        "the destructive drop's objects stayed under the table's location",
        within=COMMIT_PASS_SECONDS,
    )
