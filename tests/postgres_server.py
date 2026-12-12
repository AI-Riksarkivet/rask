"""The suite's Postgres: the development fixture's pinned server, run per xdist worker, and a database of each test's own.

The server is the one `deploy/fixtures/postgres/chart/values.yaml` pins, laid out as one relocatable directory by
`.dagger/postgres.go`: `make postgres` exports it to `.localbin/postgres`, and `dagger call test` copies it to the same
path inside its container. No docker and no host package is involved; the directory carries every shared library the
server loads that glibc does not provide, and needs glibc 2.39 or newer (the highest symbol version its libraries ask
for, libsystemd's, read with objdump on 2026-11-26 from the image's arm64 build): a host with an older glibc, Ubuntu
22.04's 2.35 among them, cannot run the export.

Running the suite as root is supported only in the CI lane's container (`dagger call test`): the server refuses root, so
it runs there as `nobody`, in a directory of its own (:class:`PostgresServer`).

The server holds the catalog's roles as the platform's DBA provisions them, by the development fixture's own
`provision.sql`: three base roles nobody logs in as, and the issuer the store's database engine logs in as. Every session
opened for the catalog or its migration is a credential issued and revoked as the engine does it
(:mod:`tests.database_credentials`), whose password and expiry the server checks, so a grant the issuer lacks or a
credential used past its lease fails offline as it would on the estate.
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

#: Every login role the store's engine issues is named `v-...`, and the suite's server checks its password and its
#: `VALID UNTIL` as the estate's does (SCRAM), ahead of the loopback trust every other role keeps.
_ISSUED_CREDENTIALS_AUTHENTICATE: Final = "host all /^v- 127.0.0.1/32 scram-sha-256\n"

#: The database each test's own is cloned from (`CREATE DATABASE … TEMPLATE`).
TEMPLATE: Final = "rask_template"

#: The statements the platform's DBA provisions the catalog's database and roles with, as the fixture's Job runs them.
PROVISION_SQL: Final = pathlib.Path(__file__).resolve().parent.parent / "deploy" / "fixtures" / "postgres" / "chart" / "files" / "provision.sql"

#: Durability buys a throwaway server nothing: no fsync, no full-page writes, commits acknowledged before the WAL flush.
_THROWAWAY_SETTINGS: Final = ("fsync=off", "full_page_writes=off", "synchronous_commit=off", "jit=off")

#: TLS under the server's own CA, its certificate and key in its data directory.
_TLS_SETTINGS: Final = ("ssl=on", "ssl_cert_file=server.crt", "ssl_key_file=server.key")

#: The account the server runs as when the suite runs as root (the Dagger lane): the server refuses to run as root.
_UNPRIVILEGED: Final = "nobody"

#: How long a fast shutdown may take before the server is killed.
_STOP_SECONDS: Final = 30


class PostgresInstallMissingError(FileNotFoundError):
    """No server in the install directory the suite reads."""


class CatalogRoles(BaseModel):
    """The catalog's three base roles, the issuer and the ender, as the platform's provisioning names them by default."""

    model_config = ConfigDict(frozen=True)

    migrator: str = "rask_migrator"
    catalog: str = "rask_catalog"
    maintenance: str = "rask_maintenance"
    issuer: str = "rask_issuer"
    ender: str = "rask_session_ender"


#: The roles every worker's server holds, cluster-wide.
ROLES: Final = CatalogRoles()


class PostgresDatabase(BaseModel):
    """A database of one test's own on the worker's server: reached as the superuser (``url``) and as the issuer the store's
    database engine logs in as (``issuer_url``)."""

    model_config = ConfigDict(frozen=True)

    name: str
    url: str
    issuer_url: str


class PostgresServer:
    """One server on a loopback TCP port, its log under ``root``, the worker's temporary directory.

    Run as the suite's own account, its data directory is under ``root`` too, so a kept database outlives the session.
    Run as ``nobody`` (the suite as root), nothing under pytest's temporary tree stays reachable to it: pytest makes every
    directory of that tree 0700, and each pytest process that makes a temporary directory without a ``--basetemp`` sets
    `pytest-of-<user>` back to 0700 (pytest 9.1.1, `TempPathFactory.getbasetemp`), as a test that runs pytest in a
    subprocess does. So there the data directory is one of the server's own under the system temporary directory, owned
    by ``nobody`` and removed when the server stops. The log needs no path: the server writes it through the file it
    inherits. Measured 2026-11-28 in the CI lane: a server running as ``nobody`` on data under pytest's tree stops at its
    first checkpoint after such a process starts, refused its own `global/pg_control`
    (`tests/integration/test_a_test_gets_a_postgres_database_of_its_own.py`).

    It listens on TCP only (`unix_socket_directories` empty): a socket under pytest's temporary path exceeds the 107-byte
    limit on a socket's path. It serves TLS under a CA minted for it (``ca_file``), so a pool verifies it as a pod verifies
    the platform's database (`verify-full`).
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
            # Every database orders text as a deployed one does, by a language's collation and not by code point: the
            # platform's and the fixture's databases take their cluster's default (the fixture's `en_US.utf8`, measured
            # 2026-11-29), and ICU's en-US with punctuation ignored at its first level orders an id as glibc's does
            # (`'a-c' < 'ab'` false under both), so an order that holds only under C fails here. ICU travels with this
            # install, where an OS locale may be missing.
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
            # A file, not a pipe: nothing reads a running server's output, and a full pipe would block it mid-session.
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
        """Whether this server answers on ``port`` within 30 s; False as soon as it exits.

        A connect alone does not say which server answered: another worker's may have bound the port first, so the
        answer counts only while this process runs and the server reports this server's data directory.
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
        """Provision the catalog's roles and the template every test's database is cloned from as the platform's DBA does,
        and migrate the template as the migration Job does (:func:`catalog.core.schema.migrate`), on a migrator credential
        issued as the store's database engine issues one, its files under ``scratch``.

        The template lives as long as the worker's server, one session, so its fixed name is enough: every session builds
        it again from the revisions it finds.
        """
        self._provision(TEMPLATE, scratch)
        migrator = database_credentials.issue(self._issuer_conninfo(self.port, TEMPLATE), base=ROLES.migrator)
        credentials = scratch / "migrator"
        credentials.mkdir()
        database_credentials.render(credentials, migrator)
        asyncio.run(migrate(self.migrate_settings(TEMPLATE, credentials)))

    def _provision(self, database: str, scratch: pathlib.Path) -> None:
        """Run the development fixture's `provision.sql` against this server as its superuser, as the platform's DBA runs it
        (docs/OPERATORS.md § 9), for the catalog's database ``database``. The issuer's password is a file of this run's
        own: the server trusts loopback, so no login reads it."""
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
        """What a lane gives the migration command, against ``database`` on this server: the credential in the files of
        ``credentials``."""
        return self._migrate_settings(database, {"database_credentials_dir": credentials})

    def migrate_settings_from_the_store(self, database: str, engine_role: str) -> MigrateSettings:
        """What the release gives the migration Job, against ``database`` on this server: a credential the store's database
        engine, under the mount `database`, issues it as ``engine_role``, from the store the environment names."""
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
                # A role this suite issues exists before the migration connects, so a refused connect is a fault to see.
                "database_connect_wait_seconds": 30,
                **source,
            }
        )

    def database_at(self, database: PostgresDatabase, revision: str) -> None:
        """Rebuild ``database``'s schema at ``revision`` and no further: the catalog's schema emptied, the database given
        to the migrator, which owns the release's, and every revision up to ``revision`` applied (:meth:`migrate_to`).

        A data-revision test (ADR 0230 §11) starts here, at the revision before the one it proves, writes rows there as
        the superuser, and then applies exactly that one revision with :meth:`migrate_to`. It names both revisions
        literally, and keeps them for good: a later revision never moves its pair.
        """
        with psycopg.connect(database.url, autocommit=True) as superuser:
            superuser.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(SCHEMA)))
            superuser.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(database.name), sql.Identifier(ROLES.migrator)))
        self.migrate_to(database, revision)

    def migrate_to(self, database: PostgresDatabase, revision: str) -> None:
        """Apply the catalog's revisions to ``database`` from the one it holds up to ``revision``, in one transaction,
        through the code path the migration Job applies its image's newest by (:func:`catalog.core.schema.upgrade`).

        The session is the server's superuser acting as the migrator (``SET LOCAL ROLE``), so what the revisions create
        is the migrator's, as on the estate; the Job's own login, a credential the store issues, and its advisory lock
        are the migration command's tests' to prove. A database already past ``revision`` is refused by Alembic: there
        are no down migrations.
        """
        engine = create_engine(f"postgresql+psycopg://{SUPERUSER}@127.0.0.1:{self.port}/{database.name}", poolclass=NullPool)
        try:
            with engine.begin() as connection:
                connection.execute(text(f'SET LOCAL ROLE "{ROLES.migrator}"'))
                upgrade(connection, MigrationRoles(catalog=ROLES.catalog, maintenance=ROLES.maintenance), revision)
        finally:
            engine.dispose()

    def create_database(self) -> PostgresDatabase:
        """A new database cloned from the template, under a name no other test holds."""
        name = f"test_{uuid.uuid4().hex[:16]}"
        with psycopg.connect(self._conninfo(self.port, "postgres"), autocommit=True) as connection:
            connection.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(name), sql.Identifier(TEMPLATE)))
        return PostgresDatabase(name=name, url=self._conninfo(self.port, name), issuer_url=self._issuer_conninfo(self.port, name))

    def drop_database(self, database: PostgresDatabase) -> None:
        """Drop a test's database, closing any connection the test left open."""
        with psycopg.connect(self._conninfo(self.port, "postgres"), autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database.name)))

    def stop(self) -> None:
        """Fast shutdown (SIGINT), as an operator stops the database: open sessions are ended and new connections refused.
        A data directory under ``root`` stays for a kept database to be read; one of the server's own is removed with it.
        A server already stopped is left as it is, so a test that stops its own server leaves its teardown nothing to do."""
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
    """A new directory under the system temporary directory, outside pytest's tree, that only ``account`` may enter."""
    made = pathlib.Path(tempfile.mkdtemp(prefix="rask-postgres-"))
    entry = pwd.getpwnam(account)
    os.chown(made, entry.pw_uid, entry.pw_gid)
    return made
