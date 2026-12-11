"""However many catalog replicas start at once against an OpenFGA holding no store of the estate's name, one store exists
afterwards and every replica answers its id, also when a gateway loses the answer to the create OpenFGA committed
([[LH-635]]).

OpenFGA keeps no store name unique, and every service reads the newest store of the name, so a second store would leave
the grants written to the first read by no one after a restart. Each replica here is the catalog's boot seam,
`fga_provision.provision`, on a pool of its own on the catalog's database, ordered by the catalog's own lock
(`catalog.services.row_locks.store_creation`), against the pinned OpenFGA. The race is staged on lock state read from
`pg_stat_activity`, which the test polls: a replica that has listed the stores goes on to create only once every other
replica has listed too or waits on the lock, which is the interleaving two boots without an order meet. A lost answer is
a gateway in front of OpenFGA that forwards the first create and answers it 502, as a proxy whose upstream timed out
does: a create sent again would mint a second store under the lock.
"""

import threading
import uuid
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from openfga_sdk.models.store import Store

from catalog.core.config import DATABASE_APPLICATION_NAME
from catalog.services.row_locks import store_creation
from lakehouse.governed import fga_provision
from lakehouse.process.own_threads import ThreadSet
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.database_credentials import IssuedCredential
from tests.live_server import serve
from tests.postgres_fixtures import OpenedPool, opened_pool
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


#: How many replicas boot at once: the chart's production count and one more.
REPLICAS = 3


@contextmanager
def _a_gateway_losing_the_first_create(upstream: str) -> Generator[str]:
    """A gateway in front of ``upstream`` that forwards every request and answers the first store create it forwarded 502,
    as a proxy does whose upstream answered after its timeout: the store exists, and its creator was told nothing."""
    gateway = FastAPI()
    lost: list[str] = []

    async def forwarded(request: Request, path: str) -> Response:
        async with httpx.AsyncClient(timeout=10) as client:
            answered = await client.request(
                request.method,
                f"{upstream}/{path}",
                params=request.query_params,
                content=await request.body(),
                headers={"content-type": request.headers.get("content-type", "application/json")},
            )
        if request.method == "POST" and path == "stores" and not lost:
            lost.append(answered.json()["id"])
            return Response(b'{"code":"bad_gateway","message":"upstream timed out"}', status_code=502, media_type="application/json")
        return Response(answered.content, status_code=answered.status_code, media_type="application/json")

    @gateway.get("/{path:path}")
    async def read(request: Request, path: str) -> Response:
        return await forwarded(request, path)

    @gateway.post("/{path:path}")
    async def write(request: Request, path: str) -> Response:
        return await forwarded(request, path)

    with serve(gateway) as url:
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
        # Each replica's first listing waits for the others; the listing after a lost create is a replica's second.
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
                    api_url, token_file=None, threads=own_threads, store_name=name, store_creation=store_creation(pool.database)
                )

            return pool.loop.call(provisioned)

        with ThreadPoolExecutor(REPLICAS) as boots:
            answered = list(boots.map(booted, pools))

    stores = [store["id"] for store in httpx.get(f"{openfga.url}/stores", params={"name": name}, timeout=10).json()["stores"]]
    assert (len(stores), {store_id for store_id, _ in answered}) == (1, set(stores))
