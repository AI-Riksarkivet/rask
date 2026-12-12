"""A commit's announcement is identified by the commit, not by the version number it landed at
(docs/runbooks/RUNBOOK-restore.md, docs/COMMIT-EVENTS.md § A restore).

A restore brings the catalog's database and its store back to a point before some commits, and the next commit takes a
version number one of them held. A follower acts on each event id once, and the bus drops an id it took inside its
duplicate window, so that commit must be announced under an id of its own; and a commit the reconcile announces again,
because the catalog holds no record of its announcement, keeps the id its door announced it under.

Driven over real sockets against the real catalog app on a real ``dir`` namespace and its database. The restore is the
runbook's: the store's files copied back, the database's rows put back as they were, the catalog started again on both.
What stands in is the bus (:class:`CatalogBus`), which keeps every publish it took.
"""

import shutil
from pathlib import Path
from typing import Any, Final

import httpx
import psycopg
import pyarrow as pa
import pytest
from psycopg import sql

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from tests.integration.live_catalog import CatalogBus, catalog_bus, catalog_tick, live_catalog
from tests.postgres_server import PostgresDatabase


_ARROW: Final = {"content-type": ARROW_STREAM_MEDIA_TYPE}
_TABLE: Final = "lance_catalog$db$t"
_SCHEMA: Final = "rask"
_KEPT: Final = "restore_point"
_ENV: Final = {
    "LANCE_COMMIT_RECONCILE_GRACE_SECONDS": "0",
    "LANCE_COMMIT_RECONCILE_PERIOD_SECONDS": "86400",
    "LANCE_EVENTS_RELAY_GRACE_SECONDS": "0",
}


def _rows(start: int, stop: int) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(range(start, stop), pa.int64())}))


def _inserts(bus: CatalogBus) -> list[tuple[str, str]]:
    """``(event id, run id)`` of each announcement of an insert into the table, in the order the bus took them."""
    return [
        (sent.message_id, sent.event["run"]["runId"])
        for sent in bus.sent
        if "run" in sent.event and sent.event["outputs"][0]["name"] == _TABLE and sent.event["run"]["facets"]["rask_lance"]["operation"] == "insert"
    ]


def _tables(connection: psycopg.Connection[Any]) -> list[str]:
    found = connection.execute("SELECT tablename FROM pg_tables WHERE schemaname = %s ORDER BY tablename", (_SCHEMA,)).fetchall()
    return [name for (name,) in found if name != "alembic_version"]


def _keep_the_database(database: PostgresDatabase) -> None:
    """Copy every table of the catalog's schema aside, as the restore point's dump holds it."""
    with psycopg.connect(database.url, autocommit=True) as superuser:
        superuser.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(_KEPT)))
        for table in _tables(superuser):
            superuser.execute(sql.SQL("CREATE TABLE {} AS TABLE {}").format(sql.Identifier(_KEPT, table), sql.Identifier(_SCHEMA, table)))


def _restore_the_database(database: PostgresDatabase) -> None:
    """Put every table of the catalog's schema back as :func:`_keep_the_database` copied it, in one transaction."""
    with psycopg.connect(database.url) as superuser, superuser.transaction():
        superuser.execute("SET LOCAL session_replication_role = replica")
        tables = _tables(superuser)
        superuser.execute(sql.SQL("TRUNCATE {}").format(sql.SQL(", ").join(sql.Identifier(_SCHEMA, table) for table in tables)))
        for table in tables:
            found = superuser.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s AND is_generated = 'NEVER' "
                "ORDER BY ordinal_position",
                (_SCHEMA, table),
            ).fetchall()
            listed = sql.SQL(", ").join(sql.Identifier(column) for (column,) in found)
            superuser.execute(
                sql.SQL("INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE SELECT {} FROM {}").format(
                    sql.Identifier(_SCHEMA, table), listed, listed, sql.Identifier(_KEPT, table)
                )
            )


@pytest.mark.parametrize(
    "branch",
    [
        pytest.param(None, id="main"),
        # A branch's door reads its transaction on a handle checked out to the branch, and the reconcile on its own
        # per-branch handle: both must read the one uuid.
        pytest.param("work", id="a-branch"),
    ],
)
def test_a_commit_at_a_version_a_restore_discarded_is_announced_under_an_id_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase, branch: str | None
) -> None:
    from catalog.api import commit_reconcile, events_relay

    bus = catalog_bus(monkeypatch)
    root, kept = tmp_path / "catalog", tmp_path / "restore-point"
    insert = f"/v1/table/{_TABLE}/insert" + (f"?branch={branch}" if branch else "")
    with live_catalog(root, monkeypatch, **_ENV) as catalog_url, httpx.Client(base_url=catalog_url, timeout=60) as catalog:
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post(f"/v1/table/{_TABLE}/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        if branch:
            assert catalog.post(f"/v1/table/{_TABLE}/branches/create", json={"name": branch}).status_code == 200
    shutil.copytree(root, kept)
    _keep_the_database(catalog_database)

    with live_catalog(root, monkeypatch, **_ENV) as catalog_url, httpx.Client(base_url=catalog_url, timeout=60) as catalog:
        discarded = catalog.post(insert, content=_rows(3, 5), headers=_ARROW)
        assert discarded.status_code == 200, discarded.text

    shutil.rmtree(root)
    shutil.copytree(kept, root)
    _restore_the_database(catalog_database)

    with live_catalog(root, monkeypatch, **_ENV) as catalog_url, httpx.Client(base_url=catalog_url, timeout=60) as catalog:
        again = catalog.post(insert, content=_rows(10, 12), headers=_ARROW)
        assert again.status_code == 200, again.text
        assert discarded.json()["version"] == again.json()["version"]
        (first, second) = _inserts(bus)

        # The catalog's record of the second commit's announcement is lost: the reconcile announces it again from the
        # version log, under the id its door announced it under.
        with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
            superuser.execute("DELETE FROM rask.provenance WHERE event_id = %s", (second[0],))
            superuser.execute("DELETE FROM rask.events_owed WHERE event_id = %s", (second[0],))
        assert catalog_tick(catalog_url, commit_reconcile.tick).reannounced == 1
        catalog_tick(catalog_url, events_relay.tick)
        announced = _inserts(bus)

    assert (first != second, announced) == (True, [first, second, second]), (first, second, announced)


@pytest.mark.parametrize(
    "branch",
    [
        pytest.param(None, id="main"),
        # A branch's rows are keyed by its name and incarnation, which the reconcile must ask for as they were written.
        pytest.param("work", id="a-branch"),
    ],
)
def test_a_restore_older_than_the_horizon_announces_no_recorded_commit_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase, branch: str | None
) -> None:
    """A store restored with every manifest stamped at the restore, beside rows recorded hours before it: each version
    reads as young, and its row as older than the horizon, yet the catalog recorded every one of them."""
    from catalog.api import commit_reconcile

    bus = catalog_bus(monkeypatch)
    env = {**_ENV, "LANCE_COMMIT_RECONCILE_HORIZON_SECONDS": "3600"}
    root, kept = tmp_path / "catalog", tmp_path / "restore-point"
    insert = f"/v1/table/{_TABLE}/insert" + (f"?branch={branch}" if branch else "")
    with live_catalog(root, monkeypatch, **env) as catalog_url, httpx.Client(base_url=catalog_url, timeout=60) as catalog:
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post(f"/v1/table/{_TABLE}/create", content=_rows(0, 3), headers=_ARROW).status_code == 200
        if branch:
            assert catalog.post(f"/v1/table/{_TABLE}/branches/create", json={"name": branch}).status_code == 200
        assert catalog.post(insert, content=_rows(3, 5), headers=_ARROW).status_code == 200
    shutil.copytree(root, kept)
    _keep_the_database(catalog_database)

    # The restore writes every object anew, so the store stamps each at the restore; the rows keep their own times.
    shutil.rmtree(root)
    shutil.copytree(kept, root, copy_function=shutil.copy)
    _restore_the_database(catalog_database)
    with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
        superuser.execute("UPDATE rask.provenance SET recorded_at = recorded_at - interval '2 hours'")
    announced = len(bus.sent)

    with live_catalog(root, monkeypatch, **env) as catalog_url:
        reannounced = catalog_tick(catalog_url, commit_reconcile.tick).reannounced

    assert (reannounced, len(bus.sent)) == (0, announced)
