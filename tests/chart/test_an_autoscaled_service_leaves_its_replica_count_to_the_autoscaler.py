"""An autoscaled service's Deployment declares no replica count.

A rendered `replicas` is desired state, so Argo CD would set it back every time the autoscaler moved it.
"""

from tests.chart.chart_render import DEFAULT_ARGS, render


def test_an_autoscaled_service_takes_its_replica_bounds_from_the_autoscaler() -> None:
    bounds = ("--set", "autoscaling.catalogRows.minReplicas=3", "--set", "autoscaling.catalogRows.maxReplicas=4", "--set", "postgres.maxConnections=200")
    docs = render(*DEFAULT_ARGS, "--set", "autoscaling.enabled=true", "--set", "podDisruptionBudget.enabled=true", *bounds)

    scaled = {
        doc["spec"]["scaleTargetRef"]["name"]: (doc["spec"]["minReplicas"], doc["spec"]["maxReplicas"])
        for doc in docs
        if doc.get("kind") == "HorizontalPodAutoscaler"
    }
    replicas = {doc["metadata"]["name"]: doc["spec"].get("replicas") for doc in docs if doc.get("kind") == "Deployment"}
    budgets = {doc["metadata"]["name"] for doc in docs if doc.get("kind") == "PodDisruptionBudget" and doc["metadata"]["name"] in scaled}

    assert scaled == {"rask-catalog": (2, 3), "rask-catalog-rows": (3, 4)}
    assert {name: replicas[name] for name in scaled} == {"rask-catalog": None, "rask-catalog-rows": None}
    # Each autoscaler's floor is two pods or more, so a drain that took all would take the service down.
    assert budgets == {"rask-catalog", "rask-catalog-rows"}
