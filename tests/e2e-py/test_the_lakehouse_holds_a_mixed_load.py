"""The lakehouse holds a mixed load of stock clients through the edge, and loses or doubles nothing under it (XC-244).

Many workers call the catalog's doors at once for a stated time, over many tables of a tenant of the run's own: describe,
list, vend, the commit feed, upstream and downstream, a create naming its run, and a stock pylance append committing
through `version/create` with its run and one input declared. The drive runs with the catalog at 1 replica, then at 2,
through the Gateway so both replicas take their share (`load_drive`). What must hold is `load_checks.judged`'s, and
each door's p99 under its ceiling (`load_checks.CEILINGS_MS`).

Marker `load`, run only when the run passes `--load`: the drive takes the estate's capacity for its duration and scales
the catalog. Against the deployed release: `make e2e-load` (`RASK_LOAD_SECONDS`, `RASK_LOAD_WORKERS` shorten a trial
drive; `RASK_LOAD_REPORT` names the file the numbers are appended to).
"""

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import byo_scenario as scenario
import commit_feed
import pytest
from load_checks import EDGE, GREPTIME, judged, over_ceilings, recorded, seeded
from load_drive import Client, CpuWindow, Telemetry, Workload, catalog_scaled_to, drive, helm_revision, report, restarts, telemetry
from scratch_tenant import Tenant, provisioned


pytestmark = [pytest.mark.e2e, pytest.mark.load, pytest.mark.skipif(not scenario.LIVE, reason=scenario.REQUIRES)]

#: How long each leg drives, and with how many workers: the owner's 10 minutes at 16 (2026-12-19).
SECONDS = float(os.environ.get("RASK_LOAD_SECONDS", "600"))
WORKERS = int(os.environ.get("RASK_LOAD_WORKERS", "16"))
#: Tables each leg starts with, each holding one create's rows at version 1.
SEED_TABLES = 32


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    if not EDGE:
        pytest.skip("RASK_E2E_EDGE_URL names no Gateway: the load is driven through the edge, as every client reaches it")
    yield from provisioned("load", grants=("writer",))


@pytest.mark.parametrize("replicas", [1, 2], ids=["one-replica", "two-replicas"])
def test_the_lakehouse_holds_a_mixed_load_and_loses_or_doubles_nothing(tenant: Tenant, replicas: int) -> None:
    namespace = f"{tenant.namespace}$r{replicas}{uuid.uuid4().hex[:4]}"
    tables = seeded(tenant.admin, tenant.job, namespace, SEED_TABLES)
    workload = Workload(namespace, tables)
    clients = [Client(f"{EDGE}/api/catalog", tenant.job.bearer, tenant.job.principal) for _ in range(WORKERS)]
    since = commit_feed.head(tenant.job)

    with catalog_scaled_to(replicas) as pods:
        before = restarts(pods)
        window = CpuWindow(pods)
        window.start()
        done = drive(workload, clients, seconds=SECONDS)
        cpu = window.stop()
        ended = datetime.now(UTC)
        after = restarts(pods)

    title = f"Mixed leg, {replicas} catalog replica{'s' if replicas > 1 else ''}"
    read = telemetry(GREPTIME, ended=ended, seconds=done.seconds) if GREPTIME else Telemetry(unread=["every reading: LANCE_E2E_GREPTIME_URL names no store"])
    recorded(title, done, report(title, done, cpu, read, revision=helm_revision()))

    broken = [*judged(tenant.job, done, tables, since=since, restarted=(before, after)), *over_ceilings(done)]
    assert not broken, "\n".join(broken)
