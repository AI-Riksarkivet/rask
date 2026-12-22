"""Every probe path the chart configures for a uvicorn app is one the app serves under the environment the chart gives it.

The apps are read off the render. Each is imported in a process of its own, since importing one builds its settings and
instruments the process.
"""

import json
import os
import pathlib
import re
import subprocess
import sys

import pytest


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_invariants import _first_party_deployments, _rendered_docs  # noqa: E402


#: `module.path:attribute`, the form uvicorn takes and the chart writes.
_TARGET = re.compile(r"^[\w.]+:\w+$")

#: This process's own configuration, kept from the child.
_SCRUB = ("RASK_", "LANCE_", "OTEL_")

_CHILD = """
import importlib, json, sys

target = sys.argv[1]
module, _, attr = target.partition(":")
obj = getattr(importlib.import_module(module), attr)
app = obj() if not hasattr(obj, "openapi") else obj
json.dump(sorted(app.openapi()["paths"]), sys.stdout)
"""


def _env_for(docs: list[dict], container: dict) -> dict[str, str]:
    """The environment the chart hands this container, ConfigMap references resolved."""
    env: dict[str, str] = {}
    for ref in container.get("envFrom") or []:
        name = (ref.get("configMapRef") or {}).get("name")
        source = next((d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == name), None)
        if source:
            env.update({k: str(v) for k, v in (source.get("data") or {}).items()})
    for entry in container.get("env") or []:
        # A `valueFrom` cannot be resolved from a render, and never decides where a route mounts.
        env[entry["name"]] = str(entry["value"]) if "value" in entry else "rendered-placeholder"
    return env


def _uvicorn_apps() -> list[tuple[str, str, dict]]:
    """(deployment/container, import target, chart env) for every HTTP-probed first-party app."""
    docs = _rendered_docs()
    found = []
    for doc in _first_party_deployments(docs):
        for container in doc["spec"]["template"]["spec"].get("containers") or []:
            probes = [container.get(k) for k in ("startupProbe", "livenessProbe", "readinessProbe")]
            paths = sorted({(p or {}).get("httpGet", {}).get("path") for p in probes} - {None})
            if not paths:
                continue
            argv = [*(container.get("command") or []), *(container.get("args") or [])]
            target = next((a for a in argv if _TARGET.match(a)), None)
            if target is None:
                continue  # not a Python app this can import
            found.append((f"{doc['metadata']['name']}/{container['name']}", target, {"paths": paths, "env": _env_for(docs, container)}))
    return found


_APPS = _uvicorn_apps()

assert _APPS, "no importable HTTP-probed app was found in the render — this gate would pass vacuously"


def _served_paths(name: str, target: str, chart_env: dict[str, str]) -> set[str]:
    """Import the app in a child process under the chart's env and return what it mounts."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(_SCRUB)}
    env.update(chart_env)
    # No collector runs here, and a live exporter would retry an export on the way out.
    env.update({"OTEL_SDK_DISABLED": "true", "OTEL_TRACES_EXPORTER": "none", "OTEL_METRICS_EXPORTER": "none", "OTEL_LOGS_EXPORTER": "none"})

    result = subprocess.run([sys.executable, "-c", _CHILD, target], capture_output=True, text=True, env=env, timeout=180, check=False)
    assert result.returncode == 0, f"{name}: `{target}` does not import under the env the chart gives it:\n{result.stderr[-1500:]}"
    return set(json.loads(result.stdout))


@pytest.mark.parametrize(("name", "target", "spec"), _APPS, ids=[a[0] for a in _APPS])
def test_every_probe_path_the_chart_configures_is_actually_served(name: str, target: str, spec: dict) -> None:
    served = _served_paths(name, target, spec["env"])
    missing = sorted(set(spec["paths"]) - served)
    assert not missing, f"{name}: the kubelet probes {missing}, which `{target}` does not serve (it serves {sorted(served)[:8]}…)"
