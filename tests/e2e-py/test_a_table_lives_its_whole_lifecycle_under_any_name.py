"""[[LH-527]] A table lives its whole lifecycle on the estate whatever its name holds (ADR 0173; LH-512 #684 clauses 2
and 5).

Each name holds what a key spelled from a name mishandles, by its own escaping rules: `räksmörgås` a non-ASCII
character, which a URL carries percent-encoded while the store keeps it decoded; `growth%` the escape character itself;
`sp ace` a space, which OpenFGA refuses in an object id and pylance's Rust client sends as `+`. No name reaches a storage
path, a credential's policy or an FGA object: the table's uuid does (ADR 0173). So on the deployed estate each name lives
the whole lifecycle through the doors:

- a stock client makes the table, writes it and reads it back on the credential the catalog vends;
- a rename keeps its uuid, and the catalog's commit feed, asked by the new name, serves the writes made under both names;
- the table's own policy, set under the old name to keep one version, expires the versions written under it: the
  estate's default keeps every version for 7 days (`MAINTENANCE_OLDER_THAN_DAYS`), so nothing else expires one this
  young;
- a drop is recoverable, the undrop restores its rows, and a purge leaves no table and nothing to undrop: once
  maintenance's task has released it, the undrop is refused, restores nothing, writes no grant and names no record of
  the purged table ([[LH-255]]).

Driven as the estate's admin in a scratch tenant of its own, removed at the end. Run with
`bash scripts/e2e_live.sh tests/e2e-py/test_a_table_lives_its_whole_lifecycle_under_any_name.py`.
"""

import time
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

#: The version the test writes up to. A table's pass expires versions only once twenty are reclaimable
#: (`maintenance.minVersionsToExpire`), so under a policy keeping one version a pass that reads the table at version 21
#: or later expires every older one. The first commit holds the table's pass the commit delay out, and a pass covers
#: every commit before it, so the pass that reads the last write runs within `scenario.COMMIT_PASS_SECONDS` of it.
LAST_VERSION = 32


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    yield from provisioned("lh527", grants=())


def _path(table_id: list[str]) -> str:
    """``table_id`` as the ``{id}`` of a door's path: joined by the delimiter and percent-encoded, a space as ``%20``."""
    return quote(CATALOG_DELIMITER.join(table_id), safe=CATALOG_DELIMITER)


def _described(admin: Identity, table_id: list[str]) -> requests.Response:
    return admin.http.post(f"{CATALOG}/v1/table/{_path(table_id)}/describe", json={})


def _append(client: lance_namespace.LanceNamespace, table_id: list[str], row: int) -> None:
    """One commit, holding the one row ``row``, by a stock client on the credential the catalog vends."""
    lance.write_dataset(pa.table({"id": pa.array([row], pa.int64())}), namespace_client=client, table_id=table_id, mode="append")


def _ids(client: lance_namespace.LanceNamespace, table_id: list[str]) -> list[int]:
    """The rows a stock client reads from the table's newest version, on the credential the catalog vends."""
    return sorted(lance.dataset(namespace_client=client, table_id=table_id).to_table(columns=["id"]).column("id").to_pylist())


def _versions_once_gone(client: lance_namespace.LanceNamespace, table_id: list[str], gone: set[int]) -> set[int]:
    """The table's versions, read until none of ``gone`` is among them or a commit's pass has had its time.

    pylance lists ``_versions/`` and then reads each manifest it listed, so a reading that lands inside the expiry names
    a manifest the expiry deletes before it is read (measured on the e2e stack, 2026-11-11: ``ValueError: Not found:
    <table>/_versions/<n>.manifest``). That reading is taken again, within the same deadline.
    """
    deadline = time.monotonic() + scenario.COMMIT_PASS_SECONDS
    while True:
        try:
            versions = {int(listed["version"]) for listed in lance.dataset(namespace_client=client, table_id=table_id).versions()}
        except ValueError as raced:
            if "/_versions/" not in str(raced) or time.monotonic() > deadline:
                raise
            time.sleep(1)
            continue
        if gone.isdisjoint(versions) or time.monotonic() > deadline:
            return versions
        time.sleep(5)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("räksmörgås", id="non-ascii"),
        pytest.param("growth%", id="percent-sign"),
        pytest.param("sp ace", id="space"),
    ],
)
def test_a_table_lives_its_whole_lifecycle_under_any_name(tenant: Tenant, name: str) -> None:
    admin, client = tenant.admin, tenant.admin.namespace()
    feed_reader = scenario.Identity(admin.bearer)
    made, renamed = [*tenant.namespace.split("$"), name], [*tenant.namespace.split("$"), f"{name} renamed"]
    since = head(feed_reader)

    # A stock client makes the table, writes it and reads it, at versions 1 and 2.
    lance.write_dataset(
        pa.table({"id": pa.array([1], pa.int64())}),
        namespace_client=client,
        table_id=made,
        mode="create",
        data_storage_version="2.2",
        enable_stable_row_ids=True,
    )
    tenant.tables.append(CATALOG_DELIMITER.join(made))
    _append(client, made, 2)
    assert _ids(client, made) == [1, 2]
    table_uuid = uuid_of(ok(_described(admin, made))["properties"])
    assert table_uuid is not None, f"the catalog answers no uuid for {made}"

    # Its own policy, set under the name it was made with, keeps one version.
    ok(admin.http.post(f"{CATALOG}/management/v1/table/{_path(made)}/policy/set", json={"retain_versions": 1}))

    # A rename keeps the table: its uuid and its rows, under the new name only.
    ok(admin.http.post(f"{CATALOG}/v1/table/{_path(made)}/rename", json={"new_table_name": renamed[-1]}))
    tenant.tables.remove(CATALOG_DELIMITER.join(made))
    tenant.tables.append(CATALOG_DELIMITER.join(renamed))
    assert _described(admin, made).status_code == 404
    assert uuid_of(ok(_described(admin, renamed))["properties"]) == table_uuid
    _append(client, renamed, 3)

    # One lineage: the feed, asked by the new name, holds the writes made under both names, each naming the one uuid.
    rows, _ = follow(feed_reader, since=since, table=CATALOG_DELIMITER.join(renamed), until=lambda rows: {1, 2, 3} <= {v for _, v in scenario.writes(rows)})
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

    # Its own policy expires it: the versions written under the old name go, and every row stays.
    for row in range(4, LAST_VERSION + 1):
        _append(client, renamed, row)
    versions = _versions_once_gone(client, renamed, gone={1, 2})
    assert {1, 2}.isdisjoint(versions), f"versions 1 and 2 of {renamed} outlived its own policy: {sorted(versions)}"
    assert _ids(client, renamed) == list(range(1, LAST_VERSION + 1))

    # A drop is recoverable: the undrop restores the table it dropped, rows and uuid.
    ok(admin.http.post(f"{CATALOG}/v1/table/{_path(renamed)}/drop", json={}))
    assert _described(admin, renamed).status_code == 404
    ok(admin.http.post(f"{CATALOG}/management/v1/table/{_path(renamed)}/undrop", json={}))
    assert uuid_of(ok(_described(admin, renamed))["properties"]) == table_uuid
    assert _ids(client, renamed) == list(range(1, LAST_VERSION + 1))

    # A purge destroys it: no table answers to the name, and once maintenance's task has released it, its grants gone,
    # nothing is left to undrop, so the undrop that restored it above is refused as on any name that holds nothing (only
    # a read door answers an absent name 404, ADR 0173 §8).
    ok(admin.http.post(f"{CATALOG}/v1/table/{_path(renamed)}/drop", params={"purge": "true"}, json={}))
    tenant.tables.remove(CATALOG_DELIMITER.join(renamed))
    assert _described(admin, renamed).status_code == 404
    until(lambda: not tuples_on(fga_ids.table_object(table_uuid)), "the purged table kept its grants", within=scenario.COMMIT_PASS_SECONDS)
    assert_refused(
        lambda: admin.http.post(f"{CATALOG}/management/v1/table/{_path(renamed)}/undrop", json={}),
        status=403,
        code=ErrorCode.PERMISSION_DENIED,
        unchanged=lambda: (_described(admin, renamed).status_code, tuples_on(fga_ids.table_object(table_uuid))),
        foreign={table_uuid, namespace_uuid(CATALOG, tenant.namespace, {"authorization": f"Bearer {admin.bearer}"}), tenant.job.principal},
    )
