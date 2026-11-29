"""A pool reaches the catalog's database only over TLS it verifies ([[LH-614]], ADR 0220, ADR 0230 §8).

Every hop that leaves the release is verified TLS, the platform's Postgres among them: a pool dials it `verify-full`, so
a server whose certificate its root does not sign for the host it dialled is refused before any credential is shown.
The suite's server serves TLS under a CA minted for the run (`tests.postgres_server`), its certificate naming 127.0.0.1,
and every pool the suite opens verifies it against that CA. The server this test's pool must refuse is that one, under
a root that did not sign it, or reached at a host its certificate does not name (`localhost`), which a mode that checks
only the chain (`verify-ca`, or `require` with a root) would admit.
"""

from pathlib import Path

import pytest
from sqlalchemy import literal
from sqlmodel import select

from lakehouse.database import DatabaseSettings, open_database
from lakehouse.problems.ns_errors import DatabaseUnansweredError
from tests import database_credentials
from tests.certificates import mint_ca
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "stranger_root", "refusal"),
    [
        pytest.param("127.0.0.1", True, "certificate verify failed", id="a-root-that-did-not-sign-it"),
        pytest.param("localhost", False, 'does not match host name "localhost"', id="a-host-its-certificate-does-not-name"),
    ],
)
async def test_a_pool_refuses_a_server_it_cannot_verify(
    host: str,
    stranger_root: bool,
    refusal: str,
    postgres: PostgresServer,
    postgres_database: PostgresDatabase,
    issue_credential: database_credentials.CredentialIssuer,
    tmp_path: Path,
) -> None:
    files = tmp_path / "credential"
    files.mkdir()
    database_credentials.render(files, issue_credential(ROLES.catalog))
    root = mint_ca(tmp_path, "stranger").certificate_file if stranger_root else postgres.ca_file
    pool = open_database(
        DatabaseSettings.model_validate(
            {
                "database_host": host,
                "database_port": postgres.port,
                "database_name": postgres_database.name,
                "database_credentials_dir": files,
                "database_role": ROLES.catalog,
                "database_sslmode": "verify-full",
                "database_sslrootcert": root,
                "database_pool_size": 1,
            }
        ),
        application_name="rask-test",
    )
    try:
        with pytest.raises(DatabaseUnansweredError) as refused:
            async with pool.reading() as session:
                await session.exec(select(literal(1)))
    finally:
        await pool.dispose()

    assert refusal in str(refused.value.__cause__)
