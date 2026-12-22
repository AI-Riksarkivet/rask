"""Every Job the chart renders carries `activeDeadlineSeconds`.

`backoffLimit` counts failed pods and `ttlSecondsAfterFinished` reaps finished Jobs, so neither ends a pod that waits
forever on a dependency that never answers.
"""

from tests.chart.chart_render import OIDC_ARGS, render


_OVERLAY = ("--set", "image.localImages=true", "--set", "auth.enabled=true")


def test_every_job_has_a_deadline() -> None:
    """A pod that hangs for any reason, an image that never pulls included, would hold an install or upgrade open."""
    jobs = {doc["metadata"]["name"]: doc["spec"].get("activeDeadlineSeconds") for doc in render(*_OVERLAY, *OIDC_ARGS) if doc.get("kind") == "Job"}
    offenders = [name for name, deadline in jobs.items() if deadline is None]
    assert jobs, "the chart renders no Job, so this gate checks nothing"
    assert not offenders, (
        "these Jobs block on a dependency with no `activeDeadlineSeconds`, so a dependency that never "
        "answers leaves them Running forever — the container does not exit, so the pod does not fail, "
        "so `backoffLimit` never counts and `ttlSecondsAfterFinished` never applies:\n  " + "\n  ".join(sorted(offenders))
    )
