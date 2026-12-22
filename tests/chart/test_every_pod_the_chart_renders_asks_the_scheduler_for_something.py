"""Every container the chart renders declares requests or limits, those of Jobs and init containers included.

A namespace with a ResourceQuota rejects a pod whose containers declare none, so an unbounded bootstrap Job would keep the
release from converging.
"""

import pytest

from tests.chart.chart_render import PROD_ARGS, render


_DEFAULT_ARGS = ["--set", "image.localImages=true", "--set", "objectStore.enabled=true"]


def _render(*extra: str) -> list[dict]:
    return list(render(*extra))


def _pod_specs(docs: list[dict]) -> list[tuple[str, dict]]:
    """`("<Kind>/<name>", podSpec)` for every workload shape the chart renders."""
    found: list[tuple[str, dict]] = []
    for doc in docs:
        kind = doc.get("kind")
        name = doc.get("metadata", {}).get("name", "?")
        if kind in {"Deployment", "StatefulSet", "DaemonSet", "Job"}:
            found.append((f"{kind}/{name}", doc["spec"]["template"]["spec"]))
        elif kind == "CronJob":
            found.append((f"{kind}/{name}", doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]))
    return found


def _unbounded(docs: list[dict]) -> list[str]:
    """Every container, init containers included, that declares neither a request nor a limit."""
    bare: list[str] = []
    for where, spec in _pod_specs(docs):
        for key in ("initContainers", "containers"):
            for container in spec.get(key) or []:
                resources = container.get("resources") or {}
                if not (resources.get("requests") or resources.get("limits")):
                    suffix = " [init]" if key == "initContainers" else ""
                    bare.append(f"{where}/{container['name']}{suffix}")
    return bare


_OVERLAYS = {
    "default": _DEFAULT_ARGS,
    "prod": [*PROD_ARGS],
}


@pytest.mark.parametrize("overlay", sorted(_OVERLAYS))
def test_no_container_asks_the_scheduler_for_nothing(overlay: str) -> None:
    bare = _unbounded(_render(*_OVERLAYS[overlay]))

    assert not bare, (
        f"the {overlay} overlay renders unbounded containers {bare} — under a namespace ResourceQuota "
        "every one of those pods is REJECTED at admission, and the ones here are the bootstrap Jobs the "
        "release needs to converge"
    )
