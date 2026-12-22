"""No workload in the chart takes a secret through its environment, by a `secretKeyRef` or as a literal value.

A secret reaches a pod as a mounted file or through the secret store; a literal one would also sit in the rendered
manifest and the release Secret.
"""

import re

import pytest

from tests.chart.chart_render import DEFAULT_ARGS, OBSERVABILITY_ARGS, PROD_ARGS, REPO, pod_template, render


#: What a template mints with `sha256sum | trunc 40` or `randAlphaNum 40`. The value is matched, since a variable named
#: for a token may hold the path of its file.
_MINTED_MATERIAL = re.compile(r"^(?:[0-9a-f]{40}|[A-Za-z0-9]{40})$")

_OVERLAYS = {
    "default": (*DEFAULT_ARGS, *OBSERVABILITY_ARGS),
    "auth-off": (*DEFAULT_ARGS, "--set", "auth.enabled=false"),
    "local": ("--set", "image.localImages=true", "-f", str(REPO / "deploy/values-local.yaml")),
    "production": PROD_ARGS,
}


def _secrets_in_env(docs: tuple[dict, ...]) -> list[str]:
    """Every pod env entry that carries a secret, as `<workload>/<container>: <var>`."""
    found: list[str] = []
    for doc in docs:
        template = pod_template(doc)
        if not template:
            continue
        spec = template.get("spec") or {}
        for container in (spec.get("containers") or []) + (spec.get("initContainers") or []):
            for env in container.get("env") or []:
                from_secret = "secretKeyRef" in (env.get("valueFrom") or {})
                value = env.get("value")
                minted = isinstance(value, str) and bool(_MINTED_MATERIAL.match(value))
                if from_secret or minted:
                    found.append(f"{doc['metadata']['name']}/{container['name']}: {env['name']}")
    return found


@pytest.mark.parametrize("overlay", list(_OVERLAYS))
def test_no_workload_takes_a_secret_through_env(overlay: str) -> None:
    assert _secrets_in_env(render(*_OVERLAYS[overlay])) == []
