"""A policy's `compact_interval_hours` skips a dataset until that long after its last pass.

Each pass stamps its dataset, and a branch is a dataset of its own, so a pass over one branch never holds back another. A
stamp from another policy counts for nothing, and a table's stamps go when the table does.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Final

import psycopg
import pytest
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.postgres_server import PostgresDatabase

from lakehouse.database import SCHEMA, Database
from lakehouse.records import maintenance_policies
from maintenance.core.config import DATABASE_APPLICATION_NAME as MAINTENANCE_APPLICATION_NAME
from maintenance.services.plan import cadence_skip
from tests import seeding


TABLE_UUID: Final = "0b1e5c1a-0000-4000-8000-000000000001"
MAIN: Final = f"s3://bkt/{TABLE_UUID}"
BRANCH: Final = f"{MAIN}/tree/work"
_NOW: Final = datetime(2026, 7, 16, 12, tzinfo=UTC)


def _policy(kind: str, key: str) -> maintenance_policies.PolicyRecord:
    return seeding.policy({"kind": kind, "id": "db$t", "uuid": key, "compact_enabled": True, "compact_interval_hours": 6})


def _stamp(database: Database, policy: maintenance_policies.PolicyRecord, *, uri: str, at: datetime) -> bool:
    return database.write_blocking(partial(maintenance_policies.stamp, record=policy, table_uuid=TABLE_UUID, uri=uri, at=at))


def _skip(database: Database, policy: maintenance_policies.PolicyRecord, *, uri: str) -> str | None:
    return cadence_skip(policy, database=database, table_uuid=TABLE_UUID, uri=uri, now=_NOW)


def test_a_stamp_paces_its_dataset_for_the_interval_under_the_policy_that_took_it(maintenance_database: Database, catalog_database: PostgresDatabase) -> None:
    seeding.put_table(catalog_database.url, TABLE_UUID, name="db$t", location=MAIN)
    namespace, table = _policy("namespace", "ns-cleaned"), _policy("table", TABLE_UUID)
    unstamped = _skip(maintenance_database, namespace, uri=MAIN)

    _stamp(maintenance_database, namespace, uri=MAIN, at=_NOW - timedelta(hours=1))
    fresh = [_skip(maintenance_database, namespace, uri=MAIN), _skip(maintenance_database, namespace, uri=BRANCH), _skip(maintenance_database, table, uri=MAIN)]
    _stamp(maintenance_database, namespace, uri=MAIN, at=_NOW - timedelta(hours=7))
    stale = _skip(maintenance_database, namespace, uri=MAIN)

    assert (unstamped, fresh, stale) == (None, ["policy_interval", None, None], None)


@pytest.mark.parametrize("ended", ["before-the-write", "while-the-write-waits"])
def test_a_table_whose_row_ends_is_stamped_nothing(maintenance_database: Database, catalog_database: PostgresDatabase, ended: str) -> None:
    """The table's end is either committed before the stamp is written, or still open and holding the row, and then the write
    waits for it."""
    seeding.put_table(catalog_database.url, TABLE_UUID, name="db$t", location=MAIN)
    policy = _policy("table", TABLE_UUID)
    _stamp(maintenance_database, policy, uri=MAIN, at=_NOW)
    with psycopg.connect(catalog_database.url) as ending, ThreadPoolExecutor(1) as writer:
        ending.execute(f"DELETE FROM {SCHEMA}.governed_objects WHERE object_uuid = %s", (TABLE_UUID,))  # noqa: S608 — the schema is a constant
        if ended == "before-the-write":
            ending.commit()
        written = writer.submit(_stamp, maintenance_database, policy, uri=MAIN, at=_NOW)
        if ended == "while-the-write-waits":
            until_waiting_on_a_lock(catalog_database, 1, application=MAINTENANCE_APPLICATION_NAME, unless=written.done)
            ending.commit()

        stamped = written.result(timeout=20)

    assert (stamped, seeding.read_cadence_stamp(catalog_database.url, table_uuid=TABLE_UUID, uri=MAIN)) == (False, None)
