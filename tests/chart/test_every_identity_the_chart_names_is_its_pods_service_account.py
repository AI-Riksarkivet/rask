"""Every identity the chart names for a service is the subject of the ServiceAccount that service's pod runs as.

Under any other name a grant is held by no caller, and an event a service signs is refused by its verifier with nothing to
report the loss. Rendered outside the `default` namespace, so a subject with a hand-typed namespace cannot pass.
"""

import json

from tests.chart.chart_render import env_of, render


NAMESPACE = "lakehouse"
RENDERED = (
    "--namespace",
    NAMESPACE,
    "--set",
    "image.localImages=true",
    "--set",
    "auth.enabled=true",
    "--set",
    "maintenance.enabled=true",
    "--set",
    "maintenance.vendWriteCredentials=true",
)


def _subject(account: str) -> str:
    return f"kubernetes~system:serviceaccount:{NAMESPACE}:{account}"


def test_every_service_identity_is_the_subject_of_its_own_pods_service_account() -> None:
    docs = render(*RENDERED)
    accounts: dict[str, str] = {}
    named: list[tuple[str, str, str]] = []
    maintainers = ""
    for doc in docs:
        spec = (doc.get("spec") or {}).get("template", {}).get("spec") or {}
        name = doc.get("metadata", {}).get("name", "")
        if doc.get("kind") == "Deployment":
            accounts[name] = spec["serviceAccountName"]
            for container in spec["containers"]:
                env = env_of(container)
                named += [(name, key, env[key]) for key in ("RASK_SIGNING_IDENTITY", "MAINTENANCE_CATALOG_SERVICE_IDENTITY") if key in env]
                maintainers = env.get("LANCE_FGA_MAINTAINERS", maintainers)

    wrong = {f"{pod} {key}": value for pod, key, value in named if value != _subject(accounts[pod])}
    assert {key for _pod, key, _value in named} == {"RASK_SIGNING_IDENTITY", "MAINTENANCE_CATALOG_SERVICE_IDENTITY"}, f"the render names {named}"
    assert not wrong, f"identities that are not their pod's service-account subject: {wrong}"

    assert json.loads(maintainers) == [_subject(accounts["rask-maintenance-worker"])], f"the catalog grants the maintainer rung to {maintainers}"
