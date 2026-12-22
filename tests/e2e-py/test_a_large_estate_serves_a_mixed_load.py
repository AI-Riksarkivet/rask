"""An estate of many tenants and tables serves a mixed load and its listings within their time bounds, and loses nothing.

The rask operator makes the tenants from declared resources and must finish within its recheck period. Run only with
`--load`; `RASK_LOAD_SIZE_TENANTS`, `RASK_LOAD_SIZE_TABLES_EACH` and `RASK_LOAD_SIZE_SECONDS` shrink a trial.
"""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import byo_scenario as scenario
import commit_feed
import declared_tenants
import pytest
import tenants
from load_checks import EDGE, GREPTIME, TimedRead, judged, noted, over_ceilings, recorded, seeded, timed_reads
from load_drive import MIX, Client, CpuWindow, Telemetry, Workload, catalog_scaled_to, drive, helm_revision, report, restarts, telemetry
from pydantic import BaseModel, ConfigDict
from scratch_tenant import Tenant


pytestmark = [pytest.mark.e2e, pytest.mark.load, pytest.mark.skipif(not scenario.LIVE, reason=scenario.REQUIRES)]

TENANTS = int(os.environ.get("RASK_LOAD_SIZE_TENANTS", "100"))
TABLES_EACH = int(os.environ.get("RASK_LOAD_SIZE_TABLES_EACH", "20"))
SECONDS = float(os.environ.get("RASK_LOAD_SIZE_SECONDS", "300"))
WORKERS = int(os.environ.get("RASK_LOAD_WORKERS", "16"))
#: The floor of the catalog's autoscaler.
REPLICAS = 2
#: How many tenants are set up, and deleted, at once.
AT_ONCE = 8
#: The p95 bound in milliseconds of a read made while nothing else runs: half the ceiling under load.
QUIET_BOUND_MS = 2_000
#: The operator's recheck period (`recheckSeconds` in operator/charts/rask-operator). A recheck asks the catalog less than
#: the first pass does, so a first pass within one period shows that every later one fits too.
OPERATOR_BOUND_SECONDS = float(os.environ.get("RASK_LOAD_OPERATOR_RECHECK_SECONDS", "300"))
#: How long to wait for the operator at most. It is longer than the bound, so that a slow pass is still measured.
OPERATOR_WAIT_SECONDS = 3 * OPERATOR_BOUND_SECONDS


class Estate(BaseModel):
    """The tenants, the tables of the first one, which the load drives, and how long the operator took to converge them."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    tenants: list[Tenant]
    tables: list[str]
    converged: declared_tenants.Timed

    @property
    def driven(self) -> Tenant:
        return self.tenants[0]


def _seeded(tenant: Tenant) -> list[str]:
    tenant.furnish()
    return seeded(tenant.admin, tenant.job, f"{tenant.namespace}$z", TABLES_EACH)


def _reads(project: str) -> list[TimedRead]:
    """The reads whose cost grows with the estate, and those the operator's recheck makes for `project`."""
    return [
        TimedRead(door="list warehouses", path="/v1/namespace/$/list", params={"limit": 1000}, bound_ms=QUIET_BOUND_MS),
        TimedRead(door="list projects", path="/management/v1/projects", bound_ms=QUIET_BOUND_MS),
        TimedRead(door="maintenance due list", path="/management/v1/maintenance/due", params={"limit": 1000}, bound_ms=QUIET_BOUND_MS),
        TimedRead(door="recheck: read project", path=f"/management/v1/projects/{project}", bound_ms=QUIET_BOUND_MS),
        TimedRead(door="recheck: project admins", path=f"/management/v1/projects/{project}/members", bound_ms=QUIET_BOUND_MS),
        TimedRead(door="recheck: read warehouse", path=f"/management/v1/warehouses/{project}", bound_ms=QUIET_BOUND_MS),
    ]


def _within_bound(what: str, timed: declared_tenants.Timed) -> list[str]:
    """The failure to report when the operator did not finish within its recheck period, or an empty list.

    `what` is the verb for the message, `converged` or `released`.
    """
    if timed.unfinished:
        return [f"the operator had not {what} {len(timed.unfinished)} resources after {timed.seconds:.0f} s: {timed.unfinished[:10]}"]
    if timed.seconds > OPERATOR_BOUND_SECONDS:
        return [f"the operator {what} {2 * TENANTS} resources in {timed.seconds:.0f} s, past its recheck period of {OPERATOR_BOUND_SECONDS:.0f} s"]
    return []


@pytest.fixture(scope="module")
def estate() -> Iterator[Estate]:
    if not EDGE:
        pytest.skip("RASK_E2E_EDGE_URL names no Gateway: the load is driven through the edge, as every client reaches it")
    made = [Tenant("load", grants=("writer",)) for _ in range(TENANTS)]
    for tenant in made:
        tenants.record(tenant.project)
    try:
        declared_tenants.declare([t.project for t in made], admin=made[0].admin.principal)
        converged = declared_tenants.until_ready(2 * TENANTS, within=OPERATOR_WAIT_SECONDS)
        assert not converged.unfinished, "\n".join(_within_bound("converged", converged))
        with ThreadPoolExecutor(max_workers=AT_ONCE) as pool:
            tables = list(pool.map(_seeded, made))
        yield Estate(tenants=made, tables=tables[0], converged=converged)
    finally:
        released = declared_tenants.release(within=OPERATOR_WAIT_SECONDS)
        noted(f"The operator released {2 * TENANTS} tenant resources in {released.seconds:.0f} s.")
        with ThreadPoolExecutor(max_workers=AT_ONCE) as pool:
            left = [failure for failures in pool.map(Tenant.tear_down, made) for failure in failures]
        assert not left, f"{len(left)} parts of the seeded estate were not removed: {left[:10]}"
        assert not (slow := _within_bound("released", released)), slow[0]


def test_a_large_estate_serves_a_mixed_load_and_its_listings_within_their_bounds(estate: Estate) -> None:
    tenant = estate.driven
    workload = Workload(f"{tenant.namespace}$z", estate.tables, mix={**MIX, "warehouses": 10})
    clients = [Client(f"{EDGE}/api/catalog", tenant.job.bearer, tenant.job.principal) for _ in range(WORKERS)]
    since = commit_feed.head(tenant.job)

    with catalog_scaled_to(REPLICAS) as pods:
        before = restarts(pods)
        window = CpuWindow(pods)
        window.start()
        done = drive(workload, clients, seconds=SECONDS)
        cpu = window.stop()
        ended = datetime.now(UTC)
        quiet, slow = timed_reads(tenant.admin, _reads(tenant.project))
        after = restarts(pods)

    title = f"Size leg, {TENANTS} tenants and {TENANTS * TABLES_EACH} tables, {REPLICAS} catalog replicas"
    read = telemetry(GREPTIME, ended=ended, seconds=done.seconds) if GREPTIME else Telemetry(unread=["every reading: LANCE_E2E_GREPTIME_URL names no store"])
    recorded(title, done, report(title, done, cpu, read, revision=helm_revision()))
    noted(f"The operator converged {2 * TENANTS} tenant resources in {estate.converged.seconds:.0f} s.")
    noted(f"Quiet reads on the seeded estate, as the estate admin:\n\n{quiet}")

    broken = [
        *judged(tenant.job, done, estate.tables, since=since, restarted=(before, after)),
        *over_ceilings(done),
        *slow,
        *_within_bound("converged", estate.converged),
    ]
    assert not broken, "\n".join(broken)
