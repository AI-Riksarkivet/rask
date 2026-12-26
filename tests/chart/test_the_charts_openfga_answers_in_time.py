"""OpenFGA, run with the settings the chart renders for it, answers in time: a whole root listing, and the next person's
check after one question that takes every connection of its pool.

Refusing one warehouse walks its namespaces and tables, one datastore read after another, and one check past OpenFGA's
request deadline fails the whole listing. On v1.18.3 the `weighted_graph_check` resolver missed it on every check of this
batch. One batch at a time: several at once miss it on a four-core runner under the default resolver too.

Each read of a walk holds a connection while it waits for the next one. On v1.18.3 one ListUsers over a warehouse of 500
tables kept them, and every other question was still unanswered 60 s later.
"""

import asyncio
import contextlib
from collections.abc import Callable, Mapping
from typing import Any, Final

from chart_render import DEFAULT_ARGS, containers, env_of, render
from openfga_sdk.client.models.list_users_request import ClientListUsersRequest
from openfga_sdk.models.fga_object import FgaObject
from openfga_sdk.models.user_type_filter import UserTypeFilter

from lakehouse.governed import fga_provision
from lakehouse.governed.fga_ids import user_object
from lakehouse.governed.fga_reads import batch_check, check, condition_context
from lakehouse.governed.fga_resilience import FAIL_CLOSED, ONE_ATTEMPT
from tests.postgres_server import PostgresDatabase


#: The size of an estate whose non-admins' root listing was seen to fail; each warehouse holds one namespace of TABLES tables.
WAREHOUSES: Final = 41
TABLES: Final = 15
#: Settings that bind the server to its cluster and do not decide how it answers.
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


def _wide_warehouse() -> list[tuple[str, str, str]]:
    """One warehouse of 10 namespaces with 50 tables each, on which nobody holds a grant."""
    tuples: list[tuple[str, str, str]] = []
    for n in range(10):
        namespace = f"namespace:wide-n{n}"
        tuples += [(namespace, "child", "warehouse:wide"), ("warehouse:wide", "parent", namespace)]
        for t in range(50):
            table = f"table:wide-n{n}-t{t}"
            tuples += [(table, "child", namespace), (namespace, "parent", table)]
    return tuples


def test_the_charts_openfga_answers_every_check_of_a_non_admins_root_listing(
    postgres_database: PostgresDatabase,
    openfga_on_postgres: Callable[[str, Mapping[str, str]], Any],
) -> None:
    store = openfga_on_postgres(f"{postgres_database.url}?sslmode=disable", _chart_settings())
    store.write(*_estate())
    warehouses = [f"warehouse:w{w}" for w in range(WAREHOUSES)]

    async def _listing() -> dict[str, bool]:
        async with fga_provision.make_client(store.url, store.store_id, store.model_id, token_file=None) as client:
            return await batch_check(client, user="corp~nobody", relation="can_get_metadata", objects=warehouses, retry=ONE_ATTEMPT)

    assert asyncio.run(_listing()) == dict.fromkeys(warehouses, False)


def test_one_question_that_takes_every_connection_leaves_the_next_persons_check_answered(
    postgres_database: PostgresDatabase,
    openfga_on_postgres: Callable[[str, Mapping[str, str]], Any],
) -> None:
    store = openfga_on_postgres(f"{postgres_database.url}?sslmode=disable", _chart_settings())
    store.write(*_wide_warehouse(), (user_object("corp~reader"), "reader", "table:elsewhere"))

    async def _checked_after_the_question() -> bool:
        # Longer than OpenFGA's own deadline, so that a failure is its answer and not this client giving up.
        async with fga_provision.make_client(store.url, store.store_id, store.model_id, token_file=None, timeout_seconds=10) as client:
            # Answered, cut or refused, the question itself is not what is asked here.
            with contextlib.suppress(*FAIL_CLOSED):
                await client.list_users(
                    ClientListUsersRequest(
                        object=FgaObject(type="warehouse", id="wide"),
                        relation="can_get_metadata",
                        user_filters=[UserTypeFilter(type="user")],
                        context=condition_context(),
                    )
                )
            return await check(client, user="corp~reader", relation="can_read_data", obj="table:elsewhere", retry=ONE_ATTEMPT)

    assert asyncio.run(_checked_after_the_question()) is True
