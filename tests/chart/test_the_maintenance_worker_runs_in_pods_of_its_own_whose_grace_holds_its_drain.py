"""Maintenance's worker is its only workload, in pods whose grace period holds preStop, the drain and the teardown.

A stopping worker lets its running pass finish for `maintenance.queue.drainSeconds`. It takes all its work off the bus, so
no Service selects its pods.
"""

import pytest
import yaml

from maintenance.core.config import MaintenanceSettings
from tests.chart.chart_render import DEFAULT_ARGS, REPO, render, selects


@pytest.mark.parametrize(
    "moved",
    [
        pytest.param({}, id="the-shipped-lifecycle"),
        pytest.param(
            {"terminationGracePeriodSeconds": 61, "maintenanceTerminationGracePeriodSeconds": 97, "preStopSeconds": 3, "teardownSeconds": 7},
            id="every-lifecycle-number-moved",
        ),
    ],
)
def test_the_worker_runs_in_pods_of_its_own_with_a_grace_that_holds_its_drain(moved: dict[str, int]) -> None:
    """The pods also spread over the nodes, take a resources tier of their own, and are told a time bound for each kind of
    long task."""
    lifecycle = {**yaml.safe_load((REPO / "chart" / "values.yaml").read_text())["lifecycle"], **moved}
    docs = render(
        *DEFAULT_ARGS,
        *("--set", "maintenance.queue.drainSeconds=60", "--set", "resources.maintenanceWorker.requests.memory=333Mi"),
        *("--set", "maintenance.queue.auditMaxSeconds=1234", "--set", "maintenance.queue.scanMaxSeconds=4321"),
        *(arg for key, value in moved.items() for arg in ("--set", f"lifecycle.{key}={value}")),
    )

    workloads = {
        doc["metadata"]["name"]: doc["spec"]["template"] for doc in docs if doc.get("kind") == "Deployment" and "maintenance" in doc["metadata"]["name"]
    }

    assert list(workloads) == ["rask-maintenance-worker"]
    worker = workloads["rask-maintenance-worker"]
    process = worker["spec"]["containers"][0]
    env = {entry["name"]: entry.get("value") for entry in process["env"]}
    grace = worker["spec"]["terminationGracePeriodSeconds"]
    pre_stop = int(" ".join(process["lifecycle"]["preStop"]["exec"]["command"]).rsplit(" ", 1)[-1])
    selecting = [
        doc["metadata"]["name"]
        for doc in docs
        if doc.get("kind") == "Service" and selects({"matchLabels": doc["spec"].get("selector") or {"none": "none"}}, worker["metadata"]["labels"])
    ]
    assert process["args"][-3:] == ["python", "-m", "maintenance.worker"]
    assert selecting == []
    assert [selects(rule["labelSelector"], worker["metadata"]["labels"]) for rule in worker["spec"]["topologySpreadConstraints"]] == [True]
    assert process["resources"]["requests"]["memory"] == "333Mi"
    bounds = MaintenanceSettings(
        s3_bucket="b",
        audit_max_seconds=int(env["MAINTENANCE_AUDIT_MAX_SECONDS"]),
        scan_max_seconds=int(env["MAINTENANCE_SCAN_MAX_SECONDS"]),
        orphan_check_max_seconds=int(env["MAINTENANCE_ORPHAN_CHECK_MAX_SECONDS"]),
    ).max_seconds_by_kind
    assert bounds == {"audit": 1234, "scan": 4321, "orphans": 1800}
    assert (grace, pre_stop) == (int(lifecycle["maintenanceTerminationGracePeriodSeconds"]), int(lifecycle["preStopSeconds"]))
    assert pre_stop + int(env["MAINTENANCE_DRAIN_SECONDS"]) < grace - int(lifecycle["teardownSeconds"])
    assert str(process["ports"][0]["containerPort"]) == env["MAINTENANCE_WORKER_PORT"]
    assert (env["MAINTENANCE_ARRIVAL_ENABLED"], process["livenessProbe"]["httpGet"]["path"], process["readinessProbe"]["httpGet"]["path"]) == (
        "true",
        "/livez",
        "/readyz",
    )
