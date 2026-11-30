"""The catalog walks every claimed table more often than the reconciler's horizon, and the horizon lies inside the commit
topic's retention.

A version committed past every door files no entry for the reconcile tick, so only the walk counts it ([[XC-204]]), and
neither looks for a version older than `catalog.commitReconcile.horizonSeconds`. A walk period at or past the horizon
would let such a version age out unseen, so the render refuses it. A version is announced again only inside the horizon,
and a follower reads an announcement only while the commit topic's stream keeps it (`nats.streamMaxAgeSeconds`), so a
horizon at or past that retention would announce versions no follower could read the first announcement of any more;
the render refuses it too.
"""

import subprocess

import pytest

from tests.chart.chart_render import REPO, containers, env_of, render, render_chart_text


_BASE = ("--set", "image.localImages=true")


def test_the_catalog_is_told_the_walks_period_the_chart_declares() -> None:
    (catalog,) = [container for name, process, container in containers(render(*_BASE)) if f"{name}/{process}" == "Deployment/rask-catalog/catalog"]

    assert env_of(catalog)["LANCE_COMMIT_WALK_PERIOD_SECONDS"] == "3600"


@pytest.mark.parametrize(
    ("value", "refusal"),
    [
        pytest.param(
            "catalog.commitReconcile.walkPeriodSeconds=86400", "walkPeriodSeconds must be shorter than catalog.commitReconcile.horizonSeconds", id="walk"
        ),
        pytest.param("nats.streamMaxAgeSeconds=86400", "horizonSeconds must be shorter than nats.streamMaxAgeSeconds", id="stream-retention"),
    ],
)
def test_a_horizon_outside_its_bounds_fails_the_render(value: str, refusal: str) -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_chart_text(REPO / "chart", *_BASE, "--set", value)

    assert refusal in refused.value.stderr, refused.value.stderr[-600:]
