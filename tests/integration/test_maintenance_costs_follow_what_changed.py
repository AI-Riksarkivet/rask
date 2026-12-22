"""What maintenance costs in requests to the store, as the estate and its tables grow.

The requests are counted by a proxy in front of the store, because the S3 clients inside Lance and pyarrow cannot be
observed from Python.
"""

import uuid
from collections import Counter
from datetime import datetime
from functools import partial
from typing import Any, cast

import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.database import Database
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.naming import UUID_PROPERTY
from maintenance.core.config import get_settings as maintenance_settings
from maintenance.services.audit import run_audit
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.table_pass import TableTask, run_table_pass
from tests.app_state import app_of
from tests.governed_catalog import ROWS
from tests.integration.catalog_and_maintenance import TwoServices, catalog_and_maintenance
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors
from tests.integration.store_requests import CountedStore, StoreRequest, counted


#: The most requests a pass may cost, with some room for a pylance that reads a little differently.
_PASS_CEILING = 80
#: The same for a table of 25 versions, which cost 101 when measured. Lance reads the manifest of every version it lists or
#: counts, so this part grows with the versions a table keeps.
_PASS_AT_25_VERSIONS = 160


class _IdleQueue:
    """A queue that holds the next pass and the next check of the tables in `scheduled`, and records what is added."""

    def __init__(self, scheduled: list[TableTask]) -> None:
        self._scheduled = scheduled
        self.queued: list[Task] = []
        self.checks: list[Task] = []

    async def held(self, area: str, kind: str) -> set[str]:
        return {table.uuid for table in self._scheduled} if area == "schedule" and kind in ("table", "orphans") else set()

    async def enqueue(self, task: Task) -> bool:
        self.queued.append(task)
        return True

    async def schedule_first(self, task: Task, at: datetime) -> bool:
        self.checks.append(task)
        return True


class _Estate:
    """A warehouse with one namespace, to which a test adds tables through the catalog."""

    def __init__(self, both: TwoServices, store: CountedStore, *, database: Database) -> None:
        self.both = both
        self.store = store
        self.database = database
        self.tables: list[TableTask] = []
        ok = both.catalog.post("/management/v1/projects", json={"id": "acme"})
        assert ok.status_code == 200, ok.text
        warehouse = f"wh-{uuid.uuid4().hex[:6]}"
        self.raw = f"{warehouse}$raw"
        for path, body in (
            ("/management/v1/warehouses", {"id": warehouse, "project": "acme"}),
            (f"/v1/namespace/{self.raw}/create", {}),
        ):
            answer = both.catalog.post(path, json=body)
            assert answer.status_code == 200, answer.text

    def grow(self, to: int) -> None:
        """Creates tables of three commits each until there are `to` tables."""
        while len(self.tables) < to:
            table = f"{self.raw}$t{len(self.tables)}"
            for door in ("create", "insert", "insert"):
                self._commit(table, door)
            described = self.both.catalog.post(f"/v1/table/{table}/describe", json={}).json()
            self.tables.append(TableTask(uuid=str(described["properties"][UUID_PROPERTY]), location=str(described["location"])))

    def crowd(self, warehouses: int, *, spared: set[int]) -> None:
        """Creates `warehouses` more warehouses, and sets a policy on every table except those in `spared`."""
        for _ in range(warehouses):
            answer = self.both.catalog.post("/management/v1/warehouses", json={"id": f"wh-{uuid.uuid4().hex[:6]}", "project": "acme"})
            assert answer.status_code == 200, answer.text
        for index in set(range(len(self.tables))) - spared:
            answer = self.both.catalog.post(f"/management/v1/table/{self.raw}$t{index}/policy/set", json={"retention_days": 30})
            assert answer.status_code == 200, answer.text

    def deepen(self, table: int, commits: int) -> None:
        for _ in range(commits):
            self._commit(f"{self.raw}$t{table}", "insert")

    def a_commits_pass(self, table: int) -> list[StoreRequest]:
        """Returns the store requests of the pass that follows one new commit. A first pass takes care of older commits."""
        self._pass(table)
        self._commit(f"{self.raw}$t{table}", "insert")
        self.store.taken()
        self._pass(table)
        return self.store.taken()

    def _commit(self, table: str, door: str) -> None:
        answer = self.both.catalog.post(f"/v1/table/{table}/{door}", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert answer.status_code == 200, answer.text

    def _pass(self, table: int) -> None:
        with catalog_doors(self.both.catalog):
            outcome = run_table_pass(self.tables[table], maintenance_settings(), database=self.database)
        assert [result.error for result in outcome.results] == [None], outcome

    def audited(self) -> list[StoreRequest]:
        """Returns the store requests of one hourly audit.

        The last table is missing from the queue, so the audit has to find it and queue its pass.
        """
        *scheduled, lost = self.tables
        queue = _IdleQueue(scheduled)
        self.store.taken()
        portal = self.both.maintenance.portal
        assert portal is not None, "the maintenance client was never entered"
        with catalog_doors(self.both.catalog):
            database = app_of(self.both.maintenance).state.database
            audit = partial(run_audit, maintenance_settings(), queue=cast(TaskQueue, queue), control=NoopControlEmitter(), database=database)
            out: dict[str, Any] = portal.call(audit)
        assert (out["unscheduled"], queue.queued) == ({"tables": 1, "trash": 0, "checks": 1}, [Task(kind="table", uuid=lost.uuid, location=lost.location)])
        return self.store.taken()

    def opened(self, seen: list[StoreRequest]) -> list[StoreRequest]:
        """Returns the requests in `seen` that read inside one of the tables."""
        keys = [table.location.removeprefix("s3://").split("/", 1) for table in self.tables]
        return [
            request
            for request in seen
            for bucket, key in keys
            if request.path.startswith(f"/{bucket}/{key}")
            or (request.path.rstrip("/") == f"/{bucket}" and request.query.get("prefix", [""])[0].startswith(key))
        ]


def test_a_commits_pass_costs_a_fixed_handful_and_an_idle_estate_opens_no_table(
    moto_url: str, monkeypatch: pytest.MonkeyPatch, maintenance_database: Database
) -> None:
    """A pass must not cost more because there are more tables, warehouses or policies. The hourly audit may cost one
    request more for each table."""
    with counted(moto_url) as store:
        env = {"MAINTENANCE_CATALOG_URL": CATALOG_URL, "MAINTENANCE_S3_ENDPOINT": store.url}
        # Maintenance runs without its periodic health check here, whose requests to the store would be counted too.
        with catalog_and_maintenance(moto_url, monkeypatch, env=env) as both:
            estate = _Estate(both, store, database=maintenance_database)
            estate.grow(4)
            small_pass, small_audit = estate.a_commits_pass(0), estate.audited()
            estate.grow(12)
            large_pass, large_audit = estate.a_commits_pass(4), estate.audited()
            # A table not measured before: the one measured above has one commit more by now, and costs more for it.
            estate.crowd(8, spared={5})
            crowded_pass = estate.a_commits_pass(5)
            estate.deepen(0, 8)
            estate.a_commits_pass(0)
            estate.deepen(0, 11)
            versions_25_pass = estate.a_commits_pass(0)

    assert len(large_pass) == len(small_pass) <= _PASS_CEILING, f"a commit's pass cost {len(small_pass)} requests at 4 tables and {len(large_pass)} at 12"
    grown = Counter((request.method, request.path) for request in crowded_pass) - Counter((request.method, request.path) for request in large_pass)
    assert len(crowded_pass) == len(large_pass), f"a commit's pass read {sorted(grown)} beside 8 more warehouses and 10 policies"
    assert len(versions_25_pass) <= _PASS_AT_25_VERSIONS, f"a commit's pass of a table of 25 versions cost {len(versions_25_pass)} requests"
    assert (estate.opened(small_audit), estate.opened(large_audit)) == ([], []), "the hourly audit read inside a table"
    assert len(large_audit) - len(small_audit) <= 12 - 4, f"the audit grew by {len(large_audit) - len(small_audit)} requests for 8 more tables"
