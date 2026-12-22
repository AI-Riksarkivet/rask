"""The render refuses a write cap under which the catalog's writers could hold every request thread.

Each admitted write holds a thread while it commits, `COMMIT_TURN_THREAD_WAITERS` more may wait for a commit turn, and
every read needs one too.
"""

import subprocess

import pytest

from catalog.core.config import COMMIT_TURN_THREAD_WAITERS
from tests.chart.chart_render import REPO, containers, env_of, render, render_chart_text


_BASE = ("--set", "image.localImages=true")


def test_a_write_cap_that_with_the_turn_waiters_reaches_the_pool_fails_the_render() -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_chart_text(
            REPO / "chart",
            *_BASE,
            "--set",
            "services.catalog.requestThreads=24",
            "--set",
            f"catalog.maxConcurrentWrites={24 - COMMIT_TURN_THREAD_WAITERS}",
            "--set",
            "postgres.maxConnections=200",
        )

    assert "must stay below services.catalog.requestThreads" in refused.value.stderr, refused.value.stderr[-600:]


def test_the_catalog_is_told_its_thread_pool_and_the_largest_write_cap_below_it() -> None:
    largest = str(30 - COMMIT_TURN_THREAD_WAITERS - 1)

    rendered = render(
        *_BASE, "--set", "services.catalog.requestThreads=30", "--set", f"catalog.maxConcurrentWrites={largest}", "--set", "postgres.maxConnections=200"
    )

    (catalog,) = [container for name, process, container in containers(rendered) if f"{name}/{process}" == "Deployment/rask-catalog/catalog"]
    told = env_of(catalog)
    assert (told["LANCE_REQUEST_THREADS"], told["LANCE_MAX_CONCURRENT_WRITES"]) == ("30", largest)
