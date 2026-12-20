"""Past its capacity the catalog refuses load with `Retry-After` rather than failing, and serves again once it passes (XC-244).

The mixed workload drives one catalog pod, pinned so its autoscaler does not add another, at a rising number of workers
(`RASK_LOAD_SATURATION_STEPS`, default 8, 16, 32 and 64; one pod reaches its 1-CPU limit at about 8, measured 2026-11-16,
XC-207), each step for `RASK_LOAD_STEP_SECONDS`. Then the drive stops, and a describe is asked every half second until five
in a row answer 200 in no more than twice the time an idle pod took, or :data:`RECOVERS_WITHIN` has passed.

What must hold:

- at the top step the catalog refused some load with `Retry-After` (the commit feed's seats, the write shed), so overload
  is answered by refusing rather than by queueing every caller until it times out;
- it served again within :data:`RECOVERS_WITHIN` of the drive's end, and no pod restarted;
- across every step, `load_checks.judged`'s properties: nothing lost or doubled.

Marker `load`, run only with `--load`.
"""

import os
import random
import statistics
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import byo_scenario as scenario
import commit_feed
import pytest
from load_checks import EDGE, GREPTIME, judged, noted, recorded, seeded
from load_drive import (
    Client,
    CpuWindow,
    Drive,
    Telemetry,
    Workload,
    catalog_scaled_to,
    drive,
    helm_revision,
    merged,
    report,
    restarts,
    telemetry,
)
from scratch_tenant import Tenant, provisioned


pytestmark = [pytest.mark.e2e, pytest.mark.load, pytest.mark.skipif(not scenario.LIVE, reason=scenario.REQUIRES)]

STEPS = [int(n) for n in os.environ.get("RASK_LOAD_SATURATION_STEPS", "8,16,32,64").split(",")]
STEP_SECONDS = float(os.environ.get("RASK_LOAD_STEP_SECONDS", "60"))
SEED_TABLES = 32
#: How long after the drive ends the pod must serve again. #909 asks for a stated time; this is that statement, and the
#: leg's report records the time measured against it.
RECOVERS_WITHIN = 60.0
#: Describes in a row that must each come within the bound for the pod to count as serving again.
IN_A_ROW = 5


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    if not EDGE:
        pytest.skip("RASK_E2E_EDGE_URL names no Gateway: the load is driven through the edge, as every client reaches it")
    yield from provisioned("load", grants=("writer",))


def _describe_seconds(workload: Workload, client: Client) -> tuple[int, float]:
    sample = workload.call("describe", client, random.Random(0), 0.0)  # noqa: S311 — which table is described does not matter
    return sample.status, sample.seconds


def _recovered_after(workload: Workload, client: Client, bound: float) -> float | None:
    """Seconds from now until :data:`IN_A_ROW` describes in a row answer 200 within ``bound``, or ``None`` past
    :data:`RECOVERS_WITHIN`."""
    begun = time.monotonic()
    streak = 0
    while (elapsed := time.monotonic() - begun) <= RECOVERS_WITHIN:
        status, seconds = _describe_seconds(workload, client)
        streak = streak + 1 if status == 200 and seconds <= bound else 0
        if streak == IN_A_ROW:
            return elapsed
        time.sleep(0.5)
    return None


def test_the_catalog_sheds_load_it_cannot_serve_and_serves_again_once_it_passes(tenant: Tenant) -> None:
    namespace = f"{tenant.namespace}$s{uuid.uuid4().hex[:4]}"
    tables = seeded(tenant.admin, tenant.job, namespace, SEED_TABLES)
    workload = Workload(namespace, tables)
    probe = Client(f"{EDGE}/api/catalog", tenant.job.bearer, tenant.job.principal)
    since = commit_feed.head(tenant.job)

    with catalog_scaled_to(1) as pods:
        idle = statistics.median(seconds for _, seconds in (_describe_seconds(workload, probe) for _ in range(10)))
        bound = max(2 * idle, 0.5)
        before = restarts(pods)
        steps: list[Drive] = []
        for workers in STEPS:
            clients = [Client(f"{EDGE}/api/catalog", tenant.job.bearer, tenant.job.principal) for _ in range(workers)]
            window = CpuWindow(pods)
            window.start()
            step = drive(workload, clients, seconds=STEP_SECONDS)
            cpu = window.stop()
            title = f"Saturation leg, {workers} workers on 1 catalog replica"
            read = (
                telemetry(GREPTIME, ended=datetime.now(UTC), seconds=step.seconds)
                if GREPTIME
                else Telemetry(unread=["every reading: LANCE_E2E_GREPTIME_URL names no store"])
            )
            recorded(title, step, report(title, step, cpu, read, revision=helm_revision()))
            steps.append(step)
        recovered = _recovered_after(workload, probe, bound)
        after = restarts(pods)

    served_again = "not within the bound" if recovered is None else f"after {recovered:.1f} s"
    noted(
        f"Recovery after the {STEPS[-1]}-worker step: an idle describe took {idle * 1000:.0f} ms, so the bound was {bound * 1000:.0f} ms; "
        f"{IN_A_ROW} describes in a row came within it {served_again} (allowed {RECOVERS_WITHIN:.0f} s).\n"
    )
    broken = judged(tenant.job, merged(steps), tables, since=since, restarted=(before, after))
    refused = [s for s in steps[-1].samples if s.status in (429, 503) and s.retry_after]
    if not refused:
        broken.append(f"at {STEPS[-1]} workers on one pod the catalog refused no load with Retry-After")
    if recovered is None:
        broken.append(f"the pod did not serve {IN_A_ROW} describes in a row within {bound * 1000:.0f} ms in the {RECOVERS_WITHIN:.0f} s after the drive")
    assert not broken, "\n".join(broken)
