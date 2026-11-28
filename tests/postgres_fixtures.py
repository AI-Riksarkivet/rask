"""The suite's Postgres fixtures, a pytest plugin the root `conftest.py` loads (`pytest_plugins`).

A plugin rather than root-conftest code, so a test can run a pytest session of its own against these fixtures
(`pytester`) and observe what a failing and a passing test leave behind.
"""

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Final

import pytest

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
    """
    _point_the_catalog_at(postgres, postgres_database, catalog_credential, tmp_path_factory, monkeypatch)
    return postgres_database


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
        _point_the_catalog_at(server, database, credential, tmp_path_factory, monkeypatch)
        yield server


def _point_the_catalog_at(
    server: PostgresServer, database: PostgresDatabase, credential: IssuedCredential, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Set the ``RASK_DATABASE_*`` environment a catalog app reads to ``database`` on ``server``, on ``credential`` rendered
    as the kubelet writes a mounted Secret, acting as the catalog's base role, with a pool of ONE connection."""
    credentials = tmp_path_factory.mktemp("catalog-credential")
    database_credentials.render(credentials, credential)
    for name, value in {
        "RASK_DATABASE_HOST": "127.0.0.1",
        "RASK_DATABASE_PORT": str(server.port),
        "RASK_DATABASE_NAME": database.name,
        "RASK_DATABASE_CREDENTIALS_DIR": str(credentials),
        "RASK_DATABASE_ROLE": ROLES.catalog,
        "RASK_DATABASE_POOL_SIZE": "1",
        "RASK_DATABASE_ACQUIRE_TIMEOUT_SECONDS": str(_ACQUIRE_TIMEOUT_SECONDS),
    }.items():
        monkeypatch.setenv(name, value)
