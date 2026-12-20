"""OpenFGA, run with the settings the chart renders for it, answers every check of several listings asked at once.

A non-admin's root listing batch-checks `can_get_metadata` on every warehouse, and a refusal walks each warehouse's
`visible_below` down through its namespaces and tables, one datastore read after another. An item OpenFGA does not
answer within its request deadline fails the listing 503 (`lakehouse.governed.fga_reads.check_each`), so the settings
the chart gives OpenFGA (its datastore pool, its Check resolver) decide whether such a listing answers at all. Measured
2026-12-20 on v1.18.3 against Postgres with this store's shape: under `weighted_graph_check` every item of every batch
failed at the 3 s deadline, one batch alone included, at 10 datastore connections; the default resolver answered four
batches at once in 0.85 s.
"""

import asyncio
from collections.abc import Callable, Mapping
from typing import Any, Final

from chart_render import DEFAULT_ARGS, containers, env_of, render

from lakehouse.governed import fga_provision
from lakehouse.governed.fga_reads import batch_check
from lakehouse.governed.fga_resilience import ONE_ATTEMPT
from tests.postgres_server import PostgresDatabase


#: The warehouses the dev estate's root listing judged when a non-admin's answered 503, each holding one namespace of
#: TABLES tables.
WAREHOUSES: Final = 41
TABLES: Final = 15
#: Listings asked at once, as several people opening the console do.
LISTINGS: Final = 4
#: Settings that bind the server to its cluster (its addresses, its authentication, its logs and telemetry) rather than
#: decide how it answers; the datastore it is pointed at here takes their place.
_CLUSTER_BOUND: Final = ("AUTHN_", "HTTP_", "GRPC_", "PLAYGROUND_", "METRICS_", "LOG_", "TRACE_", "DATASTORE_ENGINE", "DATASTORE_URI")


def _chart_settings() -> dict[str, str]:
    """The `OPENFGA_*` settings the chart renders on the OpenFGA server, less those that bind it to its cluster."""
    (server,) = [c for workload, name, c in containers(render(*DEFAULT_ARGS)) if workload == "Deployment/rask-openfga" and name == "openfga"]
    return {key: value for key, value in env_of(server).items() if key.startswith("OPENFGA_") and not key.removeprefix("OPENFGA_").startswith(_CLUSTER_BOUND)}


def _estate() -> list[tuple[str, str, str]]:
    """Warehouses of one project, each with one namespace whose tables each have an owner, and no grant above a table."""
    tuples: list[tuple[str, str, str]] = []
    for w in range(WAREHOUSES):
        warehouse, namespace = f"warehouse:w{w}", f"namespace:w{w}-n"
        tuples += [("project:p", "project", warehouse), (namespace, "child", warehouse), (warehouse, "parent", namespace)]
        for t in range(TABLES):
            table = f"table:w{w}-t{t}"
            tuples += [(table, "child", namespace), (namespace, "parent", table), (f"user:owner{t}", "owner", table)]
    return tuples


def test_the_charts_openfga_answers_every_check_of_listings_asked_at_once(
    postgres_database: PostgresDatabase,
    openfga_on_postgres: Callable[[str, Mapping[str, str]], Any],
) -> None:
    store = openfga_on_postgres(f"{postgres_database.url}?sslmode=disable", _chart_settings())
    store.write(*_estate())
    warehouses = [f"warehouse:w{w}" for w in range(WAREHOUSES)]

    async def _listings() -> list[dict[str, bool]]:
        async with fga_provision.make_client(store.url, store.store_id, store.model_id, token_file=None) as client:
            asked = (batch_check(client, user="corp~nobody", relation="can_get_metadata", objects=warehouses, retry=ONE_ATTEMPT) for _ in range(LISTINGS))
            return await asyncio.gather(*asked)

    answers = asyncio.run(_listings())

    assert answers == [dict.fromkeys(warehouses, False)] * LISTINGS
