"""The doors that read or rewrite rows run in the rows pods, a second Deployment of the catalog's image.

One heavy request can then end only a rows pod for memory, never the pod that answers permission checks and commits.
"""

import subprocess
from typing import Any

import pytest

from tests.chart.chart_render import DEFAULT_ARGS, OBSERVABILITY_ARGS, PROD_ARGS, REPO, env_of, pod_template, render, render_chart_text, selects


def _pod(docs: tuple[dict, ...], name: str) -> dict[str, Any]:
    """The pod template of the Deployment `name`."""
    [template] = [doc["spec"]["template"] for doc in docs if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == name]
    return template


def _addresses(docs: tuple[dict, ...], template: dict[str, Any]) -> list[str]:
    """The `<service>.<namespace>.svc:<port>` of each Service that selects the pod."""
    return [
        f"{doc['metadata']['name']}.default.svc:{doc['spec']['ports'][0]['port']}"
        for doc in docs
        if doc.get("kind") == "Service" and selects({"matchLabels": doc["spec"]["selector"]}, template["metadata"]["labels"])
    ]


def test_the_rows_pods_are_the_catalog_with_memory_of_their_own_and_no_background_work() -> None:
    before = render(*DEFAULT_ARGS, *OBSERVABILITY_ARGS)
    # The least the render takes: 768 MiB and four times the 512 MiB of writes a rows pod admits at once.
    after = render(*DEFAULT_ARGS, *OBSERVABILITY_ARGS, "--set", "resources.catalogRows.limits.memory=2816Mi")
    front, rows = _pod(after, "rask-catalog"), _pod(after, "rask-catalog-rows")
    [front_container], [rows_container] = front["spec"]["containers"], rows["spec"]["containers"]
    told, rows_told = env_of(front_container), env_of(rows_container)

    assert (rows_container["resources"]["limits"]["memory"], rows_told["LANCE_MAX_CONCURRENT_WRITE_BYTES"]) == ("2816Mi", str(512 << 20))
    # A changed limit restarts only the pods it belongs to.
    assert front == _pod(before, "rask-catalog")

    differing = {name: (told.get(name), rows_told.get(name)) for name in told.keys() | rows_told.keys() if told.get(name) != rows_told.get(name)}
    [rows_address] = _addresses(after, rows)
    assert differing == {
        "LANCE_ROWS_ADDRESS": (rows_address, None),
        "LANCE_BACKGROUND_WORK": (None, "false"),
        "OTEL_SERVICE_NAME": ("catalog", "catalog-rows"),
        "RASK_DATABASE_POOL_SIZE": ("6", "5"),
    }
    assert {**front_container, "env": None, "resources": None} == {**rows_container, "env": None, "resources": None}
    identity = ("serviceAccountName", "automountServiceAccountToken", "securityContext", "volumes")
    assert {field: rows["spec"].get(field) for field in identity} == {field: front["spec"].get(field) for field in identity}


@pytest.mark.parametrize(
    ("value", "refusal"),
    [
        pytest.param(
            "resources.catalogRows.limits.memory=2815Mi",
            "raise resources.catalogRows.limits.memory (2815Mi) to at least 2816Mi, or lower catalog.maxConcurrentWriteBytes (536870912)",
            id="the-limit-does-not-hold-the-writes",
        ),
        pytest.param(
            "resources.catalogRows.limits.memory=4G",
            "resources.catalogRows.limits.memory (4G) must be a whole number of Mi or Gi",
            id="the-limit-is-in-another-unit",
        ),
        pytest.param(
            f"catalog.maxConcurrentWriteBytes={(256 << 20) - 1}",
            "raise catalog.maxConcurrentWriteBytes (268435455) to at least catalog.maxBodyBytes (268435456), or lower that",
            id="the-largest-body-is-never-admitted",
        ),
    ],
)
def test_rows_pods_that_could_not_hold_the_writes_they_admit_fail_the_render(value: str, refusal: str) -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_chart_text(REPO / "chart", *DEFAULT_ARGS, "--set", value)

    assert refusal in refused.value.stderr, refused.value.stderr[-600:]


def test_the_rows_pods_admit_only_the_catalog_and_reach_what_the_catalog_reaches() -> None:
    docs = render(*PROD_ARGS)
    policies = [doc for doc in docs if doc.get("kind") == "NetworkPolicy"]
    front, rows = (_pod(docs, name)["metadata"]["labels"] for name in ("rask-catalog", "rask-catalog-rows"))
    others = [t["metadata"]["labels"] for doc in docs if (t := pod_template(doc)) and t["metadata"]["labels"] not in (front, rows)]

    admitting = [
        (peer, rule.get("ports"))
        for policy in policies
        if "Ingress" in policy["spec"]["policyTypes"] and selects(policy["spec"]["podSelector"], rows)
        for rule in policy["spec"].get("ingress") or []
        for peer in rule.get("from") or [{}]
    ]
    [(peer, ports)] = admitting
    assert ports == [{"protocol": "TCP", "port": 2333}]
    assert peer.keys() == {"podSelector"}, f"a peer outside the release's own pods: {peer}"
    assert (selects(peer["podSelector"], front), [labels for labels in others if selects(peer["podSelector"], labels)]) == (True, [])

    outward = [policy for policy in policies if "Egress" in policy["spec"]["policyTypes"]]
    by_front, by_rows = ([p["metadata"]["name"] for p in outward if selects(p["spec"]["podSelector"], labels)] for labels in (front, rows))
    assert by_front
    assert by_rows == by_front
