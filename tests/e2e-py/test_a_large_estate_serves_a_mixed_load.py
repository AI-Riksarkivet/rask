"""An estate of many tenants and tables serves a mixed load, its listings and maintenance's due list within stated bounds,
the operator converges and releases its tenants within one recheck period, and nothing is lost or doubled (XC-244).

The leg declares :data:`TENANTS` scratch tenants to the rask operator as a team declares its own (`declared_tenants`: a
project and a warehouse with its own bucket each, in the namespace the estate's operator watches for `load-*` ids) and
times until the operator holds every one Ready. A recheck asks the catalog a subset of what a first reconcile asks, its
reads alone (`operator/internal/controller`: `ReadProject`, `Members`, `ReadWarehouse`), so a first pass over the estate
within :data:`OPERATOR_BOUND_SECONDS`, the operator's recheck period, bounds the pass each period makes. The dev estate's
operator exports no telemetry, so the pass is timed by the resources' own Ready conditions.

The leg then seeds :data:`TABLES_EACH` tables in each tenant through the catalog's doors (the owner's 100 tenants and 2,000
tables in all, 2026-12-19) and drives the mixed workload against one of them, with the warehouse listing in the mix, at the
catalog's autoscaler floor of two replicas. On the quiet estate it asks as the estate admin each read whose cost grows with
the estate (:func:`_reads`), the three the operator's recheck makes among them. Every tenant is released by the operator
and then ended at the catalog's doors afterwards, whatever the drive did; a remnant fails the leg.

What must hold is `load_checks.judged`'s, each door's p99 under its ceiling (`load_checks.CEILINGS_MS`), each quiet read's
p95 under its bound, and the operator's convergence and release each within :data:`OPERATOR_BOUND_SECONDS`.

Marker `load`, run only with `--load`. `RASK_LOAD_SIZE_TENANTS`, `RASK_LOAD_SIZE_TABLES_EACH` and `RASK_LOAD_SIZE_SECONDS`
shrink a trial.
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
REPLICAS = 2
#: How many tenants are furnished, seeded and ended at once.
AT_ONCE = 8
#: The p95 bound of each quiet read, in milliseconds: the read doors' load ceiling halved, since nothing else is asking.
QUIET_BOUND_MS = 2_000
#: The operator's recheck period (`recheckSeconds` in operator/charts/rask-operator): every declaration is converged,
#: and every one let go, within one period.
OPERATOR_BOUND_SECONDS = float(os.environ.get("RASK_LOAD_OPERATOR_RECHECK_SECONDS", "300"))
#: How long the leg waits on the operator at most, past its bound, so a slow pass is measured rather than cut off.
OPERATOR_WAIT_SECONDS = 3 * OPERATOR_BOUND_SECONDS


class Estate(BaseModel):
    """The seeded tenants, the tables of the one the drive runs against, and how long the operator took to converge them."""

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
    """The reads whose cost grows with the estate, and the operator's recheck of ``project`` and its warehouse."""
    return [
        TimedRead(door="list warehouses", path="/v1/namespace/$/list", params={"limit": 1000}, bound_ms=QUIET_BOUND_MS),
        TimedRead(door="list projects", path="/management/v1/projects", bound_ms=QUIET_BOUND_MS),
        TimedRead(door="maintenance due list", path="/management/v1/maintenance/due", params={"limit": 1000}, bound_ms=QUIET_BOUND_MS),
        TimedRead(door="recheck: read project", path=f"/management/v1/projects/{project}", bound_ms=QUIET_BOUND_MS),
        TimedRead(door="recheck: project admins", path=f"/management/v1/projects/{project}/members", bound_ms=QUIET_BOUND_MS),
        TimedRead(door="recheck: read warehouse", path=f"/management/v1/warehouses/{project}", bound_ms=QUIET_BOUND_MS),
    ]


def _within_bound(what: str, timed: declared_tenants.Timed) -> list[str]:
    """What is wrong with the operator having ``what`` the tenant resources as ``timed`` says; nothing when it finished
    every one within its recheck period."""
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
