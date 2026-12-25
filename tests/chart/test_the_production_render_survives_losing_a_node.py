"""Every serving workload the production render runs survives losing one node, a drain included.

`DoNotSchedule` because `ScheduleAnyway` may still put both replicas on one node. `Honor` keeps a tainted node, such as a
control plane, from counting as a place to spread to: a surge pod would otherwise wait for it forever.
"""

from tests.chart.chart_render import PROD_ARGS, render, selects


def test_every_serving_workload_runs_on_two_nodes_and_keeps_one_through_a_drain() -> None:
    docs = render(*PROD_ARGS, "--set", "maintenance.worker.replicas=3")
    budgets = [doc["spec"] for doc in docs if doc.get("kind") == "PodDisruptionBudget"]
    # An autoscaled Deployment names no count: its floor is its autoscaler's.
    floors = {doc["spec"]["scaleTargetRef"]["name"]: doc["spec"]["minReplicas"] for doc in docs if doc.get("kind") == "HorizontalPodAutoscaler"}

    found = {}
    for doc in docs:
        if doc.get("kind") != "Deployment" or str(doc["metadata"].get("labels", {}).get("helm.sh/chart", "")).startswith("openfga"):
            continue
        pod = doc["spec"]["template"]
        labels = pod["metadata"]["labels"]
        found[doc["metadata"]["name"]] = (
            doc["spec"].get("replicas", floors.get(doc["metadata"]["name"])),
            [budget["minAvailable"] for budget in budgets if selects(budget["selector"], labels)],
            [
                (rule["topologyKey"], rule["whenUnsatisfiable"], rule.get("nodeTaintsPolicy"), selects(rule["labelSelector"], labels))
                for rule in pod["spec"].get("topologySpreadConstraints", [])
            ],
        )

    spread = [("kubernetes.io/hostname", "DoNotSchedule", "Honor", True)]
    assert found == {
        "rask-catalog": (2, [1], spread),
        "rask-catalog-rows": (2, [1], spread),
        "rask-console": (2, [1], spread),
        "rask-maintenance-worker": (3, [1], spread),
    }
