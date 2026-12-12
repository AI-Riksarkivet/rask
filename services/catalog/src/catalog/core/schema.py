"""The catalog's database schema: which revision this image was built for, which one the database holds, and the
migration that brings it there (ADR 0230 §11).

The release's migration Job runs :func:`migrate` (``python -m catalog.schema migrate``) as the migrator role: every
pending revision in ONE transaction, behind a transaction-scoped advisory lock, so two runs at once apply each revision
once and a failed run leaves the schema where it was. It connects on a credential the store's database engine issues it
for that one migration, held in memory and ended with its store login when the migration ends ([[LH-614]]). A catalog pod waits for the image's revision (:func:`wait`, its
init step) and checks again before it serves (:func:`require_schema`); a schema behind or ahead of the image refuses
either. Behind, the image's code needs what a pending revision makes. Ahead, the refusal is a choice made at start: a
pod already running keeps serving against a schema a newer release applied, which every revision is written to allow
(ADR 0230 §11's expand/contract rule), but a starting image cannot tell a schema that only expanded past its own from one
that also contracted, so it refuses any revision it does not know. There are no down migrations.
"""

import asyncio
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Final, Literal, Self

from alembic import command, context, op
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Connection, column, func, select, table
from sqlalchemy import exc as sa_exc
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema

from lakehouse.database import (
    SCHEMA,
    CredentialSource,
    Database,
    DatabaseAddress,
    DatabaseCredential,
    DatabaseSettings,
    connector,
    credential_files,
    held_credential,
    open_database,
)
from lakehouse.governed.secrets import STORE_PATH_SEGMENT, SecretStore, SecretStoreSettings
from lakehouse.process.own_threads import ThreadSet


__all__ = [
    "MIGRATION_ROLES",
    "MigrateSettings",
    "MigrationRoles",
    "SchemaMismatchError",
    "SchemaSettings",
    "StoreIssue",
    "current",
    "grant",
    "head",
    "migrate",
    "require_schema",
    "upgrade",
    "wait",
]

#: Where the revisions live, read from the installed package.
_SCRIPT_LOCATION: Final = "catalog:migrations"
#: The key of the transaction-scoped advisory lock every migration run takes first: any fixed bigint no other code of
#: this database takes.
_MIGRATION_LOCK: Final = 0x7261736B5F6D6967
#: How often a waiting pod and a migrator still waiting for its role ask again.
_POLL_SECONDS: Final = 2.0
#: The key of :class:`MigrationRoles` in Alembic's ``config.attributes``, which ``env.py`` hands to each revision.
MIGRATION_ROLES: Final = "roles"
#: What the migration Job's connections report to the server, apart from the catalog pods' own.
_MIGRATE_APPLICATION_NAME: Final = "rask-catalog-migrate"
#: What a pod's wait for its schema reports to the server, whichever process's init step it is.
_WAIT_APPLICATION_NAME: Final = "rask-schema-wait"


class SchemaSettings(DatabaseSettings):
    """The pod's wait for its schema (``python -m catalog.schema wait``)."""

    #: How long a pod waits for a schema still behind before it refuses; inside the release's own timeout.
    database_schema_wait_seconds: float = Field(default=600, gt=0, alias="RASK_DATABASE_SCHEMA_WAIT_SECONDS")


class StoreIssue(BaseModel):
    """The store's database engine a migration is issued its credential by: the engine's mount, and its role there."""

    model_config = ConfigDict(frozen=True)

    mount: str
    engine_role: str


class MigrateSettings(DatabaseAddress):
    """The migration Job (``python -m catalog.schema migrate``), connecting as the migrator role on a credential from one
    source (:meth:`credential_source`): the store's database engine issues one for this migration alone, as the chart's
    Job is; or one is handed to it as files, as a lane or the suite does, which run no secret store."""

    #: How long the migrator retries a connection the server refuses: in development its role appears once the
    #: database's provisioning step has run.
    database_connect_wait_seconds: float = Field(default=600, gt=0, alias="RASK_DATABASE_CONNECT_WAIT_SECONDS")
    database_catalog_role: str = Field(alias="RASK_DATABASE_CATALOG_ROLE")
    database_maintenance_role: str = Field(alias="RASK_DATABASE_MAINTENANCE_ROLE")
    #: How long each revision's change waits for a lock another session holds before the run fails on one line, for the
    #: Job to run it again: a live table's first ALTER would otherwise queue behind a transaction held across an OpenFGA
    #: call and hold that table's readers behind it. Set after the advisory lock, so a second migration waits for the
    #: first as long as its Job's deadline lets it.
    database_lock_timeout_seconds: float = Field(default=10, gt=0, alias="RASK_DATABASE_LOCK_TIMEOUT_SECONDS")
    #: The directory holding a credential handed to the migration as the files ``username`` and ``password``.
    database_credentials_dir: Path | None = Field(default=None, alias="RASK_DATABASE_CREDENTIALS_DIR")
    #: The mount of the store's database engine and the engine role it issues the migration's credential as, each one
    #: segment of the store's path, refused at the start rather than after a login.
    database_credentials_mount: str | None = Field(default=None, alias="RASK_DATABASE_CREDENTIALS_MOUNT", pattern=rf"^{STORE_PATH_SEGMENT}$")
    database_engine_role: str | None = Field(default=None, alias="RASK_DATABASE_ENGINE_ROLE", pattern=rf"^{STORE_PATH_SEGMENT}$")
    #: The store the migration logs in to when its engine issues the credential, from `RASK_SECRET_STORE_*` as every
    #: login's is; unread when the credential is handed as files.
    secret_store: SecretStoreSettings = Field(default_factory=SecretStoreSettings, exclude=True)

    @model_validator(mode="after")
    def _one_credential_source(self) -> Self:
        self.credential_source()
        return self

    def credential_source(self) -> Path | StoreIssue:
        """The one source of the migration's credential: the directory of files it is handed, or the store's engine.

        Raises:
            ValueError: The settings name both sources, neither, or half of the store's.
        """
        directory, mount, role = self.database_credentials_dir, self.database_credentials_mount, self.database_engine_role
        if directory is not None and mount is None and role is None:
            return directory
        if directory is None and mount is not None and role is not None:
            return StoreIssue(mount=mount, engine_role=role)
        raise ValueError(
            "a migration takes its credential from one source: files (RASK_DATABASE_CREDENTIALS_DIR) or the store's database "
            "engine (RASK_DATABASE_CREDENTIALS_MOUNT and RASK_DATABASE_ENGINE_ROLE)"
        )


class MigrationRoles(BaseModel):
    """The roles a revision grants to, as the platform names them."""

    model_config = ConfigDict(frozen=True)

    catalog: str
    maintenance: str


def grant(privileges: str, table_name: str, *, to: Literal["catalog", "maintenance"]) -> None:
    """Grant ``privileges`` on ``table_name`` in the catalog's schema to the base role ``to`` names, from the revision
    running now, which :func:`migrate` hands the roles as the platform names them.

    Raises:
        TypeError: Something other than :func:`migrate` runs the revision, and hands it no roles.
    """
    roles = context.config.attributes.get(MIGRATION_ROLES)
    if not isinstance(roles, MigrationRoles):
        raise TypeError(f"the roles a revision grants to are a MigrationRoles, not {type(roles).__name__}")
    grantee = op.get_bind().dialect.identifier_preparer.quote_identifier(roles.catalog if to == "catalog" else roles.maintenance)
    op.execute(f"GRANT {privileges} ON {SCHEMA}.{table_name} TO {grantee}")


class SchemaMismatchError(RuntimeError):
    """The database's schema is not the revision this image was built for."""


class SchemaAheadError(SchemaMismatchError):
    """The database's schema is at a revision this image does not know: a newer release migrated it."""


def _config() -> Config:
    config = Config()
    config.set_main_option("script_location", _SCRIPT_LOCATION)
    return config


def head() -> str:
    """The revision this image was built for: its newest."""
    revision = ScriptDirectory.from_config(_config()).get_current_head()
    if revision is None:
        raise SchemaMismatchError("this image carries no revision of the catalog's database schema")
    return revision


def _known() -> frozenset[str]:
    return frozenset(script.revision for script in ScriptDirectory.from_config(_config()).walk_revisions())


async def current(database: Database) -> str | None:
    """The revision the database holds, or ``None`` before the first migration.

    Raises:
        ServiceUnavailableError: The database did not answer.
        InternalError: The database refused the read (a privilege, a name it does not know).
    """
    async with database.reading() as session:
        return await _held(await session.connection())


async def _held(connection: AsyncConnection) -> str | None:
    """The revision the database ``connection`` reaches holds, or ``None`` before the first migration."""
    found = await connection.execute(select(func.to_regclass(f"{SCHEMA}.alembic_version").is_not(None)))
    if found.scalar_one() is not True:
        return None
    return (await connection.execute(select(column("version_num")).select_from(table("alembic_version", schema=SCHEMA)))).scalar_one_or_none()


def _ahead(held: str | None, newest: str) -> SchemaAheadError | None:
    """What refuses a schema at ``held``, a revision this image does not know; ``None`` for one it knows or none."""
    if held is None or held in _known():
        return None
    return SchemaAheadError(
        f"the catalog's database schema is at revision {held}, which this image does not know (its newest is {newest}): "
        "a newer release migrated this database; run a release at least as new"
    )


def _mismatch(held: str | None, newest: str) -> SchemaMismatchError | None:
    """What refuses a schema at ``held`` for an image whose newest revision is ``newest``; ``None`` when they agree."""
    if held == newest:
        return None
    if (ahead := _ahead(held, newest)) is not None:
        return ahead
    return SchemaMismatchError(
        f"the catalog's database schema is at revision {held or 'none'} and this image needs {newest}: the migration Job has not applied it"
    )


async def _refusal(database: Database, newest: str) -> SchemaMismatchError | ServiceUnavailableError | None:
    """What refuses the database's schema now: a mismatch, or the database not answering; ``None`` at ``newest``."""
    try:
        return _mismatch(await current(database), newest)
    except ServiceUnavailableError as unanswered:
        return unanswered


async def require_schema(database: Database) -> None:
    """Return when the database holds this image's revision.

    Raises:
        SchemaMismatchError: The schema is behind this image's revision, or at one this image does not know.
        ServiceUnavailableError: The database did not answer.
        InternalError: The database refused the read (a privilege, a name it does not know).
    """
    if (mismatch := _mismatch(await current(database), head())) is not None:
        raise mismatch


async def wait(settings: SchemaSettings) -> str:
    """Wait until the database holds this image's revision, and return it; a pod's init step. A database that does not
    answer yet is asked again, as a schema still behind is, and so is a login it refuses, which reaches the catalog as a
    failed connection (:mod:`lakehouse.database`) and which in development heals once the role is provisioned. A
    statement the database refuses (a privilege, a name) is not asked again.

    Raises:
        SchemaMismatchError: The schema is at a revision this image does not know, at once, or still behind once
            ``database_schema_wait_seconds`` have passed.
        ServiceUnavailableError: The database still did not answer once ``database_schema_wait_seconds`` had passed.
        InternalError: The database refused the read (a privilege, a name it does not know), at once.
    """
    database = open_database(settings, application_name=_WAIT_APPLICATION_NAME)
    deadline = time.monotonic() + settings.database_schema_wait_seconds
    newest = head()
    try:
        while (refusal := await _refusal(database, newest)) is not None:
            # Retrying never makes a newer schema older.
            if isinstance(refusal, SchemaAheadError) or time.monotonic() >= deadline:
                raise refusal
            await asyncio.sleep(_POLL_SECONDS)
    finally:
        await database.dispose()
    return newest


def upgrade(connection: Connection, roles: MigrationRoles, revision: str = "head") -> None:
    """Apply the revisions from the one ``connection``'s database holds up to ``revision``, inside the transaction
    ``connection`` holds, each granting to ``roles``. The release always applies its image's newest (:func:`migrate`); a
    test of a revision that moves rows stops at the revision before it."""
    # Alembic writes its version table into the schema before the first revision runs.
    connection.execute(CreateSchema(SCHEMA, if_not_exists=True))
    config = _config()
    config.attributes["connection"] = connection
    config.attributes[MIGRATION_ROLES] = roles
    command.upgrade(config, revision)


async def _connect_patiently(engine: AsyncEngine, wait_seconds: float) -> AsyncConnection:
    """A connection, retried while the server refuses it until ``wait_seconds`` pass."""
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return await engine.connect()
        except sa_exc.OperationalError:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(_POLL_SECONDS)


async def _apply(connection: AsyncConnection, roles: MigrationRoles, *, lock_timeout_seconds: float) -> None:
    """Every pending revision on ``connection``, in one transaction behind the advisory lock, each change waiting at most
    ``lock_timeout_seconds`` for a lock another session holds.

    Raises:
        SchemaAheadError: The database holds a revision this image does not know; nothing was applied.
    """
    async with connection.begin():
        await connection.execute(select(func.pg_advisory_xact_lock(_MIGRATION_LOCK)))
        await connection.execute(select(func.set_config("lock_timeout", f"{round(lock_timeout_seconds * 1000)}ms", True)))
        if (ahead := _ahead(await _held(connection), head())) is not None:
            raise ahead
        await connection.run_sync(upgrade, roles)


async def migrate(settings: MigrateSettings) -> str:
    """Apply every pending revision as the migrator, in one transaction behind the advisory lock, and return the revision
    the database holds after: a run that finds the schema at its head applies nothing.

    Raises:
        SchemaAheadError: The database holds a revision this image does not know; nothing was applied.
        ServiceUnavailableError: The store gave the migration no login, or issued it no database credential.
    """
    roles = MigrationRoles(catalog=settings.database_catalog_role, maintenance=settings.database_maintenance_role)
    async with _migrators_credential(settings) as credential:
        connect = connector(settings, credential=credential, application_name=_MIGRATE_APPLICATION_NAME)
        engine = create_async_engine("postgresql+psycopg://", async_creator=connect, poolclass=NullPool)
        try:
            connection = await _connect_patiently(engine, settings.database_connect_wait_seconds)
            try:
                await _apply(connection, roles, lock_timeout_seconds=settings.database_lock_timeout_seconds)
            finally:
                await connection.close()
        finally:
            await engine.dispose()
    return head()


@asynccontextmanager
async def _migrators_credential(settings: MigrateSettings) -> AsyncGenerator[CredentialSource]:
    """The credential the migration connects with: its files', read at each connection, or one the store's database
    engine issues it for this migration, held in memory and ended with the migration's login however the block ends,
    which ends its lease: it outlives the migration only when the process is killed outright.

    Raises:
        ServiceUnavailableError: The store gave the migration no login, or issued it no credential, on one line the
            release's operator reads.
    """
    source = settings.credential_source()
    if isinstance(source, Path):
        threads = ThreadSet("database-credentials")
        try:
            yield credential_files(source, threads=threads)
        finally:
            await run_in_threadpool(threads.close)
        return
    store = SecretStore(settings.secret_store)
    try:
        try:
            await run_in_threadpool(store.log_in)
            issued = await run_in_threadpool(store.issue_database_credential, mount=source.mount, role=source.engine_role)
        except RuntimeError as unserved:
            raise ServiceUnavailableError(f"the migration was issued no database credential: {unserved}") from unserved
        yield held_credential(DatabaseCredential(username=issued.username, password=issued.password))
    finally:
        # Every exit after a login ends it, a failed issue's too: an issue whose answer was lost still issued a credential.
        try:
            await run_in_threadpool(store.revoke_own_login)
        finally:
            store.close()
