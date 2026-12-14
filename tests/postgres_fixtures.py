"""The suite's Postgres fixtures, a pytest plugin the root `conftest.py` loads (`pytest_plugins`).

A plugin rather than root-conftest code, so a test can run a pytest session of its own against these fixtures
(`pytester`) and observe what a failing and a passing test leave behind.
"""

from collections.abc import Awaitable, Callable, Generator, Iterator
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any, Final

import pytest
from anyio.from_thread import BlockingPortal, start_blocking_portal
from pydantic import BaseModel, ConfigDict

from catalog.core.config import DATABASE_APPLICATION_NAME as CATALOG_APPLICATION_NAME
from lakehouse.database import Database, DatabaseSettings, open_database
from maintenance.core.config import DATABASE_APPLICATION_NAME as MAINTENANCE_APPLICATION_NAME
from tests import database_credentials
from tests.database_credentials import CredentialIssuer, IssuedCredential
from tests.postgres_server import POSTGRES_INSTALL, ROLES, PostgresDatabase, PostgresInstallMissingError, PostgresServer


@contextmanager
def _serving(tmp_path_factory: pytest.TempPathFactory) -> Generator[PostgresServer]:
    """A Postgres holding the template a test's database is cloned from, stopped when the block ends.

    Missing, the server fails the test rather than skips it, so a lane without the server reports the gap.
    """
    try:
        server = PostgresServer(POSTGRES_INSTALL, tmp_path_factory.mktemp("postgres"))
    except PostgresInstallMissingError as missing:
        pytest.fail(str(missing))
    try:
        server.build_template(tmp_path_factory.mktemp("provisioning"))
        yield server
    finally:
        server.stop()


@pytest.fixture(scope="session")
def postgres(tmp_path_factory: pytest.TempPathFactory) -> Iterator[PostgresServer]:
    """One Postgres per worker, holding the template each test's database is cloned from (`postgres_database`)."""
    with _serving(tmp_path_factory) as server:
        yield server


#: The database a test was given, read by the report hook below to name it when the test fails.
_POSTGRES_DATABASE: Final = pytest.StashKey[PostgresDatabase]()
#: Set once any phase of a test that holds a database failed, so its database is kept.
_POSTGRES_KEEP: Final = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Name a failed test's kept database in its report, where the failure is read."""
    report = yield
    database = item.stash.get(_POSTGRES_DATABASE, None)
    if report.failed and database is not None:
        item.stash[_POSTGRES_KEEP] = True
        report.sections.append(("postgres", f"database {database.name} kept: {database.url}"))
    return report


@pytest.fixture
def postgres_database(request: pytest.FixtureRequest, postgres: PostgresServer) -> Iterator[PostgresDatabase]:
    """A database of this test's own, cloned from the worker's template: dropped when the test passes, kept when it fails.

    A kept database outlives the session in the server's data directory under pytest's base temporary directory (pytest
    keeps the last three runs'): `postgres -D <dir>` with the install's `libs` on `LD_LIBRARY_PATH` serves it again. As
    root (the CI lane's container) the server's data directory is its own and is removed when the session ends
    (:class:`tests.postgres_server.PostgresServer`), so there a kept database is read only while the session runs.
    """
    database = postgres.create_database()
    request.node.stash[_POSTGRES_DATABASE] = database
    yield database
    if not request.node.stash.get(_POSTGRES_KEEP, False):
        postgres.drop_database(database)


#: How long a catalog door waits for its one pooled connection before it answers unavailable, kept short so a path that
#: asks for a second connection while it holds the first fails the test quickly.
_ACQUIRE_TIMEOUT_SECONDS: Final = 2


@pytest.fixture
def issue_credential(postgres_database: PostgresDatabase) -> Iterator[CredentialIssuer]:
    """Issue a credential in a base role as the store's database engine does, logged in as the issuer on this test's
    database; each still held when the test ends is revoked then, as its lease's end would."""
    issued: list[IssuedCredential] = []

    def _issue(base: str, *, lifetime: timedelta = timedelta(hours=1)) -> IssuedCredential:
        credential = database_credentials.issue(postgres_database.issuer_url, base=base, lifetime=lifetime)
        issued.append(credential)
        return credential

    yield _issue
    for credential in issued:
        database_credentials.revoke(postgres_database.issuer_url, credential)


@pytest.fixture
def catalog_lease() -> timedelta:
    """How long the catalog's credential lives: the chart's default lease, which a test of its end overrides."""
    return timedelta(hours=1)


@pytest.fixture
def catalog_credential(issue_credential: CredentialIssuer, catalog_lease: timedelta) -> IssuedCredential:
    """The credential the store's engine issued the catalog for this test, the one `catalog_database` renders."""
    return issue_credential(ROLES.catalog, lifetime=catalog_lease)


@pytest.fixture
def catalog_database(
    postgres: PostgresServer,
    postgres_database: PostgresDatabase,
    catalog_credential: IssuedCredential,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> PostgresDatabase:
    """This test's database as the catalog reaches it: the ``RASK_DATABASE_*`` environment a catalog app built in the test
    reads, on the credential the store's engine issued it (`catalog_credential`), acting as the catalog's base role, with
    a pool of ONE connection.

    So every door test runs on rows under the role's grants (a missing GRANT fails offline), and a request path that takes
    a second connection while its transaction holds the first waits out the acquire timeout and fails. A test that sends
    two requests at once raises ``RASK_DATABASE_POOL_SIZE`` itself.

    The catalog runs none of its always-on timers here (the relay of events owed, the settling of owed steps, the expiry of
    `Idempotency-Key` rows): a tick on its own clock would take a connection of the pool of one, send rows a test reads as
    owed, or delete a key a test reads. A test ticks each itself on the app's loop; a test of the timers asks for :func:`relay_on_its_timer`.
    """
    _point_a_service_at(postgres, postgres_database, catalog_credential, tmp_path_factory, monkeypatch)
    from catalog.api import timers

    # The catalog's own, as imported: a test's patch of it is undone at its teardown, so the first read is the module's.
    _CATALOG_TIMERS.setdefault("catalog", timers.catalog_timers)
    monkeypatch.setattr(timers, "catalog_timers", _without_the_relay)
    return postgres_database


#: The catalog's own `catalog.api.timers.catalog_timers`, which :func:`catalog_database` filters.
_CATALOG_TIMERS: Final[dict[str, Callable[[Any], dict[str, Any]]]] = {}


def _without_the_relay(settings: Any) -> dict[str, Any]:  # noqa: ANN401 — the catalog's Settings and its timers
    from catalog.api.timers import EVENTS_RELAY_TIMER, IDEMPOTENCY_EXPIRY_TIMER, OWED_STEPS_TIMER

    ticked_by_the_test = {EVENTS_RELAY_TIMER, OWED_STEPS_TIMER, IDEMPOTENCY_EXPIRY_TIMER}
    return {name: timer for name, timer in _CATALOG_TIMERS["catalog"](settings).items() if name not in ticked_by_the_test}


@pytest.fixture
def relay_on_its_timer(catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    """A catalog built in this test runs the relay of events owed on its own timer, as a deployed one does."""
    del catalog_database
    from catalog.api import timers

    monkeypatch.setattr(timers, "catalog_timers", _CATALOG_TIMERS["catalog"])


class OpenedPool(BaseModel):
    """A pool on the event loop of a thread of its own, and that loop, which a coroutine that awaits the pool runs on."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    database: Database
    loop: BlockingPortal

    def run[R](self, call: Callable[..., Awaitable[R]], /, *args: Any, **kwargs: Any) -> R:  # noqa: ANN401 — the coroutine's own arguments
        """``call(*args, database=<this pool>, **kwargs)`` on this pool's loop, as a service runs a coroutine that awaits
        its pool on the loop the pool was opened on."""
        return self.loop.call(partial(call, *args, database=self.database, **kwargs))


def pool_settings(
    server: PostgresServer, database: PostgresDatabase, credentials: Path, credential: IssuedCredential, *, role: str, pool_size: int = 1
) -> DatabaseSettings:
    """The settings of a pool of ``pool_size`` connections, one unless named, acting as the base role ``role`` on ``database`` at
    ``server``, on ``credential`` rendered under ``credentials`` as the kubelet writes a mounted Secret."""
    database_credentials.render(credentials, credential)
    return DatabaseSettings.model_validate(
        {
            "database_host": "127.0.0.1",
            "database_port": server.port,
            "database_name": database.name,
            "database_credentials_dir": credentials,
            "database_role": role,
            "database_sslmode": "verify-full",
            "database_sslrootcert": str(server.ca_file),
            "database_pool_size": pool_size,
            "database_acquire_timeout_seconds": _ACQUIRE_TIMEOUT_SECONDS,
        }
    )


@contextmanager
def opened_pool(
    server: PostgresServer,
    database: PostgresDatabase,
    credentials: Path,
    credential: IssuedCredential,
    *,
    role: str,
    application_name: str,
    pool_size: int = 1,
) -> Generator[OpenedPool]:
    """A pool of ``pool_size`` connections, one unless named, acting as the base role ``role`` on ``database`` at ``server``, on
    ``credential`` rendered under ``credentials`` as the kubelet writes a mounted Secret, its connections reporting
    ``application_name``.

    The pool runs on an event loop of its own thread, as a service's runs on its process's loop, so code the test runs on
    another thread reads through it (`Database.read_blocking`) as a service's threads do: a maintenance pass, a door's
    commit judging the contract it keeps. A coroutine that awaits the pool, as a service's own loop runs one, is run on
    that loop (``loop.call``).
    """
    settings = pool_settings(server, database, credentials, credential, role=role, pool_size=pool_size)
    with start_blocking_portal() as portal:
        pool = portal.call(partial(open_database, settings, application_name=application_name))
        try:
            yield OpenedPool(database=pool, loop=portal)
        finally:
            portal.call(pool.dispose)


@pytest.fixture
def opened_maintenance_pool(
    postgres: PostgresServer, postgres_database: PostgresDatabase, issue_credential: CredentialIssuer, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[OpenedPool]:
    """This test's database as maintenance reaches it (`opened_pool`), on a credential the store's engine issued it. The
    catalog a test builds beside it (`catalog_database`) reaches the same database, so a policy set at the catalog's door
    is the one this pool reads. One of maintenance's coroutines runs on its loop, as the worker runs it: ``.run(...)``."""
    credential = issue_credential(ROLES.maintenance)
    with opened_pool(
        postgres,
        postgres_database,
        tmp_path_factory.mktemp("maintenance-credential"),
        credential,
        role=ROLES.maintenance,
        application_name=MAINTENANCE_APPLICATION_NAME,
    ) as opened:
        yield opened


@pytest.fixture
def maintenance_worker_database(
    postgres: PostgresServer,
    postgres_database: PostgresDatabase,
    issue_credential: CredentialIssuer,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> PostgresDatabase:
    """This test's database as a maintenance worker's own start reaches it (`maintenance.runtime.standing`): the
    ``RASK_DATABASE_*`` environment set to a credential the store's engine issued maintenance, acting as its base role, so
    what the worker writes there is judged by maintenance's grants."""
    _point_a_service_at(postgres, postgres_database, issue_credential(ROLES.maintenance), tmp_path_factory, monkeypatch, role=ROLES.maintenance)
    return postgres_database


@pytest.fixture
def maintenance_database(opened_maintenance_pool: OpenedPool) -> Database:
    """Maintenance's pool on this test's database (`opened_maintenance_pool`), as a pass on a thread of its own reads
    through it."""
    return opened_maintenance_pool.database


@pytest.fixture
def catalog_pool(
    postgres: PostgresServer, postgres_database: PostgresDatabase, catalog_credential: IssuedCredential, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Database]:
    """The catalog's pool on this test's database (`opened_pool`), on the credential `catalog_database` renders, for a
    test that drives a door's service without a request: a commit there judges the contract it keeps through it."""
    with opened_pool(
        postgres,
        postgres_database,
        tmp_path_factory.mktemp("catalog-credential"),
        catalog_credential,
        role=ROLES.catalog,
        application_name=CATALOG_APPLICATION_NAME,
    ) as opened:
        yield opened.database


@pytest.fixture
def stoppable_catalog_database(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Iterator[PostgresServer]:
    """The catalog's database on a server of this test's own, which the test stops (:meth:`PostgresServer.stop`) to take
    the database away, as an operator or a failover does: every session ends and every new connection is refused.

    A catalog app built after it reaches that database as `catalog_database` points one at the worker's, on a credential
    the store's engine issued. The server is never started again, so no other test meets a server a test stopped, and
    one stopped mid-test leaves its teardown nothing to do.
    """
    with _serving(tmp_path_factory) as server:
        database = server.create_database()
        credential = database_credentials.issue(database.issuer_url, base=ROLES.catalog)
        _point_a_service_at(server, database, credential, tmp_path_factory, monkeypatch)
        yield server


def _point_a_service_at(
    server: PostgresServer,
    database: PostgresDatabase,
    credential: IssuedCredential,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    role: str = ROLES.catalog,
) -> None:
    """Set the ``RASK_DATABASE_*`` environment a service's start reads to ``database`` on ``server``, on ``credential``
    rendered as the kubelet writes a mounted Secret, acting as the base role ``role`` (the catalog's unless named), with
    a pool of ONE connection."""
    credentials = tmp_path_factory.mktemp(f"{role}-credential")
    database_credentials.render(credentials, credential)
    for name, value in {
        "RASK_DATABASE_HOST": "127.0.0.1",
        "RASK_DATABASE_PORT": str(server.port),
        "RASK_DATABASE_NAME": database.name,
        "RASK_DATABASE_CREDENTIALS_DIR": str(credentials),
        "RASK_DATABASE_ROLE": role,
        "RASK_DATABASE_SSLMODE": "verify-full",
        "RASK_DATABASE_SSLROOTCERT": str(server.ca_file),
        "RASK_DATABASE_POOL_SIZE": "1",
        "RASK_DATABASE_ACQUIRE_TIMEOUT_SECONDS": str(_ACQUIRE_TIMEOUT_SECONDS),
    }.items():
        monkeypatch.setenv(name, value)
