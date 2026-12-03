"""The stream Job declares the consumer each service binds to, and its retire phase removes only this release's own ([[XC-199]]).

A service takes its deliveries from a durable consumer it never creates: it binds by name to the one the stream Job
declared (`maintenance.services.queue_worker.Worker`), and a name the Job does not declare is a
lane that pulls nothing while its pod stays Ready. So the names the chart declares are held here to the names the
services' own code binds to, in every render that switches a lane on or off.

THE RETIRE PHASE SPARES WHAT THE DECLARE PHASE DECLARES, AND KNOWS ITS OWN BY A MARK ([[LH-127]]). It removes a consumer
the chart declares no longer, and it must never remove one the chart still declares, nor one another subscriber made on
the same streams. Both phases therefore take their consumers from one derivation, and every declared consumer carries
the mark the retire phase removes by: a consumer added to one phase and not the other, or declared without the mark,
fails here rather than on the estate. What the two scripts do on a real bus is the `nats-auth` lane's.
"""

import pytest

from maintenance.services import queue_wire
from tests.chart.chart_render import DEFAULT_ARGS, bus_consumers, containers, render, retired_consumers


QUEUE = {
    (queue_wire.TASKS_STREAM, queue_wire.TASK_CONSUMER),
    (queue_wire.SCHEDULES_STREAM, queue_wire.DUE_CONSUMER),
    (queue_wire.STORE_EVENTS_STREAM, queue_wire.STORE_EVENTS_CONSUMER),
}
ARRIVALS = (queue_wire.ARRIVALS_STREAM, queue_wire.ARRIVALS_CONSUMER)


@pytest.mark.parametrize(
    ("flags", "bound"),
    [
        pytest.param((), {ARRIVALS, *QUEUE}, id="every-lane"),
        pytest.param(("--set", "maintenance.arrivalEnabled=false"), QUEUE, id="no-write-event-lane"),
        # No lane binds a consumer: the retire phase still runs, and removes every consumer of the release's own.
        pytest.param(("--set", "maintenance.enabled=false"), set(), id="no-maintenance"),
    ],
)
def test_the_job_declares_the_consumers_the_services_bind_to_and_its_retire_phase_spares_exactly_those(
    flags: tuple[str, ...], bound: set[tuple[str, str]]
) -> None:
    docs = render(*DEFAULT_ARGS, *flags)

    declared = bus_consumers(docs)
    spared, mark = retired_consumers(docs)

    assert declared.keys() == bound
    assert spared == bound
    assert (mark, {key: config["metadata"] for key, config in declared.items()}) == (
        '"rask.dev/release":"rask"',
        {key: {"rask.dev/release": "rask"} for key in bound},
    )


def test_each_consumer_begins_where_its_first_declare_must_leave_it() -> None:
    """Where a consumer begins is fixed when it is first declared. The commit lane's begins at the events published from
    then on: a hint for every commit the stream still holds would hold a pass for every table at once. The work queue's
    begin at their streams' first message, since each holds work nobody has taken."""
    begins = {key: config["deliver_policy"] for key, config in bus_consumers(render(*DEFAULT_ARGS)).items()}

    assert begins == {ARRIVALS: "new", **dict.fromkeys(QUEUE, "all")}


def test_the_retire_phase_runs_once_the_sync_is_applied_under_either_reconciler() -> None:
    """A consumer removed while the revision before still serves stops a lane there with its pod Ready, so the retire
    phase waits for the sync: a post-upgrade hook to Helm and `PostSync` to Argo CD, where the declare phase is a
    manifest of the sync itself."""
    phases = {
        "retire" if "-nats-stream-retire-" in doc["metadata"]["name"] else "declare": doc["metadata"].get("annotations") or {}
        for doc in render(*DEFAULT_ARGS)
        if doc.get("kind") == "Job" and "-nats-stream-" in doc["metadata"]["name"]
    }

    assert {phase: (annotations.get("helm.sh/hook"), annotations.get("argocd.argoproj.io/hook")) for phase, annotations in phases.items()} == {
        "declare": (None, "Sync"),
        "retire": ("post-install,post-upgrade", "PostSync"),
    }


def test_a_store_the_release_runs_has_a_stream_to_publish_its_events_to_with_maintenance_off() -> None:
    """The development store publishes each object write on `store.events` as the bus user the release issues it whenever
    the store is on. With no stream behind the subject its publishes are refused and its own outbound queue fills, so the
    Job declares STORE_EVENTS (bounded by `maintenance.queue.storeEventsMaxBytes` and a week's age) for a store as well as
    for maintenance's lane, which alone binds a consumer to it."""
    scripts = " ".join(
        " ".join(str(arg) for arg in container.get("command") or [])
        for workload, _, container in containers(render(*DEFAULT_ARGS, "--set", "maintenance.enabled=false"))
        if workload.startswith("Job/rask-nats-stream-r")
    )

    assert "converge_stream STORE_EVENTS" in scripts
