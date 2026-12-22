"""The suite's Postgres fixtures. They are a plugin so that a test can load them into a pytest session of its own."""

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
    """A Postgres holding the migrated template, stopped when the block ends. The test fails if the install is missing."""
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
    """One Postgres per worker; a test takes a database of its own on it with `postgres_database`. Never stop it: every
    later test on the worker uses it (`stoppable_catalog_database` is one a test may stop)."""
    with _serving(tmp_path_factory) as server:
        yield server


#: The database a test was given, which the report hook names when the test fails.
_POSTGRES_DATABASE: Final = pytest.StashKey[PostgresDatabase]()
#: Set once any phase of the test failed, so its database is kept.
_POSTGRES_KEEP: Final = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Name a failed test's kept database in its report."""
    report = yield
    database = item.stash.get(_POSTGRES_DATABASE, None)
    if report.failed and database is not None:
        item.stash[_POSTGRES_KEEP] = True
        report.sections.append(("postgres", f"database {database.name} kept: {database.url}"))
    return report


@pytest.fixture
def postgres_database(request: pytest.FixtureRequest, postgres: PostgresServer) -> Iterator[PostgresDatabase]:
    """A migrated database of this test's own: dropped when the test passes, kept when it fails.

    A kept database outlives the session, in the server's data directory under pytest's base temporary directory: `postgres
    -D <dir>` with the install's `libs` on `LD_LIBRARY_PATH` serves it again. When the suite runs as root, as in CI, the
    data directory is removed at the end of the session.
    """
    database = postgres.create_database()
    request.node.stash[_POSTGRES_DATABASE] = database
    yield database
    if not request.node.stash.get(_POSTGRES_KEEP, False):
        postgres.drop_database(database)


#: Short, so a path that asks for a second connection while it holds the pool's only one fails the test quickly.
_ACQUIRE_TIMEOUT_SECONDS: Final = 2


@pytest.fixture
def issue_credential(postgres_database: PostgresDatabase) -> Iterator[CredentialIssuer]:
    """A callable that issues a credential in a base role on this test's database, as the secret store's engine does; each
    is revoked at teardown."""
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
    """How long the catalog's credential lives; a test of its end overrides this fixture."""
    return timedelta(hours=1)


@pytest.fixture
def catalog_credential(issue_credential: CredentialIssuer, catalog_lease: timedelta) -> IssuedCredential:
    """The credential the catalog logs in with under `catalog_database` and `catalog_pool`."""
    return issue_credential(ROLES.catalog, lifetime=catalog_lease)


@pytest.fixture
def catalog_database(
    postgres: PostgresServer,
    postgres_database: PostgresDatabase,
    catalog_credential: IssuedCredential,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> PostgresDatabase:
    """This test's database, with the `RASK_DATABASE_*` environment of a catalog app built after this fixture set to it.

    The app acts as the catalog's base role, so a missing GRANT fails the test. Its pool has one connection, so a request
    path that takes a second one inside a transaction fails too; a test that sends two requests at once raises
    `RASK_DATABASE_POOL_SIZE`.

    The timers that relay owed events, settle owed steps and expire idempotency keys do not run, because a tick would
    take the only connection or change rows the test reads. A test ticks them itself, or takes `relay_on_its_timer`.
    """
    _point_a_service_at(postgres, postgres_database, catalog_credential, tmp_path_factory, monkeypatch)
    from catalog.api import timers

    # Kept from the first test on, when the module's own function is still in place.
    _CATALOG_TIMERS.setdefault("catalog", timers.catalog_timers)
    monkeypatch.setattr(timers, "catalog_timers", _without_the_relay)
    return postgres_database


#: The unpatched `catalog.api.timers.catalog_timers`, which `catalog_database` filters.
_CATALOG_TIMERS: Final[dict[str, Callable[[Any], dict[str, Any]]]] = {}


def _without_the_relay(settings: Any) -> dict[str, Any]:  # noqa: ANN401 — the catalog's Settings and its timers
    from catalog.api.timers import EVENTS_RELAY_TIMER, IDEMPOTENCY_EXPIRY_TIMER, OWED_STEPS_TIMER

    ticked_by_the_test = {EVENTS_RELAY_TIMER, OWED_STEPS_TIMER, IDEMPOTENCY_EXPIRY_TIMER}
    return {name: timer for name, timer in _CATALOG_TIMERS["catalog"](settings).items() if name not in ticked_by_the_test}


@pytest.fixture
def relay_on_its_timer(catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    """A catalog built after this fixture runs every timer `catalog_database` leaves out, as a deployed one does."""
    del catalog_database
    from catalog.api import timers

    monkeypatch.setattr(timers, "catalog_timers", _CATALOG_TIMERS["catalog"])


class OpenedPool(BaseModel):
    """A pool and the event loop it was opened on, which runs on a thread of its own."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    database: Database
    loop: BlockingPortal

    def run[R](self, call: Callable[..., Awaitable[R]], /, *args: Any, **kwargs: Any) -> R:  # noqa: ANN401 — the coroutine's own arguments
        """Run the coroutine `call(*args, database=<this pool>, **kwargs)` on the pool's loop, the only one that may await it."""
        return self.loop.call(partial(call, *args, database=self.database, **kwargs))


def pool_settings(
    server: PostgresServer, database: PostgresDatabase, credentials: Path, credential: IssuedCredential, *, role: str, pool_size: int = 1
) -> DatabaseSettings:
    """The settings of a pool acting as the base role `role`; `credential` is written into the directory `credentials`."""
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
    """A pool acting as the base role `role`, on an event loop of its own thread, closed when the block ends.

    The test's thread reads through it with `Database.read_blocking`, as a service's threads do; a coroutine that awaits
    the pool goes through `OpenedPool.run`.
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
    """Maintenance's pool on this test's database, acting as its base role. A catalog built on `catalog_database` in the
    same test shares the database."""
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
    """This test's database, with the `RASK_DATABASE_*` environment a maintenance worker's start reads set to it, acting as
    maintenance's base role."""
    _point_a_service_at(postgres, postgres_database, issue_credential(ROLES.maintenance), tmp_path_factory, monkeypatch, role=ROLES.maintenance)
    return postgres_database


@pytest.fixture
def maintenance_database(opened_maintenance_pool: OpenedPool) -> Database:
    """The database of `opened_maintenance_pool`, for a pass that runs on the test's thread."""
    return opened_maintenance_pool.database


@pytest.fixture
def catalog_pool(
    postgres: PostgresServer, postgres_database: PostgresDatabase, catalog_credential: IssuedCredential, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Database]:
    """The catalog's pool on this test's database, for a test that drives a door's service without a request."""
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
    """A server of this test's own, which a catalog app built after this fixture uses and the test may `stop()`.

    Stopping it ends every session and refuses every new connection. It cannot be started again.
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
    """Set the `RASK_DATABASE_*` environment a service's start reads to `database`, acting as `role`, with a pool of one."""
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
