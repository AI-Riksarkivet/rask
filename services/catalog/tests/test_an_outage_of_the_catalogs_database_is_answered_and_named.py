"""An outage of the catalog's database is answered by each door that reads it, and named by readiness ([[LH-615]]).

The database holds the catalog's governance records and its tenants' warehouses, so a door needs it when it reads a
record (a commit reads its table's contract as it is judged) or routes to a tenant's warehouse by that warehouse's row;
a door on the estate's own warehouse that commits nothing does not, so its outage is no outage of the whole catalog
(ADR 0230 §12). A door that needs it answers the spec's ServiceUnavailable, 503 with code 17, saying when
to come back (`lance_docs/ns_catalog/spec.yaml`, ServiceUnavailableErrorResponse: "The client should wait and retry. The
service may additionally send a Retry-After header"), and never a server error, in its status or its words. Readiness
names the database and keeps the replica in rotation, since a replica out of rotation answers nothing at all; liveness
passes, so no pod is restarted for an outage that is not its own.

The database is stopped as an operator or a failover stops it: a fast shutdown of a server of the test's own, which ends
every session and refuses every new connection. A stock Lance client opens and reads a table on the credentials the
catalog vends, whose bytes it reads from the store itself, while a commit, which is judged by the table's contract, is
answered unavailable and lands nothing (pylance reports a finalize it was refused as an unknown outcome). A pool with every connection held is the same outage to the door that waits for one; what the pool
holds, how long a door waits for a connection and each wait it gives up on are exported as OpenTelemetry's database
client connection metrics, read here through a reader of the test's own as the platform's gateway reads them.
"""

import logging
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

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
from vending_catalog import VendingStore, refused_key, vending_catalog_env, vending_store

from catalog.core.config import DATABASE_APPLICATION_NAME
from lakehouse.database import Database
from lakehouse.records.governed_objects import hold_standing
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import GovernedCatalog
from tests.live_server import serve
from tests.pool_metrics import exported_pools
from tests.postgres_server import PostgresDatabase, PostgresServer


PRINCIPALS = "/management/v1/access/principals"
#: A door that reads a governance record from the database, and one that writes one.
CAROL, DAVE = "dex~carol", "dex~dave"
#: A door on a name in a tenant's warehouse, whose route is its warehouse's row: unread, the name is never answered as
#: absent, or it would be served as though no such warehouse stood.
TENANT_TABLE = "/v1/table/wh-a$db$t/describe"
#: The answer to a door whose database did not answer: the spec's ServiceUnavailable, which a retry may clear, with how
#: soon to retry, and words that name no fault of the server's.
UNAVAILABLE = (503, "application/problem+json", 17, "DatabaseUnansweredError", "Service Unavailable", "5")
#: Far above the five seconds within which the catalog reads each dependency again (ADR 0203).
_VERDICT_SECONDS = 20

type _Readiness = tuple[int, dict[str, Any]]


def _answer(response: httpx2.Response) -> tuple[int, str | None, int, str, str, str | None]:
    body = response.json()
    return response.status_code, response.headers.get("content-type"), body["code"], body["title"], body["detail"], response.headers.get("retry-after")


def _readiness(response: httpx.Response | httpx2.Response) -> _Readiness:
    return response.status_code, response.json()


def _once_the_database_reads(read: Callable[[], _Readiness], verdict: str) -> _Readiness:
    """``/readyz`` as ``read`` answers it once it names the database ``verdict``, or as it answers after the verdict's wait."""
    deadline = time.monotonic() + _VERDICT_SECONDS
    while (readiness := read())[1].get("components", {}).get("database") != verdict and time.monotonic() < deadline:
        time.sleep(0.1)
    return readiness


def _outage_records(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str, str, str, bool, bool]]:
    """What the catalog recorded of each answer its database's outage made: level, event, method, path, whether the
    record names the cause, and whether it carries a traceback."""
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
    # Each answer is recorded once, as the outage it is: a WARN naming the request and the cause, never a fault's traceback.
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
    """The real catalog on the database the test stops, served by uvicorn and vending its store's sessions through moto's
    STS, and the store a stock client reaches on what it vends."""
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
    """Every table door resolves the name to the row holding its location, so through an outage a stock client keeps only
    what it already holds: the table it opened, read on the credential vended to it."""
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
    # The catalog's pool holds one connection here (`catalog_database`): an offboarding waiting on the test's lock at its
    # insert holds it, so a read asks the pool for a connection it has not got, past the pool's acquire timeout. The
    # offboarding is given four: the read of what git's resources declare of its principal, the read of what was filed on
    # it, its filing, and its change.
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


def test_a_database_that_takes_no_write_answers_a_writing_door_unavailable(
    administered: tuple[GovernedCatalog, ControlEmitterDouble], catalog_database: PostgresDatabase
) -> None:
    """A write the server refuses as read-only, as a standby reached through a switchover refuses it (SQLSTATE 25006),
    applied nothing and is healed by a retry once a primary answers: the door answers it unavailable, never as a fault."""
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

    assert _answer(refused) == UNAVAILABLE


def test_a_write_inside_a_read_is_the_codes_own_fault_and_never_an_outage(catalog_pool: Database) -> None:
    """In a read-only transaction a 25006 is the code's own write or row lock, never a standby: a refusal, 500."""
    with pytest.raises(InternalError):
        catalog_pool.read_blocking(partial(hold_standing, object_uuid=uuid.uuid4()))
