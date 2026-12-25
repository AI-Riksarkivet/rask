"""The render refuses values under which the release could open more connections than its Postgres admits.

It counts every holder at its worst: each catalog pod's pool stays full while idle, and a rollout adds pods beside the
ones it replaces.
"""

import json
import re
import subprocess

import pytest

from catalog.api.timers import catalog_timers
from tests.catalog_settings import catalog_settings
from tests.chart.chart_render import REPO, render_chart_text


def test_catalog_and_rows_pods_past_what_the_server_admits_are_refused_by_the_connections_they_would_hold() -> None:
    catalog, rows = 4, 5
    maxima = ("--set", f"autoscaling.catalog.maxReplicas={catalog}", "--set", f"autoscaling.catalogRows.maxReplicas={rows}")
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_chart_text(REPO / "chart", "--set", "image.localImages=true", *maxima)

    message = refused.value.stderr
    held = re.search(r"\((\d+): (\{.*?\})\) exceed postgres\.maxConnections less postgres\.reservedConnections \((\d+)\)", message)
    assert held, message[-800:]
    total, parts, allowed = int(held[1]), json.loads(held[2]), int(held[3])
    # A rollout surges a quarter of each Deployment, rounded up. Only the catalog's own pods run the timers.
    assert parts["catalog"] == (catalog + 1) * (6 + 1) + len(catalog_timers(catalog_settings())) + 1, parts
    assert parts["catalog-rows"] == (rows + 2) * (5 + 1), parts
    assert (total, allowed) == (sum(parts.values()), 100 - 8)
