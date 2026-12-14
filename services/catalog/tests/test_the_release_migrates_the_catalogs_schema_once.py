"""The release's migration command, ``python -m catalog.schema migrate``, run twice at once against a fresh database:
both runs succeed and the revisions are applied once (ADR 0230 §11), as two releases' Jobs, or a Job and its retry, may.
It records the schema's floor, the oldest image head right for it, which the revisions declare, and refuses a declared
floor the schema cannot take. Against a database a newer
release migrated it applies nothing: it leaves a schema whose floor it knows as it is, as a rollback's Job does, and
refuses one whose floor is above its head with the line a catalog pod refuses with; a refusal of the database itself (a role it does not
know, a grant a role lacks) ends the command, and a catalog pod's wait, at once on one line, and so does a change that
waits on another session's lock past the migration's bound. Stopped by SIGTERM (the Job's
deadline, an eviction, a drain), it unwinds as on a failure, on one line: its transaction rolls back, and the store login
its credential was issued under ends, which ends the credential.

The command runs as the release runs it, a process of its own on a migrator credential issued as the store's database
engine issues one, acting as the migrator role. The database is the test's own, staged fresh through the server's
superuser: no ``rask`` schema, owned by the migrator.
"""

import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Final, LiteralString

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from catalog.core.schema import SchemaFloorError, declare_floor
from catalog.schema import main
from tests import database_credentials
from tests.database_credentials import CredentialIssuer, IssuedCredential
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer
from tests.secret_store_double import SecretStoreDouble


#: A newer release's revision and, completed by each case, the floor it records: ids this image does not carry.
_NEWER_RELEASE: Final = "UPDATE rask.alembic_version SET version_num = '9999'; UPDATE rask.schema_floor SET serves_from = "

#: The engine role the store issues the migration Job's credential as, the chart's `<release>-migrator`.
_ENGINE_ROLE = "rask-migrator"


@pytest.fixture
def migrator(issue_credential: CredentialIssuer) -> IssuedCredential:
    """The credential the store's engine issued the migration Job."""
    return issue_credential(ROLES.migrator)


def _waiting_on_a_lock(watcher: psycopg.Connection, migrator: IssuedCredential, count: int) -> None:
    """Return once ``count`` of the migration command's sessions, logged in as ``migrator``, wait on a lock, or fail
    after 60 s."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        row = watcher.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND usename = %s AND application_name = 'rask-catalog-migrate' "
            "AND wait_event_type = 'Lock'",
            (migrator.username,),
        ).fetchone()
        if row is not None and row[0] == count:
            return
        time.sleep(0.05)
    pytest.fail(f"{count} migration runs never waited together")


def _migrator_env(postgres: PostgresServer, catalog_database: PostgresDatabase, migrator: IssuedCredential, tmp_path: Path) -> dict[str, str]:
    """The environment the release gives the migration command, on ``migrator``'s files, against the test's database."""
    credentials = tmp_path / "migrator"
    credentials.mkdir()
    database_credentials.render(credentials, migrator)
    settings = postgres.migrate_settings(catalog_database.name, credentials)
    return {**os.environ, **{name: str(value) for name, value in settings.model_dump(by_alias=True, exclude_none=True).items()}}


def _stage(catalog_database: PostgresDatabase, staging: LiteralString) -> None:
    """Run ``staging`` on the test's database through the server's superuser, and give the database to the migrator, which
    owns the release's."""
    with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
        superuser.execute(staging)
        superuser.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(catalog_database.name), sql.Identifier(ROLES.migrator)))


def test_two_migrations_at_once_leave_the_schema_at_head(
    postgres: PostgresServer, catalog_database: PostgresDatabase, migrator: IssuedCredential, tmp_path: Path
) -> None:
    _stage(catalog_database, "DROP SCHEMA rask CASCADE")
    env = _migrator_env(postgres, catalog_database, migrator, tmp_path)
    with psycopg.connect(catalog_database.url) as holder, psycopg.connect(catalog_database.url, autocommit=True) as watcher:
        # The schema's name held uncommitted on a connection of the test's own, so both runs are under way at once
        # before either can create it.
        holder.execute("CREATE SCHEMA rask")
        runs = [
            subprocess.Popen([sys.executable, "-m", "catalog.schema", "migrate"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(2)
        ]
        _waiting_on_a_lock(watcher, migrator, 2)
        holder.rollback()
        answers = [run.communicate(timeout=60) for run in runs]

    with psycopg.connect(catalog_database.url) as superuser:
        floor = superuser.execute("SELECT serves_from FROM rask.schema_floor").fetchall()
    assert ([(run.returncode, out) for run, (out, _) in zip(runs, answers, strict=True)], floor) == (
        [(0, "the catalog's database schema is at revision 0040\n"), (0, "the catalog's database schema is at revision 0040\n")],
        [("0032",)],
    ), [err for _, err in answers]


@pytest.mark.parametrize(
    ("staging", "floor", "answer"),
    [
        pytest.param(_NEWER_RELEASE + "'0040'", "0040", (0, "the catalog's database schema is at revision 9999\n", ""), id="its-floor-at-this-images-head"),
        pytest.param(
            _NEWER_RELEASE + "'9998'",
            "9998",
            (
                1,
                "",
                "the catalog's database schema is at revision 9999, which this image does not know (its newest is 0040), and serves "
                "images from revision 9998 on: a newer release migrated this database past what this image is right for; run a "
                "release at least as new as that revision\n",
            ),
            id="its-floor-above-this-images-head",
        ),
    ],
)
def test_a_migration_against_a_schema_a_newer_release_migrated_applies_nothing(
    postgres: PostgresServer,
    catalog_database: PostgresDatabase,
    migrator: IssuedCredential,
    tmp_path: Path,
    staging: LiteralString,
    floor: str,
    answer: tuple[int, str, str],
) -> None:
    """A rollback's Job, an image older than the schema: it leaves a schema whose floor it knows as it is, and refuses one
    whose floor is above its head."""
    _stage(catalog_database, staging)
    env = _migrator_env(postgres, catalog_database, migrator, tmp_path)

    run = subprocess.run([sys.executable, "-m", "catalog.schema", "migrate"], env=env, capture_output=True, text=True, timeout=60)

    with psycopg.connect(catalog_database.url) as superuser:
        held = superuser.execute("SELECT version_num, serves_from FROM rask.alembic_version, rask.schema_floor").fetchall()
    assert ((run.returncode, run.stdout, run.stderr), held) == (answer, [("9999", floor)])


@pytest.mark.parametrize(
    ("command", "staging", "said"),
    [
        pytest.param(
            "migrate",
            "DROP SCHEMA rask CASCADE",
            'the catalog\'s database refused: role "rask_absent" does not exist: UndefinedObject (SQLSTATE 42704)\n',
            id="a-revision-granting-to-a-role-the-database-does-not-know",
        ),
        pytest.param(
            "wait",
            "REVOKE SELECT ON rask.alembic_version FROM rask_catalog",
            "the catalog's database refused: permission denied for table alembic_version: InsufficientPrivilege (SQLSTATE 42501)\n",
            id="a-pod-whose-role-may-not-read-the-schemas-revision",
        ),
    ],
)
def test_a_refusal_of_the_database_ends_the_command_at_once_on_one_line(
    postgres: PostgresServer, catalog_database: PostgresDatabase, migrator: IssuedCredential, tmp_path: Path, command: str, staging: LiteralString, said: str
) -> None:
    """A role name the platform got wrong, or a grant a role lacks, is no outage: the command says the database's own
    words on one line, with the refusal's class and SQLSTATE, and exits, rather than waiting out its deadline or printing
    a traceback."""
    _stage(catalog_database, staging)
    env = (
        {**_migrator_env(postgres, catalog_database, migrator, tmp_path), "RASK_DATABASE_CATALOG_ROLE": "rask_absent"}
        if command == "migrate"
        else dict(os.environ)
    )

    run = subprocess.run([sys.executable, "-m", "catalog.schema", command], env=env, capture_output=True, text=True, timeout=60)

    assert (run.returncode, run.stdout, run.stderr) == (1, "", said)


def test_a_migration_whose_change_waits_past_its_lock_bound_ends_on_one_line_and_applies_nothing(
    postgres: PostgresServer, catalog_database: PostgresDatabase, migrator: IssuedCredential, tmp_path: Path
) -> None:
    _stage(catalog_database, "DROP SCHEMA rask CASCADE")
    env = {**_migrator_env(postgres, catalog_database, migrator, tmp_path), "RASK_DATABASE_LOCK_TIMEOUT_SECONDS": "1"}
    with psycopg.connect(catalog_database.url) as holder:
        # The schema's name held uncommitted past the one second the migration's change may wait for it.
        holder.execute("CREATE SCHEMA rask")
        run = subprocess.run([sys.executable, "-m", "catalog.schema", "migrate"], env=env, capture_output=True, text=True, timeout=60)
        holder.rollback()
        applied = holder.execute("SELECT to_regnamespace('rask') IS NOT NULL").fetchone()

    # The server's primary words on one line, never the CONTEXT it adds (the index tuple it waited on, which quotes values).
    assert (run.returncode, run.stdout, run.stderr, applied) == (
        1,
        "",
        "the catalog's database refused: canceling statement due to lock timeout: LockNotAvailable (SQLSTATE 55P03)\n",
        (False,),
    )


def test_a_migration_stopped_by_sigterm_ends_its_store_login_and_applies_nothing(
    postgres: PostgresServer,
    catalog_database: PostgresDatabase,
    migrator: IssuedCredential,
    secret_store: SecretStoreDouble,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stage(catalog_database, "DROP SCHEMA rask CASCADE")
    issuing = secret_store.issue(_ENGINE_ROLE, username=migrator.username, password=migrator.password)
    monkeypatch.delenv("RASK_DATABASE_CREDENTIALS_DIR")
    for name, value in postgres.migrate_settings_from_the_store(catalog_database.name, _ENGINE_ROLE).model_dump(by_alias=True, exclude_none=True).items():
        monkeypatch.setenv(name, str(value))
    with psycopg.connect(catalog_database.url) as holder, psycopg.connect(catalog_database.url, autocommit=True) as watcher:
        # The schema's name held uncommitted, so the migration is under way on its issued credential when it is stopped.
        holder.execute("CREATE SCHEMA rask")
        stopper = threading.Thread(target=_stop_once_waiting, args=(watcher, migrator))
        stopper.start()
        code = main(["migrate"])
        stopper.join(timeout=60)
        holder.rollback()
        applied = watcher.execute("SELECT to_regnamespace('rask') IS NOT NULL").fetchone()

    assert (code, capsys.readouterr().err, issuing.call_count, secret_store.revoke_self.call_count, applied) == (
        1,
        "stopped (SIGTERM) before it finished: what it had not committed was rolled back\n",
        1,
        1,
        (False,),
    )


def _stop_once_waiting(watcher: psycopg.Connection, migrator: IssuedCredential) -> None:
    """Send this process SIGTERM, as the kubelet sends the Job's pod, once the migration's session waits on a lock."""
    _waiting_on_a_lock(watcher, migrator, 1)
    os.kill(os.getpid(), signal.SIGTERM)


@pytest.mark.parametrize(
    ("revision", "declared", "refusal"),
    [
        pytest.param("0033", 33, "revision 0033 declares serves_from as a int, not a revision id", id="not-a-revision-id"),
        pytest.param("0032", "0033", "revision 0032 declares serves_from = '0033', which is not a revision at or below it", id="above-its-revision"),
        pytest.param("0033", "0031", "revision 0033 declares serves_from = '0031', below the floor 0032 the schema records", id="below-the-recorded-floor"),
    ],
)
def test_a_floor_the_schema_cannot_take_refuses_the_migration_and_records_nothing(
    catalog_database: PostgresDatabase, revision: str, declared: object, refusal: str
) -> None:
    """A revision file's ``serves_from`` is checked as the migration applies it: the refusal is the schema error the
    command reports on one line, and the transaction it rolls back leaves the floor as it was."""
    engine = create_engine("postgresql+psycopg://", creator=lambda: psycopg.connect(catalog_database.url), poolclass=NullPool)
    try:
        with pytest.raises(SchemaFloorError, match=f"^{re.escape(refusal)}$"), engine.begin() as connection:
            connection.execute(text(f'SET LOCAL ROLE "{ROLES.migrator}"'))
            declare_floor(connection, revision, declared)
    finally:
        engine.dispose()

    with psycopg.connect(catalog_database.url) as superuser:
        assert superuser.execute("SELECT serves_from FROM rask.schema_floor").fetchall() == [("0032",)]
