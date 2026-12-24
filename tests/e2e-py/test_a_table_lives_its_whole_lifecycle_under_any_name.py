"""A table with a hard name is written, renamed, maintained, dropped, restored and purged like any other.

Storage paths, store policies and OpenFGA objects are keyed by the table's uuid (ADR 0173). Keyed by its name, each of
these names would break one of them.
"""

from collections.abc import Iterator
from urllib.parse import quote

import byo_scenario as scenario
import lance
import lance_namespace
import pyarrow as pa
import pytest
import requests
from byo_scenario import CATALOG, DEX, Identity, ok
from chaos import until
from commit_feed import follow, head, lance_facet, lineage_event
from fga_store import tuples_on
from lance_namespace import ErrorCode
from refusals import assert_refused, namespace_uuid
from scratch_tenant import Tenant, provisioned

from lakehouse.governed import fga_ids
from lakehouse.naming import CATALOG_DELIMITER, uuid_of


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        not (CATALOG and DEX),
        reason="set LANCE_E2E_CATALOG_URL and LANCE_E2E_DEX (a deployed estate)",
    ),
]

#: The version the test writes up to. Each commit adds one small fragment, and these are enough for Lance to plan a merge.
LAST_VERSION = 4
#: A fragment size no default gives, so a due record holding it was made under the table's own policy.
TARGET_ROWS = 4096


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    yield from provisioned("lifecycle", grants=())


def _path(table_id: list[str]) -> str:
    """`table_id` as a URL path segment, with a space as `%20`."""
    return quote(CATALOG_DELIMITER.join(table_id), safe=CATALOG_DELIMITER)


def _described(admin: Identity, table_id: list[str]) -> requests.Response:
    return admin.http.post(f"{CATALOG}/v1/table/{_path(table_id)}/describe", json={})


def _append(client: lance_namespace.LanceNamespace, table_id: list[str], row: int) -> None:
    """Commit the one row `row` with stock pylance."""
    lance.write_dataset(pa.table({"id": pa.array([row], pa.int64())}), namespace_client=client, table_id=table_id, mode="append")


def _announced(admin: Identity, table_uuid: str) -> set[str]:
    """What the estate's feed of governance changes tells of the table. It serves only events whose signature it verified."""
    served = ok(admin.http.get(f"{CATALOG}/management/v1/events", params={"since": 0}, timeout=30))["events"]
    return {event["action"] for event in served if event["object_id"] == fga_ids.table_object(table_uuid)}


def _ids(client: lance_namespace.LanceNamespace, table_id: list[str]) -> list[int]:
    """The ids stock pylance reads from the table's newest version."""
    return sorted(lance.dataset(namespace_client=client, table_id=table_id).to_table(columns=["id"]).column("id").to_pylist())


@pytest.mark.parametrize(
    "name",
    [
        # A URL carries it percent-encoded, and the store keeps it decoded.
        pytest.param("räksmörgås", id="non-ascii"),
        pytest.param("growth%", id="percent-sign"),
        # OpenFGA refuses a space in an object id, and pylance's Rust client sends one as `+`.
        pytest.param("sp ace", id="space"),
    ],
)
def test_a_table_lives_its_whole_lifecycle_under_any_name(tenant: Tenant, name: str) -> None:
    admin, client = tenant.admin, tenant.admin.namespace()
    made, renamed = [*tenant.namespace.split("$"), name], [*tenant.namespace.split("$"), f"{name} renamed"]
    since = head(admin)

    lance.write_dataset(
        pa.table({"id": pa.array([1], pa.int64())}),
        namespace_client=client,
        table_id=made,
        mode="create",
        data_storage_version="2.2",
        enable_stable_row_ids=True,
    )
    _append(client, made, 2)
    assert _ids(client, made) == [1, 2]
    table_uuid = uuid_of(ok(_described(admin, made))["properties"])
    assert table_uuid is not None, f"the catalog answers no uuid for {made}"

    # Set under the first name, this policy must still govern the pass after the rename.
    ok(admin.http.post(f"{CATALOG}/management/v1/table/{_path(made)}/policy/set", json={"target_rows_per_fragment": TARGET_ROWS}))

    ok(admin.http.post(f"{CATALOG}/v1/table/{_path(made)}/rename", json={"new_table_name": renamed[-1]}))
    assert _described(admin, made).status_code == 404
    assert uuid_of(ok(_described(admin, renamed))["properties"]) == table_uuid
    _append(client, renamed, 3)

    # Asked by the new name, the feed also holds the writes made under the old one.
    rows, _ = follow(admin, since=since, table=CATALOG_DELIMITER.join(renamed), until=lambda rows: {1, 2, 3} <= {v for _, v in scenario.writes(rows)})
    written = {int(lance_facet(row)["version"]): lineage_event(row)["outputs"] for row in rows if "version" in lance_facet(row)}
    named = {
        version: ([output["name"] for output in outputs], [output["facets"]["rask_lance"]["tableUuid"] for output in outputs])
        for version, outputs in written.items()
    }
    assert {version: named[version] for version in (1, 2, 3)} == {
        1: ([CATALOG_DELIMITER.join(made)], [table_uuid]),
        2: ([CATALOG_DELIMITER.join(made)], [table_uuid]),
        3: ([CATALOG_DELIMITER.join(renamed)], [table_uuid]),
    }

    for row in range(4, LAST_VERSION + 1):
        _append(client, renamed, row)
    due = scenario.due_record_at(admin, table_uuid, version=LAST_VERSION)
    assert due is not None, f"no pass followed the commits on {renamed} within {scenario.COMMIT_PASS_SECONDS:.0f} s"
    assert (due["version"], due["policy"], due["compaction"]["target_rows_per_fragment"]) == (LAST_VERSION, CATALOG_DELIMITER.join(renamed), TARGET_ROWS)
    assert _ids(client, renamed) == list(range(1, LAST_VERSION + 1))

    ok(admin.http.post(f"{CATALOG}/v1/table/{_path(renamed)}/drop", json={}))
    assert _described(admin, renamed).status_code == 404
    ok(admin.http.post(f"{CATALOG}/management/v1/table/{_path(renamed)}/undrop", json={}))
    assert uuid_of(ok(_described(admin, renamed))["properties"]) == table_uuid
    assert _ids(client, renamed) == list(range(1, LAST_VERSION + 1))

    # Maintenance removes a purged table's grants a while after the drop. The undrop is refused from then on, with the 404
    # any name that holds nothing gets from a caller who sees the namespace.
    ok(admin.http.post(f"{CATALOG}/v1/table/{_path(renamed)}/drop", params={"purge": "true"}, json={}))
    assert _described(admin, renamed).status_code == 404
    until(lambda: not tuples_on(fga_ids.table_object(table_uuid)), "the purged table kept its grants", within=scenario.COMMIT_PASS_SECONDS)
    assert_refused(
        lambda: admin.http.post(f"{CATALOG}/management/v1/table/{_path(renamed)}/undrop", json={}),
        status=404,
        code=ErrorCode.TABLE_NOT_FOUND,
        unchanged=lambda: (_described(admin, renamed).status_code, tuples_on(fga_ids.table_object(table_uuid))),
        foreign={table_uuid, namespace_uuid(CATALOG, tenant.namespace, {"authorization": f"Bearer {admin.bearer}"}), tenant.job.principal},
    )
    until(lambda: "table_purged" in _announced(admin, table_uuid), "nobody was told the table is gone for good", within=scenario.COMMIT_PASS_SECONDS)
