"""The suite's Postgres: the development fixture's pinned server, one per xdist worker, and a database per test.

`make postgres` exports the server to `.localbin/postgres`; it needs glibc 2.39 or newer. The development fixture's
`provision.sql` makes the catalog's roles, and the server checks each issued credential's password and expiry.
"""

import asyncio
import os
import pathlib
import pwd
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from typing import Final

import psycopg
from psycopg import sql
from pydantic import BaseModel, ConfigDict
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from catalog.core.schema import MigrateSettings, MigrationRoles, migrate, upgrade
from lakehouse.database import SCHEMA
from tests import database_credentials
from tests.certificates import mint_ca, mint_server_certificate
from tests.loopback import free_ports


#: Where `make postgres` exports the server, and where `dagger call test` puts it.
POSTGRES_INSTALL: Final = pathlib.Path(__file__).resolve().parent.parent / ".localbin" / "postgres"

#: The superuser initdb creates; local trust authentication, so it has no password.
SUPERUSER: Final = "rask"

#: Issued login roles are named `v-...`; the server checks their password and `VALID UNTIL`, and trusts every other role.
#: The line must come first in `pg_hba.conf`, ahead of the loopback trust.
_ISSUED_CREDENTIALS_AUTHENTICATE: Final = "host all /^v- 127.0.0.1/32 scram-sha-256\n"

#: The database each test's own is cloned from.
TEMPLATE: Final = "rask_template"

#: The development fixture's statements that create the catalog's database and roles.
PROVISION_SQL: Final = pathlib.Path(__file__).resolve().parent.parent / "deploy" / "fixtures" / "postgres" / "chart" / "files" / "provision.sql"

#: Durability off, for speed: nothing here outlives a crash.
_THROWAWAY_SETTINGS: Final = ("fsync=off", "full_page_writes=off", "synchronous_commit=off", "jit=off")

_TLS_SETTINGS: Final = ("ssl=on", "ssl_cert_file=server.crt", "ssl_key_file=server.key")

#: The account the server runs as when the suite runs as root, as in CI: Postgres refuses to run as root.
_UNPRIVILEGED: Final = "nobody"

#: How long a fast shutdown may take before the server is killed.
_STOP_SECONDS: Final = 30
#: How long the template's migration may take, its connection included.
_MIGRATION_SECONDS: Final = 120


class PostgresInstallMissingError(FileNotFoundError):
    """No server in the install directory the suite reads."""


class CatalogRoles(BaseModel):
    """The catalog's three base roles, the issuer of credentials, and the role that ends sessions."""

    model_config = ConfigDict(frozen=True)

    migrator: str = "rask_migrator"
    catalog: str = "rask_catalog"
    maintenance: str = "rask_maintenance"
    issuer: str = "rask_issuer"
    ender: str = "rask_session_ender"


ROLES: Final = CatalogRoles()


class PostgresDatabase(BaseModel):
    """One test's database: `url` logs in as the superuser, `issuer_url` as the role that issues credentials."""

    model_config = ConfigDict(frozen=True)

    name: str
    url: str
    issuer_url: str


class PostgresServer:
    """One server on a loopback TCP port, with TLS under a CA of its own (`ca_file`). Its data and log are under `root`.

    When the suite runs as root, the server runs as `nobody` on a data directory outside pytest's tree, removed when it
    stops. Any later pytest process resets that tree to 0700 (pytest 9.1.1), and a server that can no longer reach its
    files stops at its next checkpoint.

    It listens on TCP only: a socket under pytest's temporary path exceeds the 107-byte limit on a socket's path.

    Raises:
        PostgresInstallMissingError: `install` holds no server.
    """

    def __init__(self, install: pathlib.Path, root: pathlib.Path) -> None:
        bin_dirs = sorted(install.glob("lib/postgresql/*/bin"))
        if not bin_dirs or not (bin_dirs[-1] / "postgres").is_file():
            raise PostgresInstallMissingError(f"no Postgres server under {install}: `make postgres` exports the development fixture's pinned one")
        self._bin = bin_dirs[-1]
        self._env = {"PATH": os.environ.get("PATH", ""), "LD_LIBRARY_PATH": str(install / "libs")}
        self._account = _UNPRIVILEGED if os.geteuid() == 0 else None
        self._own_directory = None if self._account is None else _directory_owned_by(self._account)
        self._data = (root if self._own_directory is None else self._own_directory) / "data"
        try:
            # A deployed database orders text by a language's collation, so an order that holds only by code point must fail
            # here too. This ICU locale ignores punctuation as glibc's `en_US.utf8` does, and needs no locale on the host.
            self._run(
                "initdb",
                *("-D", str(self._data), "-U", SUPERUSER, "--auth=trust", "-E", "UTF8", "--no-locale"),
                *("--locale-provider=icu", "--icu-locale=en-US-u-ka-shifted", "--no-sync", "--no-instructions"),
            )
            hba = self._data / "pg_hba.conf"
            hba.write_text(_ISSUED_CREDENTIALS_AUTHENTICATE + hba.read_text(encoding="utf-8"), encoding="utf-8")
            ca = mint_ca(root, "postgres-ca")
            account = None if self._account is None else pwd.getpwnam(self._account)
            mint_server_certificate(ca, self._data, host="127.0.0.1", owner=None if account is None else (account.pw_uid, account.pw_gid))
            self.ca_file = ca.certificate_file
            self._process, self.port = self._start(root)
        except BaseException:
            self._remove_own_directory()
            raise

    def _run(self, program: str, *args: str) -> None:
        done = subprocess.run([str(self._bin / program), *args], env=self._env, user=self._account, check=False, capture_output=True)
        if done.returncode != 0:
            raise RuntimeError(f"{program} exited {done.returncode}: {done.stderr.decode(errors='replace')[-2000:]}")

    def _start(self, root: pathlib.Path) -> tuple[subprocess.Popen[bytes], int]:
        """Start the server on a free port, retried on a new one when another worker took it in between."""
        failures: list[str] = []
        for attempt in range(3):
            (port,) = free_ports(1)
            settings = [f"-c{setting}" for setting in (*_THROWAWAY_SETTINGS, *_TLS_SETTINGS, "listen_addresses=127.0.0.1", "unix_socket_directories=")]
            log = root / f"postgres-{attempt}.log"
            # A file, because nothing reads a running server's output and a full pipe would block it.
            with log.open("wb") as output:
                process = subprocess.Popen(
                    [str(self._bin / "postgres"), "-D", str(self._data), "-p", str(port), *settings],
                    env=self._env,
                    user=self._account,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                )
            if self._serves(process, port):
                return process, port
            process.kill()
            process.wait(timeout=10)
            failures.append(log.read_text(errors="replace")[-2000:])
        raise RuntimeError(f"Postgres did not start: {failures}")

    @staticmethod
    def _conninfo(port: int, database: str) -> str:
        return f"postgresql://{SUPERUSER}@127.0.0.1:{port}/{database}"

    @staticmethod
    def _issuer_conninfo(port: int, database: str) -> str:
        return f"postgresql://{ROLES.issuer}@127.0.0.1:{port}/{database}"

    def _serves(self, process: subprocess.Popen[bytes], port: int) -> bool:
        """Whether this server answers on `port` within 30 s; False as soon as it exits.

        Another worker's server may have bound the port first, so the answering server's data directory is compared too.
        """
        deadline = time.monotonic() + 30
        while process.poll() is None and time.monotonic() < deadline:
            try:
                with psycopg.connect(self._conninfo(port, "postgres"), connect_timeout=1) as connection:
                    row = connection.execute("SHOW data_directory").fetchone()
            except psycopg.OperationalError:
                time.sleep(0.05)
                continue
            return process.poll() is None and row is not None and pathlib.Path(str(row[0])).resolve() == self._data.resolve()
        return False

    def build_template(self, scratch: pathlib.Path) -> None:
        """Provision the catalog's roles and the template, and migrate the template to the newest revision.

        The migration logs in with an issued migrator credential, written under `scratch`.
        """
        self._provision(TEMPLATE, scratch)
        migrator = database_credentials.issue(self._issuer_conninfo(self.port, TEMPLATE), base=ROLES.migrator)
        credentials = scratch / "migrator"
        credentials.mkdir()
        database_credentials.render(credentials, migrator)
        asyncio.run(asyncio.wait_for(migrate(self.migrate_settings(TEMPLATE, credentials)), timeout=_MIGRATION_SECONDS))

    def _provision(self, database: str, scratch: pathlib.Path) -> None:
        """Run the fixture's `provision.sql` as the superuser, creating `database`.

        It requires a password file for the issuer, though this server trusts the issuer over loopback.
        """
        issuer_password = scratch / "issuer-password"
        issuer_password.write_text(secrets.token_hex(16), encoding="utf-8")
        variables = [arg for name, role in ROLES.model_dump().items() for arg in ("-v", f"{name}={role}")]
        done = subprocess.run(
            [
                str(self._bin / "psql"),
                *("-X", "-q", "-h", "127.0.0.1", "-p", str(self.port), "-U", SUPERUSER, "-d", "postgres"),
                *variables,
                *("-v", f"database={database}", "-v", f"issuer_password_file={issuer_password}", "-f", str(PROVISION_SQL)),
            ],
            env=self._env,
            check=False,
            capture_output=True,
        )
        if done.returncode != 0:
            raise RuntimeError(f"provision.sql exited {done.returncode}: {done.stderr.decode(errors='replace')[-2000:]}")

    def migrate_settings(self, database: str, credentials: pathlib.Path) -> MigrateSettings:
        """The migration command's settings, with its credential in the files of `credentials`."""
        return self._migrate_settings(database, {"database_credentials_dir": credentials})

    def migrate_settings_from_the_store(self, database: str, engine_role: str) -> MigrateSettings:
        """The migration Job's settings: the secret store the environment names issues the credential, as `engine_role`."""
        return self._migrate_settings(database, {"database_credentials_mount": "database", "database_engine_role": engine_role})

    def _migrate_settings(self, database: str, source: dict[str, object]) -> MigrateSettings:
        return MigrateSettings.model_validate(
            {
                "database_host": "127.0.0.1",
                "database_port": self.port,
                "database_name": database,
                "database_role": ROLES.migrator,
                "database_sslmode": "verify-full",
                "database_sslrootcert": str(self.ca_file),
                "database_catalog_role": ROLES.catalog,
                "database_maintenance_role": ROLES.maintenance,
                **source,
            }
        )

    def database_at(self, database: PostgresDatabase, revision: str) -> None:
        """Drop `database`'s schema with its rows and rebuild it at `revision`.

        A test of a revision that moves data starts here at the revision before it, writes rows, then applies the one it
        proves with `migrate_to`. It names both revisions literally, and a later revision never changes them.
        """
        with psycopg.connect(database.url, autocommit=True) as superuser:
            superuser.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(SCHEMA)))
            superuser.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(database.name), sql.Identifier(ROLES.migrator)))
        self.migrate_to(database, revision)

    def migrate_to(self, database: PostgresDatabase, revision: str) -> None:
        """Apply the catalog's revisions to `database` up to `revision`, in one transaction, as the migrator role.

        Alembic refuses a database already past `revision`: there are no down migrations.
        """
        engine = create_engine(f"postgresql+psycopg://{SUPERUSER}@127.0.0.1:{self.port}/{database.name}", poolclass=NullPool)
        try:
            with engine.begin() as connection:
                connection.execute(text(f'SET LOCAL ROLE "{ROLES.migrator}"'))
                upgrade(connection, MigrationRoles(catalog=ROLES.catalog, maintenance=ROLES.maintenance), revision)
        finally:
            engine.dispose()

    def create_database(self) -> PostgresDatabase:
        """A new database cloned from the template, under a name of its own."""
        name = f"test_{uuid.uuid4().hex[:16]}"
        with psycopg.connect(self._conninfo(self.port, "postgres"), autocommit=True) as connection:
            connection.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(name), sql.Identifier(TEMPLATE)))
        return PostgresDatabase(name=name, url=self._conninfo(self.port, name), issuer_url=self._issuer_conninfo(self.port, name))

    def drop_database(self, database: PostgresDatabase) -> None:
        """Drop a test's database, closing any connection the test left open."""
        with psycopg.connect(self._conninfo(self.port, "postgres"), autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database.name)))

    def stop(self) -> None:
        """End every session and stop the server. It may be called again on a stopped server.

        The data directory stays, unless it is the one the server made for itself when run as root.
        """
        if self._process.poll() is None:
            self._process.send_signal(signal.SIGINT)
            try:
                self._process.wait(timeout=_STOP_SECONDS)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        self._remove_own_directory()

    def _remove_own_directory(self) -> None:
        if self._own_directory is not None:
            shutil.rmtree(self._own_directory)
            self._own_directory = None


def _directory_owned_by(account: str) -> pathlib.Path:
    """A new directory outside pytest's tree that only `account` may enter."""
    made = pathlib.Path(tempfile.mkdtemp(prefix="rask-postgres-"))
    entry = pwd.getpwnam(account)
    os.chown(made, entry.pw_uid, entry.pw_gid)
    return made
