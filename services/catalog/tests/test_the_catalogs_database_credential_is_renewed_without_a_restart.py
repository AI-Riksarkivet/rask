"""The catalog's database credential expires and is renewed without a restart.

The secret store issues an expiring login in the catalog's base role, and the kubelet writes it into the pod as two files
before the last one ends. The tests issue and revoke credentials with the chart's own statements, as the store does.
"""

import asyncio
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import LiteralString

import httpx
import httpx2
import psycopg
import pytest
from psycopg import sql
from sqlalchemy import literal
from sqlmodel import select

from catalog.core.config import DATABASE_APPLICATION_NAME
from catalog.core.schema import migrate
from lakehouse.database import DatabaseSettings, open_database
from lakehouse.problems.ns_errors import DatabaseUnansweredError
from tests import database_credentials
from tests.control_emitter_double import ControlEmitterDouble
from tests.database_credentials import CredentialIssuer, IssuedCredential
from tests.governed_catalog import GovernedCatalog
from tests.postgres_server import ROLES, SUPERUSER, PostgresDatabase, PostgresServer
from tests.secret_store_double import SecretStoreDouble


#: The Lance Namespace spec's code for a retryable outage.
SERVICE_UNAVAILABLE = 17
PRINCIPALS = "/management/v1/access/principals"
#: A principal with no grant. Every request here reads back the record of her offboarding.
CAROL = "dex~carol"
#: The secret store's role for the migration's credential, which the chart names `<release>-migrator`.
_MIGRATOR_ENGINE_ROLE = "rask-migrator"
#: Long enough for the catalog to start and record carol's offboarding, short enough to end inside the test.
_LEASE = timedelta(seconds=10)


@pytest.fixture
def recycled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A catalog built after this replaces each pooled connection a second after it opened, and so reads the files again."""
    monkeypatch.setenv("RASK_DATABASE_RECYCLE_SECONDS", "1")


@pytest.fixture
def renewing(catalog_credential: IssuedCredential, administered: tuple[GovernedCatalog, ControlEmitterDouble]) -> tuple[GovernedCatalog, IssuedCredential]:
    """The catalog on the credential the store issued it, with carol's offboarding recorded."""
    catalog, _ = administered
    recorded = catalog.client.delete(f"{PRINCIPALS}/{CAROL}", headers=catalog.bearer("root"))
    assert recorded.status_code == 200, recorded.text
    return catalog, catalog_credential


def _read(catalog: GovernedCatalog) -> httpx2.Response:
    return catalog.client.get(f"{PRINCIPALS}/{CAROL}", headers=catalog.bearer("root"))


@pytest.mark.usefixtures("recycled")
@pytest.mark.parametrize("catalog_lease", [pytest.param(_LEASE, id="a-ten-second-lease")])
def test_every_request_is_answered_across_a_credentials_lease_end(
    renewing: tuple[GovernedCatalog, IssuedCredential], catalog_database: PostgresDatabase, issue_credential: CredentialIssuer
) -> None:
    catalog, first = renewing
    answered = [_read(catalog).status_code]
    # The store issues the next credential before the lease ends, and the kubelet writes it into the pod's files.
    database_credentials.render(Path(os.environ["RASK_DATABASE_CREDENTIALS_DIR"]), issue_credential(ROLES.catalog))
    while datetime.now(UTC) < first.valid_until:
        answered.append(_read(catalog).status_code)
        time.sleep(0.1)
    left_behind = database_credentials.sessions_of(catalog_database.url, first.username) == 0
    # At the lease's end the engine revokes it, whether or not the catalog has left it.
    revoked = database_credentials.revoke(catalog_database.issuer_url, first)
    answered += [_read(catalog).status_code for _ in range(5)]

    assert (left_behind, revoked, set(answered)) == (True, True, {200})


@pytest.mark.usefixtures("recycled")
def test_a_credential_revoked_early_is_the_outage_a_new_one_heals(
    renewing: tuple[GovernedCatalog, IssuedCredential], catalog_database: PostgresDatabase, issue_credential: CredentialIssuer
) -> None:
    catalog, first = renewing
    revoked = database_credentials.revoke(catalog_database.issuer_url, first)
    refused = _read(catalog)
    database_credentials.render(Path(os.environ["RASK_DATABASE_CREDENTIALS_DIR"]), issue_credential(ROLES.catalog))
    healed = _read(catalog)

    assert (revoked, refused.status_code, refused.json().get("code"), healed.status_code) == (True, 503, SERVICE_UNAVAILABLE, 200)


def _refused(credential: IssuedCredential, database: PostgresDatabase, port: int, statement: LiteralString) -> bool:
    """Whether the server refuses `statement` to `credential` acting as its base role, as the catalog's sessions do."""
    with psycopg.connect(
        host="127.0.0.1", port=port, dbname=database.name, user=credential.username, password=credential.password, options=f"-c role={credential.base}"
    ) as connection:
        try:
            connection.execute(statement)
        except psycopg.errors.InsufficientPrivilege:
            return True
    return False


def test_each_issued_credential_reaches_only_its_roles_grants_and_owns_nothing(
    postgres: PostgresServer,
    catalog_database: PostgresDatabase,
    issue_credential: CredentialIssuer,
    secret_store: SecretStoreDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = catalog_database.url
    migrator, catalog, maintenance = (issue_credential(role) for role in (ROLES.migrator, ROLES.catalog, ROLES.maintenance))
    # The release's database is the migrator's, which owns the schema it creates; the suite's clone is the superuser's.
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute("DROP SCHEMA rask CASCADE")
        connection.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(catalog_database.name), sql.Identifier(ROLES.migrator)))
    issuing = secret_store.issue(_MIGRATOR_ENGINE_ROLE, username=migrator.username, password=migrator.password)
    # The store refuses to end the migration's login the first time it is asked, and does so the second.
    secret_store.revoke_self.mock(side_effect=[httpx.Response(403, json={"errors": ["permission denied"]}), httpx.Response(204)])
    # The migration Job is handed no credential files: the store issues it one.
    monkeypatch.delenv("RASK_DATABASE_CREDENTIALS_DIR")
    asyncio.run(migrate(postgres.migrate_settings_from_the_store(catalog_database.name, _MIGRATOR_ENGINE_ROLE)))
    with psycopg.connect(url, autocommit=True) as connection:
        owners = {str(row[0]) for row in connection.execute("SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname = 'rask'")}
    refused = (
        _refused(catalog, catalog_database, postgres.port, "CREATE TABLE rask.made_by_the_catalog (n int)"),
        _refused(maintenance, catalog_database, postgres.port, "SELECT count(*) FROM rask.principals"),
    )
    issued = (migrator, catalog, maintenance)
    revoked = [database_credentials.revoke(catalog_database.issuer_url, credential) for credential in issued]
    remaining = [database_credentials.role_exists(url, credential.username) for credential in issued]

    asked = (issuing.call_count, secret_store.revoke_self.call_count)
    assert (owners, refused, asked, revoked, remaining) == ({ROLES.migrator}, (True, True), (1, 2), [True, True, True], [False, False, False])


def _session(credential: IssuedCredential, database: PostgresDatabase, port: int) -> psycopg.Connection:
    """A session of `credential` on `database`, acting as its base role as the catalog's sessions do."""
    return psycopg.connect(
        host="127.0.0.1",
        port=port,
        dbname=database.name,
        user=credential.username,
        password=credential.password,
        options=f"-c role={credential.base}",
        autocommit=True,
    )


def _answers(session: psycopg.Connection) -> bool:
    """Whether `session` still reads a record its base role may read."""
    try:
        session.execute("SELECT count(*) FROM rask.principals")
    except psycopg.OperationalError:
        return False
    return True


def _sessions_of_dropped_roles(database: PostgresDatabase, *, within: float = 10.0) -> int:
    """How many sessions on `database` belong to a login role that is gone, waiting up to `within` seconds for none.

    An ended session tells its client before it leaves the server's list.
    """
    deadline = time.monotonic() + within
    with psycopg.connect(database.url, autocommit=True) as connection:
        while True:
            row = connection.execute(
                "SELECT count(*) FROM pg_stat_activity AS s WHERE s.datname = %s AND s.usesysid IS NOT NULL "
                "AND NOT EXISTS (SELECT FROM pg_roles AS r WHERE r.oid = s.usesysid)",
                (database.name,),
            ).fetchone()
            left = int(row[0]) if row is not None else 0
            if left == 0 or time.monotonic() > deadline:
                return left
            time.sleep(0.05)


def test_a_login_made_while_its_credential_is_revoked_ends_at_the_next_issue(
    postgres: PostgresServer, catalog_database: PostgresDatabase, issue_credential: CredentialIssuer
) -> None:
    revoked = issue_credential(ROLES.catalog)
    survivors: list[psycopg.Connection] = []
    # The login lands before the revocation commits, when the server still admits the role being dropped.
    ended = database_credentials.revoke(
        catalog_database.issuer_url, revoked, before_commit=lambda: survivors.append(_session(revoked, catalog_database, postgres.port))
    )
    try:
        issue_credential(ROLES.catalog)
        left = (_answers(survivors[0]), _sessions_of_dropped_roles(catalog_database))
    finally:
        survivors[0].close()

    assert (ended, left) == (True, (False, 0))


def test_the_issuer_ends_no_session_of_a_credential_that_stands(
    postgres: PostgresServer, catalog_database: PostgresDatabase, issue_credential: CredentialIssuer
) -> None:
    standing = issue_credential(ROLES.catalog)
    with _session(standing, catalog_database, postgres.port) as session, psycopg.connect(catalog_database.issuer_url, autocommit=True) as issuer:
        try:
            issuer.execute("SELECT pg_terminate_backend(%s)", (session.info.backend_pid,))
        except psycopg.errors.InsufficientPrivilege:
            refused = True
        else:
            refused = False
        # The one function it may call ends only the sessions of roles that are gone.
        swept = issuer.execute("SELECT rask_revocation.end_sessions_of_dropped_roles()").fetchone()
        left = (refused, swept, _answers(session))

    assert left == (True, (0,), True)


@pytest.mark.asyncio
async def test_the_pool_refuses_a_server_that_admits_its_login_with_no_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite's server admits its superuser on loopback with no password, as no server the pool trusts may.
    credentials = tmp_path / "no-password"
    credentials.mkdir()
    database_credentials.render(
        credentials, IssuedCredential(username=SUPERUSER, password="", base=ROLES.catalog, valid_until=datetime.now(UTC) + timedelta(hours=1))
    )
    monkeypatch.setenv("RASK_DATABASE_CREDENTIALS_DIR", str(credentials))
    database = open_database(DatabaseSettings(), application_name=DATABASE_APPLICATION_NAME)
    try:
        with pytest.raises(DatabaseUnansweredError):
            async with database.reading() as session:
                await session.exec(select(literal(1)))
    finally:
        await database.dispose()
