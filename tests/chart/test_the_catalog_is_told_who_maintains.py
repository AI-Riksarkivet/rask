"""The chart fills the catalog's lists of maintainers and of the release's own accounts.

Both default to empty in the catalog, which reports nothing when they are: a new warehouse would get no maintainer.
"""

import json

from tests.chart.chart_render import DEFAULT_ARGS, containers, env_of, render


def test_the_catalog_takes_back_a_role_only_from_the_release_s_own_accounts() -> None:
    """Every maintainer the release names is one of its own accounts, so one it stops naming loses the role when the
    catalog next converges its declaration."""
    catalog = next(env_of(container) for workload, name, container in containers(render(*DEFAULT_ARGS)) if workload.endswith("-catalog") and name == "catalog")
    own, maintainers = json.loads(catalog.get("LANCE_OWN_ACCOUNTS", "[]")), json.loads(catalog["LANCE_FGA_MAINTAINERS"])

    assert maintainers and set(maintainers) <= set(own), f"maintainers {maintainers} outside the release's own accounts {own}"
