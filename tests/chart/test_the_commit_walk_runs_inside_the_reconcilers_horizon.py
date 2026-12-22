"""The render holds the catalog's walk over its tables inside the reconcile horizon, and the horizon inside the retention
of the commit stream.

Only the walk finds a version committed past every door, and it looks no further back than the horizon, so a longer
period would let such a version go unseen. A horizon past the stream's retention would announce a version again after its
first announcement was gone.
"""

import subprocess

import pytest

from tests.chart.chart_render import REPO, containers, env_of, render, render_chart_text


_BASE = ("--set", "image.localImages=true")


def test_the_catalog_is_told_the_walks_period_the_chart_declares() -> None:
    (catalog,) = [
        container
        for name, process, container in containers(render(*_BASE, "--set", "catalog.commitReconcile.walkPeriodSeconds=1800"))
        if f"{name}/{process}" == "Deployment/rask-catalog/catalog"
    ]

    assert env_of(catalog)["LANCE_COMMIT_WALK_PERIOD_SECONDS"] == "1800"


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
