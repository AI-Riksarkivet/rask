"""The catalog's database credential expires and is renewed without a restart ([[LH-614]], ADR 0230 §8).

The secret store's database engine issues each consumer an expiring login role in its base role, and the credential
reaches the pod as two files the kubelet replaces before the lease ends. The catalog reads both files at every new
connection, recycles a connection inside its credential's life, and acts as its base role whichever credential opened
the session. Each credential here is issued and ended as the engine does it, with the chart's own statements, logged in
as the issuer `provision.sql` makes (`tests.database_credentials`), on the suite's real Postgres, which checks its
password and its expiry; the doors are driven over HTTP under authorization.

* Across one credential's lease end, with the next one in the files, every request is answered.
* A credential revoked early is the outage a new one heals: the door answers unavailable, then answers again.
* The migrator's, the catalog's and maintenance's credentials each reach only their role's grants, and none owns
  anything when its lease ends, so each is dropped.
"""

import asyncio
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import LiteralString

import httpx2
import psycopg
import pytest
from fastapi import FastAPI
from psycopg import sql

from catalog.api.dependencies import get_control_emitter
from catalog.core.schema import migrate
from tests import database_credentials
from tests.control_emitter_double import ControlEmitterDouble
from tests.database_credentials import CredentialIssuer, IssuedCredential
from tests.governed_catalog import GovernedCatalog
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


#: The Lance Namespace spec's error code a stock client reads for a retryable outage (`spec.yaml`).
SERVICE_UNAVAILABLE = 17
PRINCIPALS = "/management/v1/access/principals"
#: A principal holding no grant, whose offboarding record is what every request here reads back.
CAROL = "dex~carol"
#: The lease the expiry test's first credential is issued with: long enough for the catalog to start and record carol's
#: offboarding on it, and short enough that its end falls inside the test.
_LEASE = timedelta(seconds=10)


@pytest.fixture
def recycled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A catalog built after this replaces a pooled connection a second after it opened, so a credential the store
    replaces is the next connection's soon."""
    monkeypatch.setenv("RASK_DATABASE_RECYCLE_SECONDS", "1")


@pytest.fixture
def renewing(catalog_credential: IssuedCredential, governed_catalog: GovernedCatalog) -> tuple[GovernedCatalog, IssuedCredential]:
    """The catalog on the credential the store issued it, with carol's offboarding recorded for the reads to answer."""
    recorder = ControlEmitterDouble()
    app = governed_catalog.client.app
    assert isinstance(app, FastAPI)
    app.dependency_overrides[get_control_emitter] = lambda: recorder
    governed_catalog.store.write((governed_catalog.person("root"), "admin", "estate:rask"))
    recorded = governed_catalog.client.delete(f"{PRINCIPALS}/{CAROL}", headers=governed_catalog.bearer("root"))
    assert recorded.status_code == 200, recorded.text
    return governed_catalog, catalog_credential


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
    """Whether the server refuses ``statement`` on a session ``credential`` opened, acting as its base role as the
    catalog's sessions do."""
    with psycopg.connect(
        host="127.0.0.1", port=port, dbname=database.name, user=credential.username, password=credential.password, options=f"-c role={credential.base}"
    ) as connection:
        try:
            connection.execute(statement)
        except psycopg.errors.InsufficientPrivilege:
            return True
    return False


def test_each_issued_credential_reaches_only_its_roles_grants_and_owns_nothing(
    postgres: PostgresServer, catalog_database: PostgresDatabase, issue_credential: CredentialIssuer, tmp_path: Path
) -> None:
    url = catalog_database.url
    migrator, catalog, maintenance = (issue_credential(role) for role in (ROLES.migrator, ROLES.catalog, ROLES.maintenance))
    # The release's database is the migrator's, which owns the schema it creates; the suite's clone is the superuser's.
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute("DROP SCHEMA rask CASCADE")
        connection.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(catalog_database.name), sql.Identifier(ROLES.migrator)))
    credentials = tmp_path / "migrator"
    credentials.mkdir()
    database_credentials.render(credentials, migrator)
    asyncio.run(migrate(postgres.migrate_settings(catalog_database.name, credentials)))
    with psycopg.connect(url, autocommit=True) as connection:
        owners = {str(row[0]) for row in connection.execute("SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname = 'rask'")}
    refused = (
        _refused(catalog, catalog_database, postgres.port, "CREATE TABLE rask.made_by_the_catalog (n int)"),
        _refused(maintenance, catalog_database, postgres.port, "SELECT count(*) FROM rask.principals"),
    )
    issued = (migrator, catalog, maintenance)
    revoked = [database_credentials.revoke(catalog_database.issuer_url, credential) for credential in issued]
    remaining = [database_credentials.role_exists(url, credential.username) for credential in issued]

    assert (owners, refused, revoked, remaining) == ({ROLES.migrator}, (True, True), [True, True, True], [False, False, False])
