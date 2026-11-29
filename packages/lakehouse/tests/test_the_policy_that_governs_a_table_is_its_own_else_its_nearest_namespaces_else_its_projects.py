"""The policy that governs a table, read in one query of the catalog's database (ADR 0230): the table's own, else its
nearest namespace's, else its project's where that policy names the table's bucket, the project being the one whose
warehouse holds that bucket, else none, and maintenance's global defaults apply.

Driven on the test's own database through maintenance's pool, acting as maintenance's base role, which may read the
policies and change none.
"""

from functools import partial

import pytest

from lakehouse.database import Database
from lakehouse.records.maintenance_policies import governing_policy
from tests import seeding
from tests.postgres_server import PostgresDatabase


_TABLE = "7c0e2f4a-5b1d-4e8f-9a3c-2d6b8e1f0a47"
_OUTER = "3f9d1c2e-8a4b-4c6d-b5e7-1a2b3c4d5e6f"
_INNER = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
_BUCKET = "acme-lake"

_OWN = {"kind": "table", "id": "lake$raw$t", "uuid": _TABLE, "retain_versions": 1}
_OUTER_NAMESPACE = {"kind": "namespace", "id": "lake$raw", "uuid": _OUTER, "retain_versions": 2}
_INNER_NAMESPACE = {"kind": "namespace", "id": "lake$raw$inner", "uuid": _INNER, "retain_versions": 3}
_PROJECT = {"kind": "project", "id": "acme", "buckets": [_BUCKET], "retain_versions": 4}
_PROJECT_ELSEWHERE = {"kind": "project", "id": "acme", "buckets": ["acme-archive"], "retain_versions": 4}


@pytest.mark.parametrize(
    ("kept", "held", "governs"),
    [
        pytest.param([_OWN, _OUTER_NAMESPACE, _INNER_NAMESPACE, _PROJECT], True, 1, id="its-own-beats-every-other"),
        pytest.param([_OUTER_NAMESPACE, _INNER_NAMESPACE, _PROJECT], True, 3, id="its-nearest-namespaces-beats-an-outer-one-and-its-projects"),
        pytest.param([_PROJECT], True, 4, id="its-projects-where-it-names-the-bucket"),
        pytest.param([_PROJECT_ELSEWHERE], True, None, id="none-where-its-projects-names-another-bucket"),
        pytest.param([_PROJECT], False, None, id="none-where-no-warehouse-holds-its-bucket"),
        pytest.param([], True, None, id="none-where-none-is-kept"),
    ],
)
def test_the_policy_that_governs_a_table_is_its_own_else_its_nearest_namespaces_else_its_projects(
    postgres_database: PostgresDatabase, maintenance_database: Database, kept: list[dict[str, object]], held: bool, governs: int | None
) -> None:
    if held:
        seeding.put_warehouse(postgres_database.url, {"id": "acme-wh", "bucket": _BUCKET, "project": "acme"})
    for policy in kept:
        seeding.put_policy(postgres_database.url, policy)

    governing = maintenance_database.read_blocking(
        partial(governing_policy, table_uuid=_TABLE, namespace_uuids=[_OUTER, _INNER], location=f"s3://{_BUCKET}/{_TABLE}")
    )

    assert (governing.settings.retain_versions if governing is not None else None) == governs
