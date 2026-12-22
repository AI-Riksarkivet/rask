"""The stream Job declares the consumer each service binds to by name, and its retire phase removes only this release's own.

A service bound to a name the Job does not declare pulls nothing while its pod stays Ready. The retire phase removes the
consumers that carry the release's mark and are declared no longer, so another subscriber's on the same stream stays.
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
    """The commit lane begins at new events, since one for every commit the stream still holds would start a pass for every
    table at once. The work queues begin at their first message, which nobody has taken."""
    begins = {key: config["deliver_policy"] for key, config in bus_consumers(render(*DEFAULT_ARGS)).items()}

    assert begins == {ARRIVALS: "new", **dict.fromkeys(QUEUE, "all")}


def test_the_retire_phase_runs_once_the_sync_is_applied_under_either_reconciler() -> None:
    """A consumer removed while the previous revision still serves would stop its work there with the pod Ready."""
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
    """The development store publishes every object write whether or not maintenance reads them; with no stream to take them
    its own outbound queue fills."""
    scripts = " ".join(
        " ".join(str(arg) for arg in container.get("command") or [])
        for workload, _, container in containers(render(*DEFAULT_ARGS, "--set", "maintenance.enabled=false"))
        if workload.startswith("Job/rask-nats-stream-r")
    )

    assert "converge_stream STORE_EVENTS" in scripts
