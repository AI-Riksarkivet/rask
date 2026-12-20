"""Many stock writers appending to one table at once lose or double nothing, and the table keeps taking writes (XC-244).

Every worker appends to the same table through stock pylance for a stated time, so each version is contested: a writer
that loses a commit's race plans again on the version that won (Lance's own retry, `rust/lance-table-runtime/src/commit/
retry.rs`), and the catalog hands it the table's turn for its retry (`catalog.services.commit_turns`). The catalog runs at
two replicas, the floor its autoscaler holds (`autoscaling.minReplicas`), pinned so a scale does not move the drive.

What must hold is `load_checks.judged`'s, with every answered append on its own version, and at least one append landed:
an append Lance gave up on after its retry budget is a refusal of load, but a table on which none landed took no write at
all. How many land, and how many are given up on, is the leg's measurement for `docs/load/`.

Marker `load`, run only with `--load`. `RASK_LOAD_CONTENTION_SECONDS` sets the drive's length.
"""

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import byo_scenario as scenario
import commit_feed
import pytest
from load_checks import EDGE, GREPTIME, judged, recorded, seeded
from load_drive import Client, CpuWindow, Telemetry, Workload, catalog_scaled_to, drive, helm_revision, report, restarts, telemetry
from scratch_tenant import Tenant, provisioned


pytestmark = [pytest.mark.e2e, pytest.mark.load, pytest.mark.skipif(not scenario.LIVE, reason=scenario.REQUIRES)]

SECONDS = float(os.environ.get("RASK_LOAD_CONTENTION_SECONDS", "180"))
WORKERS = int(os.environ.get("RASK_LOAD_WORKERS", "16"))
#: The catalog's replicas for the leg: its autoscaler's floor.
REPLICAS = 2


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    if not EDGE:
        pytest.skip("RASK_E2E_EDGE_URL names no Gateway: the load is driven through the edge, as every client reaches it")
    yield from provisioned("load", grants=("writer",))


def test_many_writers_on_one_table_lose_or_double_nothing_and_the_table_keeps_taking_writes(tenant: Tenant) -> None:
    namespace = f"{tenant.namespace}$c{uuid.uuid4().hex[:4]}"
    tables = seeded(tenant.admin, tenant.job, namespace, 1)
    workload = Workload(namespace, tables, mix={"append": 1})
    clients = [Client(f"{EDGE}/api/catalog", tenant.job.bearer, tenant.job.principal) for _ in range(WORKERS)]
    since = commit_feed.head(tenant.job)

    with catalog_scaled_to(REPLICAS) as pods:
        before = restarts(pods)
        window = CpuWindow(pods)
        window.start()
        done = drive(workload, clients, seconds=SECONDS)
        cpu = window.stop()
        ended = datetime.now(UTC)
        after = restarts(pods)

    title = f"Contention leg, {WORKERS} writers on one table, {REPLICAS} catalog replicas"
    read = telemetry(GREPTIME, ended=ended, seconds=done.seconds) if GREPTIME else Telemetry(unread=["every reading: LANCE_E2E_GREPTIME_URL names no store"])
    recorded(title, done, report(title, done, cpu, read, revision=helm_revision()))

    broken = judged(tenant.job, done, tables, since=since, restarted=(before, after))
    if not done.commits:
        broken.append(f"no append landed on the table in {done.seconds:.0f} s: {len(done.abandoned)} were given up on")
    assert not broken, "\n".join(broken)
