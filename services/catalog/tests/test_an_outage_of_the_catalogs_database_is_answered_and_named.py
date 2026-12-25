"""An outage of the catalog's database is answered 503 with `Retry-After` by each door that needs it, and readiness names it.

Readiness keeps the replica in rotation, since one out of rotation answers nothing at all, and liveness passes, so no pod
is restarted for an outage that is not its own. The database here is a server of the test's own, stopped by a fast
shutdown.
"""

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any, LiteralString

import httpx
import httpx2
import lance
import lance_namespace
import psycopg
import pyarrow as pa
import pytest
from lance_namespace import InternalError
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from psycopg import sql
from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from vending_catalog import VendingStore, refused_key, vending_catalog_env, vending_store

from catalog.core.config import DATABASE_APPLICATION_NAME
from lakehouse.database import Database
from lakehouse.governed import fga_writes
from lakehouse.records.governed_objects import hold_standing
from tests.app_state import app_of
from tests.catalog_sessions import end_open_transactions, until_waiting_on_a_lock
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import GovernedCatalog
from tests.live_server import serve
from tests.pool_metrics import exported_pools
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


PRINCIPALS = "/management/v1/access/principals"
#: A door that reads a governance record from the database, and one that writes one.
CAROL, DAVE = "dex~carol", "dex~dave"
#: A door on a name in a tenant's warehouse, which is found by its row. With that row unread the name must not be answered
#: as absent.
TENANT_TABLE = "/v1/table/wh-a$db$t/describe"
#: Status, media type, spec code, type, title and `Retry-After` of a door whose database did not answer.
UNAVAILABLE = (503, "application/problem+json", 17, "DatabaseUnansweredError", "Service Unavailable", "5")
#: Far above the five seconds within which the catalog reads each dependency again.
_VERDICT_SECONDS = 20

type _Readiness = tuple[int, dict[str, Any]]


def _answer(response: httpx2.Response) -> tuple[int, str | None, int, str, str, str | None]:
    body = response.json()
    return response.status_code, response.headers.get("content-type"), body["code"], body["title"], body["detail"], response.headers.get("retry-after")


def _readiness(response: httpx.Response | httpx2.Response) -> _Readiness:
    return response.status_code, response.json()


def _once_the_database_reads(read: Callable[[], _Readiness], verdict: str) -> _Readiness:
    """`/readyz` once it names the database `verdict`, or its last answer when the wait runs out."""
    deadline = time.monotonic() + _VERDICT_SECONDS
    while (readiness := read())[1].get("components", {}).get("database") != verdict and time.monotonic() < deadline:
        time.sleep(0.1)
    return readiness


def _outage_records(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str, str, str, bool, bool]]:
    """Each outage record: level, event, method, path, whether it names the cause, and whether it carries a traceback."""
    return [
        (
            record.levelname,
            record.getMessage(),
            record.__dict__["method"],
            record.__dict__["path"],
            bool(record.__dict__.get("error")),
            record.exc_info is not None,
        )
        for record in caplog.records
        if record.getMessage() in {"database_unavailable", "domain_error"}
    ]


def test_a_stopped_database_is_answered_unavailable_with_a_retry_hint_and_named_by_readiness(
    stoppable_catalog_database: PostgresServer, administered: tuple[GovernedCatalog, ControlEmitterDouble], caplog: pytest.LogCaptureFixture
) -> None:
    catalog, _ = administered
    before = _once_the_database_reads(lambda: _readiness(catalog.client.get("/readyz")), "healthy")

    stoppable_catalog_database.stop()

    caplog.set_level(logging.WARNING)
    answers = [
        _answer(catalog.client.get(f"{PRINCIPALS}/{CAROL}", headers=catalog.bearer("root"))),
        _answer(catalog.client.delete(f"{PRINCIPALS}/{DAVE}", headers=catalog.bearer("root"))),
        _answer(catalog.client.post(TENANT_TABLE, json={}, headers=catalog.bearer("root"))),
    ]
    recorded = _outage_records(caplog)
    during = _once_the_database_reads(lambda: _readiness(catalog.client.get("/readyz")), "unavailable")
    liveness = catalog.client.get("/livez")
    assert (
        (before[0], before[1]["status"]),
        answers,
        recorded,
        (during[0], during[1]["status"], during[1]["components"].get("database")),
        liveness.status_code,
    ) == (
        (200, "ready"),
        [UNAVAILABLE, UNAVAILABLE, UNAVAILABLE],
        [
            ("WARNING", "database_unavailable", "GET", f"{PRINCIPALS}/{CAROL}", True, False),
            ("WARNING", "database_unavailable", "DELETE", f"{PRINCIPALS}/{DAVE}", True, False),
            ("WARNING", "database_unavailable", "POST", TENANT_TABLE, True, False),
        ],
        (200, "degraded", "unavailable"),
        200,
    )


@pytest.fixture
def vending_catalog(
    stoppable_catalog_database: PostgresServer,
    two_stores: Any,  # noqa: ANN401 — conftest.TwoStores
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[str, VendingStore]]:
    """The catalog served by uvicorn on the database the test stops, vending sessions through moto's STS, and that store."""
    store = vending_store(two_stores, tmp_path)
    vending_catalog_env(store, monkeypatch)
    from catalog.core.config import get_settings
    from catalog.main import app

    with serve(app) as url:
        yield url, store
    get_settings.cache_clear()


def _rows(*ids: int) -> pa.Table:
    return pa.table({"id": pa.array(list(ids), pa.int64())})


def test_a_stock_client_reads_the_table_it_opened_and_every_door_of_the_table_answers_unavailable_while_the_database_is_stopped(
    stoppable_catalog_database: PostgresServer, vending_catalog: tuple[str, VendingStore], caplog: pytest.LogCaptureFixture
) -> None:
    """Every table door resolves the name to a database row. A client that already opened the table reads on, since it holds
    a vended credential and reads the store itself."""
    url, store = vending_catalog
    namespace = f"lance_catalog$db{uuid.uuid4().hex[:8]}"
    table = [*namespace.split("$"), "t"]
    with httpx.Client(base_url=url, timeout=60) as catalog:
        assert catalog.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200
    stock = lance_namespace.connect("rest", {"uri": url})
    own = refused_key(store)
    lance.write_dataset(
        _rows(1, 2), namespace_client=stock, table_id=table, mode="create", data_storage_version="2.2", enable_stable_row_ids=True, storage_options=own
    )
    opened = lance.dataset(namespace_client=stock, table_id=table, storage_options=own)

    stoppable_catalog_database.stop()

    with caplog.at_level(logging.WARNING, logger="catalog.main"):
        read = opened.to_table().column("id").to_pylist()
        with pytest.raises(lance_namespace.ServiceUnavailableError):
            lance.dataset(namespace_client=stock, table_id=table, storage_options=own)
        with pytest.raises(lance_namespace.ServiceUnavailableError):
            lance.write_dataset(_rows(3), namespace_client=stock, table_id=table, mode="append", storage_options=own)
    answered = {(level, method, path) for level, _event, method, path, _cause, _traceback in _outage_records(caplog)}
    # The catalog's own word that its database was down while the client worked: its readiness names it unavailable.
    with httpx.Client(base_url=url, timeout=60) as catalog:
        during = _once_the_database_reads(lambda: _readiness(catalog.get("/readyz")), "unavailable")
    assert (sorted(read), during[1]["components"].get("database")) == ([1, 2], "unavailable")
    # The fresh open and the append each resolve the name first, and the describe is what answered the outage.
    assert answered == {("WARNING", "POST", f"/v1/table/{'$'.join(table)}/describe")}


def test_a_door_the_pool_gives_no_connection_in_time_answers_unavailable_and_the_pool_is_exported(
    pool_metrics: InMemoryMetricReader, administered: tuple[GovernedCatalog, ControlEmitterDouble], postgres: PostgresServer, catalog_database: PostgresDatabase
) -> None:
    # The catalog's pool holds one connection here (`catalog_database`), which an offboarding waiting on the test's lock
    # keeps. The offboarding takes a connection four times: two reads, its filing and its change.
    catalog, _ = administered
    pool = f"{DATABASE_APPLICATION_NAME}@127.0.0.1:{postgres.port}/{catalog_database.name}"
    before = exported_pools(pool_metrics)[pool]
    with psycopg.connect(catalog_database.url) as holder, ThreadPoolExecutor(max_workers=1) as waiting:
        holder.execute("LOCK TABLE rask.principals IN SHARE MODE")
        offboarding = waiting.submit(catalog.client.delete, f"{PRINCIPALS}/{DAVE}", headers=catalog.bearer("root"))
        until_waiting_on_a_lock(catalog_database, 1)
        held = exported_pools(pool_metrics)[pool]

        refused = catalog.client.get(f"{PRINCIPALS}/{CAROL}", headers=catalog.bearer("root"))

        holder.commit()
        offboarded = offboarding.result(timeout=30)
    after = exported_pools(pool_metrics)[pool]
    waited = {kind: count - before.waits.get(kind, 0) for kind, count in after.waits.items() if count != before.waits.get(kind, 0)}
    assert (
        (_answer(refused), offboarded.status_code),
        (held.connections, held.limit),
        (waited, after.timeouts - before.timeouts),
    ) == ((UNAVAILABLE, 200), ({"used": 1, "idle": 0}, 1), ({"": 4, "TimeoutError": 1}, 1))


def test_a_cancelled_request_gives_its_connection_back_clean(
    administered: tuple[GovernedCatalog, ControlEmitterDouble], catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grant is cancelled at its write to OpenFGA, in a transaction that holds its project's row and a lock timeout.

    Cancelled in a statement instead, the driver would close the connection whatever the pool's session did.
    """
    catalog, _ = administered
    app, portal, root = app_of(catalog.client), catalog.client.portal, catalog.bearer("root")
    assert portal is not None, "the app was not started"
    assert catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=root).status_code == 200
    reached = threading.Event()

    async def held_at_its_write(*_args: object, **_kwargs: object) -> None:
        reached.set()
        await asyncio.Event().wait()

    async def grant() -> httpx2.Response:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://testserver") as client:
            return await client.post("/management/v1/projects/acme/access/grant", json={"user": "dex~erin", "relation": "describer"}, headers=root)

    async def started() -> asyncio.Task[httpx2.Response]:
        return asyncio.create_task(grant())

    async def cancelled(request: asyncio.Task[httpx2.Response]) -> bool:
        request.cancel()
        await asyncio.wait({request}, timeout=20)
        return request.cancelled()

    async def session_of(session: AsyncSession) -> tuple[str, str]:
        role, lock_timeout = (await session.exec(select(func.current_user(), func.current_setting("lock_timeout")))).one()
        return str(role), str(lock_timeout)

    monkeypatch.setattr(fga_writes, "write_tuples", held_at_its_write)
    request = portal.call(started)
    assert reached.wait(30), "the grant never reached its write"
    assert portal.call(cancelled, request), "the grant did not end by its cancellation"

    assert end_open_transactions(catalog_database) == 0, "the cancelled grant left its transaction open"
    assert app.state.database.read_blocking(session_of) == (ROLES.catalog, "0")


def test_a_database_that_takes_no_write_answers_a_writing_door_unavailable(
    administered: tuple[GovernedCatalog, ControlEmitterDouble], catalog_database: PostgresDatabase
) -> None:
    """A standby reached during a switchover refuses a write with SQLSTATE 25006. A retry heals it once a primary answers."""
    catalog, _ = administered
    read_only = sql.Identifier(catalog_database.name)
    with psycopg.connect(catalog_database.url, autocommit=True) as owner:
        owner.execute(sql.SQL("ALTER DATABASE {} SET default_transaction_read_only = on").format(read_only))
        # The catalog's sessions began before the setting; its pool connects again on the next checkout.
        owner.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND application_name = %s",
            (catalog_database.name, DATABASE_APPLICATION_NAME),
        )
        try:
            refused = catalog.client.delete(f"{PRINCIPALS}/{DAVE}", headers=catalog.bearer("root"))
        finally:
            owner.execute(sql.SQL("ALTER DATABASE {} RESET default_transaction_read_only").format(read_only))

    assert refused.status_code == 503, f"the write landed on a server that takes none: {refused.text}"
    assert _answer(refused) == UNAVAILABLE


@pytest.mark.parametrize("raised", ["IMMEDIATE", "DEFERRED"], ids=["at-its-statement", "at-the-commit"])
@pytest.mark.parametrize("sqlstate", ["40P01", "40001"], ids=["deadlock", "serialization-failure"])
def test_a_transaction_the_server_ends_for_another_is_a_conflict_the_caller_retries(
    administered: tuple[GovernedCatalog, ControlEmitterDouble], catalog_database: PostgresDatabase, sqlstate: str, raised: LiteralString
) -> None:
    """A deadlock's victim and a serialization failure are rolled back whole, at a statement or at the commit. The answer
    holds none of the server's words, which can quote the values bound."""
    catalog, _ = administered
    with psycopg.connect(catalog_database.url, autocommit=True) as owner:
        owner.execute(
            sql.SQL(
                "CREATE FUNCTION rask.ended_for_another() RETURNS trigger LANGUAGE plpgsql AS"
                " $$ BEGIN RAISE EXCEPTION 'beside %', NEW.principal USING ERRCODE = {}; END $$"
            ).format(sql.Literal(sqlstate))
        )
        owner.execute(
            sql.SQL(
                "CREATE CONSTRAINT TRIGGER ended_for_another AFTER INSERT ON rask.principals DEFERRABLE INITIALLY {}"
                " FOR EACH ROW EXECUTE FUNCTION rask.ended_for_another()"
            ).format(sql.SQL(raised))
        )

    ended = catalog.client.delete(f"{PRINCIPALS}/{DAVE}", headers=catalog.bearer("root"))

    assert (ended.status_code, ended.json()["code"], ended.json()["title"], DAVE in ended.json()["detail"]) == (409, 14, "TransactionRolledBackError", False)


def test_a_write_inside_a_read_is_the_codes_own_fault_and_never_an_outage(catalog_pool: Database) -> None:
    """In a transaction the code itself opened read-only, a 25006 is a bug in the code."""
    with pytest.raises(InternalError):
        catalog_pool.read_blocking(partial(hold_standing, object_uuid=uuid.uuid4()))
