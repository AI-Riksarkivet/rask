"""Catalog replicas that start at once against an empty OpenFGA make one store between them.

OpenFGA keeps no store name unique and every service reads the newest store of a name, so after a restart nobody would
read the grants written to an older one.
"""

import threading
import uuid
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from typing import Any

import httpx
import psycopg
import pytest
from fastapi import Response
from lance_namespace import ConcurrentModificationError
from openfga_sdk.models.store import Store

from catalog.core.config import DATABASE_APPLICATION_NAME
from catalog.services.row_locks import StoreWorkWaitedOutError, store_work
from lakehouse.governed import fga_provision
from lakehouse.process.own_threads import ThreadSet
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.database_credentials import IssuedCredential
from tests.forwarding_gateway import forwarding_gateway
from tests.postgres_fixtures import OpenedPool, opened_pool
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


#: One more than the chart's production count.
REPLICAS = 3
#: The name the store's lock carries on the catalog's database, before the key it is entered with.
_STORE_WORK_LOCK = "rask.openfga-store:"


@contextmanager
def _a_gateway_losing_the_first_create(upstream: str) -> Generator[str]:
    """A gateway in front of `upstream` that forwards the first store create and answers it 502.

    The store then exists and its creator does not know, as when a proxy times out. Sent again, the create makes a second.
    """
    lost: list[str] = []

    async def losing_the_first_create(method: str, path: str, answered: httpx.Response) -> Response | None:
        if method == "POST" and path == "stores" and not lost:
            lost.append(answered.json()["id"])
            return Response(b'{"code":"bad_gateway","message":"upstream timed out"}', status_code=502, media_type="application/json")
        return None

    with forwarding_gateway(upstream, after=losing_the_first_create) as url:
        yield url


@pytest.mark.parametrize("answer_lost", [pytest.param(False, id="every-create-answered"), pytest.param(True, id="a-create-whose-answer-is-lost")])
def test_replicas_booting_at_once_against_no_store_create_one_and_all_answer_it(  # noqa: PLR0913 — the root conftest's fixtures
    openfga: Any,  # noqa: ANN401 — the root conftest's OpenFgaServer
    postgres: PostgresServer,
    postgres_database: PostgresDatabase,
    catalog_credential: IssuedCredential,
    tmp_path_factory: pytest.TempPathFactory,
    own_threads: ThreadSet,
    monkeypatch: pytest.MonkeyPatch,
    answer_lost: bool,
) -> None:
    name = f"estate-{uuid.uuid4().hex}"
    listed: set[int] = set()
    newest = fga_provision.newest_store

    def after_listing(stores: list[Store], store_name: str) -> Store | None:
        # Only a replica's first listing waits, until every other replica has listed too or waits on the lock.
        replica = threading.get_ident()
        if replica not in listed:
            listed.add(replica)
            until_waiting_on_a_lock(postgres_database, REPLICAS - len(listed), unless=lambda: len(listed) == REPLICAS, event="advisory")
        return newest(stores, store_name)

    monkeypatch.setattr(fga_provision, "newest_store", after_listing)

    with ExitStack() as replicas:
        api_url = replicas.enter_context(_a_gateway_losing_the_first_create(openfga.url)) if answer_lost else openfga.url
        pools = [
            replicas.enter_context(
                opened_pool(
                    postgres,
                    postgres_database,
                    tmp_path_factory.mktemp("replica"),
                    catalog_credential,
                    role=ROLES.catalog,
                    application_name=DATABASE_APPLICATION_NAME,
                )
            )
            for _ in range(REPLICAS)
        ]

        def booted(pool: OpenedPool) -> tuple[str, str]:
            async def provisioned() -> tuple[str, str]:
                return await fga_provision.provision(  # noqa: TID251 — the catalog's boot, which the test stands in for
                    api_url, token_file=None, threads=own_threads, store_name=name, store_work=store_work(pool.database)
                )

            return pool.loop.call(provisioned)

        with ThreadPoolExecutor(REPLICAS) as boots:
            answered = list(boots.map(booted, pools))

    stores = [store["id"] for store in httpx.get(f"{openfga.url}/stores", params={"name": name}, timeout=10).json()["stores"]]
    assert (len(stores), {store_id for store_id, _ in answered}) == (1, set(stores))


@pytest.mark.parametrize(
    ("held_elsewhere", "raised"),
    [
        pytest.param(True, StoreWorkWaitedOutError, id="the-lock-held-past-the-wait"),
        pytest.param(False, ConcurrentModificationError, id="a-conflict-the-work-raises"),
    ],
)
def test_the_store_work_order_names_a_wait_for_its_lock_and_nothing_else(  # noqa: PLR0913 — the root conftest's fixtures
    postgres: PostgresServer,
    postgres_database: PostgresDatabase,
    catalog_credential: IssuedCredential,
    tmp_path_factory: pytest.TempPathFactory,
    held_elsewhere: bool,
    raised: type[ConcurrentModificationError],
) -> None:
    """A conflict raised by the work under the lock must not be reported as a wait for the lock."""
    key = f"store-{uuid.uuid4().hex}"
    with (
        psycopg.connect(postgres_database.url) as replica,
        opened_pool(
            postgres, postgres_database, tmp_path_factory.mktemp("replica"), catalog_credential, role=ROLES.catalog, application_name=DATABASE_APPLICATION_NAME
        ) as pool,
    ):
        if held_elsewhere:
            replica.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{_STORE_WORK_LOCK}{key}",))

        async def worked() -> None:
            async with store_work(pool.database)(key):
                raise ConcurrentModificationError("the work's own conflict")

        with pytest.raises(ConcurrentModificationError) as ended:
            pool.loop.call(worked)
    assert type(ended.value) is raised
