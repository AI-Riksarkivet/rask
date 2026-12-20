"""Every replica the chart can run fits the connections its database admits.

Each catalog pod keeps its pool full while it idles, and a rollout surges pods beside the ones it replaces, so the
render counts what every holder can open at once (`lance.databaseConnections`) and refuses values whose worst case
outgrows `postgres.maxConnections` less `postgres.reservedConnections`. Measured 2026-12-20 on the dev estate (XC-244):
five autoscaled catalog pods of twenty connections beside OpenFGA's thirty took every slot of the 100-connection
Postgres, which refused logins and then died out of memory. The defaults, which every other chart test renders, are
the largest catalog maximum that fits; one replica more is refused here.
"""

import json
import re
import subprocess

import pytest

from catalog.api.timers import catalog_timers
from tests.catalog_settings import catalog_settings
from tests.chart.chart_render import REPO, render_chart_text


def test_one_catalog_replica_past_the_default_maximum_is_refused_by_the_connections_it_would_hold() -> None:
    replicas = 4
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render_chart_text(REPO / "chart", "--set", "image.localImages=true", "--set", f"autoscaling.maxReplicas={replicas}")

    message = refused.value.stderr
    held = re.search(r"\((\d+): (\{.*?\})\) exceed postgres\.maxConnections less postgres\.reservedConnections \((\d+)\)", message)
    assert held, message[-800:]
    total, parts, allowed = int(held[1]), json.loads(held[2]), int(held[3])
    surge = -(-replicas // 4)
    pool = 8 + 4
    assert parts["catalog"] == (replicas + surge) * (pool + 1) + len(catalog_timers(catalog_settings())) + 1, parts
    assert (total, allowed) == (sum(parts.values()), 100 - 8)
