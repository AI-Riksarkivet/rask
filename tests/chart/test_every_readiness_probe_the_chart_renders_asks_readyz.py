"""Every readiness probe the product chart renders asks `/readyz`, which answers 503 while a pod drains.

The catalog and the maintenance worker answer their probes on a separate port, since a probe on the serving port
waits behind a burst of requests.
"""

import pathlib
import sys

import pytest
from chart_render import containers, env_of


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))


def test_the_chart_probes_readiness_at_readyz_not_the_static_badge() -> None:
    from test_invariants import _rendered_docs  # noqa: PLC0415

    probed: dict[str, str] = {}
    for doc in _rendered_docs():
        if doc.get("kind") != "Deployment":
            continue
        name = doc["metadata"]["name"]
        for container in doc["spec"]["template"]["spec"].get("containers") or []:
            path = ((container.get("readinessProbe") or {}).get("httpGet") or {}).get("path")
            if path:
                probed[f"{name}/{container['name']}"] = path

    assert {"rask-catalog/catalog", "rask-console/console", "rask-issuer-mirror/mirror"} <= set(probed), (
        f"the walk found no probe on the lakehouse's services: {sorted(probed)}"
    )
    wrong = {workload: path for workload, path in probed.items() if path != "/readyz"}
    assert not wrong, (
        f"these readiness probes point somewhere other than /readyz: {wrong}; `/api/health` is a "
        f"static badge, so it answers 200 while the pod drains and the kubelet keeps sending traffic"
    )


@pytest.mark.parametrize(
    ("workload", "told_by"),
    [
        pytest.param("Deployment/rask-catalog/catalog", "LANCE_PROBES_PORT", id="catalog"),
        pytest.param("Deployment/rask-maintenance-worker/worker", "MAINTENANCE_WORKER_PORT", id="maintenance-worker"),
    ],
)
def test_a_lakehouse_service_is_probed_on_the_port_its_process_serves_its_probes_on(workload: str, told_by: str) -> None:
    from test_invariants import _rendered_docs  # noqa: PLC0415

    (container,) = [container for name, process, container in containers(tuple(_rendered_docs())) if f"{name}/{process}" == workload]
    ports = {port["name"]: port["containerPort"] for port in container["ports"]}

    probed = {container[probe]["httpGet"]["port"] for probe in ("startupProbe", "readinessProbe", "livenessProbe")}

    assert probed == {"probes"}
    assert str(ports["probes"]) == env_of(container)[told_by]
    assert ports["probes"] != ports.get("http")
