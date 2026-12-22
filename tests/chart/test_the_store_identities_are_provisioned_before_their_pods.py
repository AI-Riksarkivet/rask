"""The store identities a pod signs in with are provisioned before that pod starts, on an install and on an upgrade."""

import pytest

from tests.chart.chart_render import render


def _render(*extra: str) -> list[dict]:
    return list(render("--set-string", "auth.oidc.issuer=http://localhost:8080/dex", "--set", "image.localImages=true", *extra))


def _jobs(docs: list[dict]) -> dict[str, dict]:
    return {d["metadata"]["name"]: d for d in docs if d.get("kind") == "Job"}


@pytest.mark.parametrize("phase", ["install", "upgrade"])
def test_the_store_identities_are_provisioned_before_the_pods_that_use_them(phase: str) -> None:
    """The catalog cannot start until the provisioning Job has written the policy its token is granted.

    On an install the Job is a plain object: Helm runs post-install hooks only once every resource passes `--wait`, which
    the catalog cannot before the Job has run. On an upgrade it is a hook that runs before the new pods roll.
    """
    jobs = _jobs(_render(*(["--is-upgrade"] if phase == "upgrade" else [])))
    [provisioning] = [j for name, j in jobs.items() if "-object-store-provisioning" in name and "-object-store-provisioning-prune" not in name]
    hook = (provisioning["metadata"].get("annotations") or {}).get("helm.sh/hook")

    if phase == "install":
        assert hook is None, f"on install the provisioning Job is a {hook!r} hook; the catalog waits on it, so --wait deadlocks"
    else:
        assert hook is not None and "pre-upgrade" in hook, hook
