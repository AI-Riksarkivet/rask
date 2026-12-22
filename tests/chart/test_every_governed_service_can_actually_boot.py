"""A service that refuses to boot unauthenticated is told, with `auth.enabled` on and off, that sign-in is on or that
running without it is accepted. Told neither, it would crash-loop.
"""

import pathlib
import sys

import pytest


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_invariants import _rendered_docs  # noqa: E402


#: Either lets a governed service start.
SATISFIES = ("RASK_OIDC_ENABLED", "RASK_INSECURE_ALLOW_UNAUTHENTICATED")
#: The services whose boot calls `assert_authentication_configured`; one wired to it joins the list.
REFUSE_TO_BOOT_UNAUTHENTICATED = ("catalog",)


def _deployments_of(service: str, docs: list[dict]) -> list[dict]:
    """The Deployments whose name carries the service's."""
    return [d for d in docs if d.get("kind") == "Deployment" and service in d["metadata"]["name"]]


@pytest.mark.parametrize("auth_enabled", ["true", "false"])
def test_every_such_service_is_given_an_answer_by_the_chart(auth_enabled: str) -> None:
    docs = _rendered_docs(f"auth.enabled={auth_enabled}")
    unanswered: list[str] = []

    for service in REFUSE_TO_BOOT_UNAUTHENTICATED:
        deployments = _deployments_of(service, docs)
        assert deployments, f"{service} renders no Deployment"
        for deployment in deployments:
            env = {e["name"]: e.get("value") for container in deployment["spec"]["template"]["spec"]["containers"] for e in (container.get("env") or [])}
            if not any(env.get(name) == "true" for name in SATISFIES):
                unanswered.append(deployment["metadata"]["name"])

    assert not unanswered, (
        f"with auth.enabled={auth_enabled} these Deployments render NEITHER {SATISFIES[0]} nor "
        f"{SATISFIES[1]}, so their boot assertion refuses and they crash-loop: {sorted(unanswered)}"
    )
