"""The catalog's database schema: which revision this image was built for, which one the database holds, and the
migration that brings it there (ADR 0230 §11).

The release's migration Job runs :func:`migrate` (``python -m catalog.schema migrate``) as the migrator role: every
pending revision in ONE transaction, behind a transaction-scoped advisory lock, so two runs at once apply each revision
once and a failed run leaves the schema where it was. It connects on a credential the store's database engine issues it
for that one migration, held in memory and ended with its store login when the migration ends ([[LH-614]]). A catalog pod waits for the image's revision (:func:`wait`, its
init step) and checks again before it serves (:func:`require_schema`). A schema behind the image refuses it: the image's
code needs what a pending revision makes. A schema ahead of it is judged by the schema's FLOOR, the oldest image head
still right for it, which each revision may raise (``serves_from`` in the revision file, written by the migration in the
transaction that applies the revision, ADR 0230 §11): every revision keeps the previous image correct until a contract
step says otherwise, so an image starts against a newer schema whose floor it knows, and refuses one whose floor it does
not. The image needs no knowledge of the revisions after its own for that: the floor is a revision of the schema's
chain, and on that chain a revision the image knows is at or below the image's head, one it does not know above it.
There are no down migrations.
"""

import asyncio
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Final, Literal, Self

from alembic import command, context, op
from alembic.config import Config
from alembic.runtime.migration import MigrationContext, MigrationInfo
from alembic.script import Script, ScriptDirectory
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Connection, column, func, select, table
from sqlalchemy import exc as sa_exc
from sqlalchemy.dialects.postgresql import insert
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
    "SERVES_FROM",
    "MigrateSettings",
    "MigrationRoles",
    "SchemaAheadError",
    "SchemaFloorError",
    "SchemaMismatchError",
    "SchemaSettings",
    "SchemaState",
    "StoreIssue",
    "declare_floor",
    "grant",
    "head",
    "migrate",
    "record_floor",
    "require_schema",
    "state",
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
#: The module constant a revision declares the schema's floor in once it is applied: the oldest image head still right
#: for the schema. A revision without it leaves the floor where it was.
SERVES_FROM: Final = "serves_from"
#: The one-row table the floor is recorded in, made by revision 0033, and its column.
_FLOOR_TABLE: Final = "schema_floor"
_FLOOR_COLUMN: Final = "serves_from"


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
    """The database's schema is not one this image is right for."""


class SchemaAheadError(SchemaMismatchError):
    """The database's schema is at a revision this image does not know, and its floor is above this image's head: a
    newer release migrated it past what this image is right for."""


class SchemaFloorError(SchemaMismatchError):
    """A revision declares a floor the schema cannot take: not a revision id, above the revision declaring it, or below
    the floor the schema records. The migration that applied it is rolled back."""


class SchemaState(BaseModel):
    """What the database records of its schema: the revision it holds and its floor, each ``None`` where unrecorded."""

    model_config = ConfigDict(frozen=True)

    revision: str | None
    serves_from: str | None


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
    """Every revision of this image's chain, from the first to its head."""
    return frozenset(script.revision for script in ScriptDirectory.from_config(_config()).walk_revisions())


async def state(database: Database) -> SchemaState:
    """The revision the database holds and its floor, each ``None`` before the revision that records it.

    Raises:
        ServiceUnavailableError: The database did not answer.
        InternalError: The database refused the read (a privilege, a name it does not know).
    """
    async with database.reading() as session:
        return await _held(await session.connection())


async def _held(connection: AsyncConnection) -> SchemaState:
    """What the database ``connection`` reaches records of its schema."""
    return SchemaState(
        revision=await _one_value(connection, "alembic_version", "version_num"),
        serves_from=await _one_value(connection, _FLOOR_TABLE, _FLOOR_COLUMN),
    )


async def _one_value(connection: AsyncConnection, table_name: str, column_name: str) -> str | None:
    """The one value of ``column_name`` in the one-row table ``table_name``, or ``None`` before a revision made it."""
    found = await connection.execute(select(func.to_regclass(f"{SCHEMA}.{table_name}").is_not(None)))
    if found.scalar_one() is not True:
        return None
    return (await connection.execute(select(column(column_name)).select_from(table(table_name, schema=SCHEMA)))).scalar_one_or_none()


def _judge(held: SchemaState, newest: str) -> str | SchemaMismatchError:
    """The revision a schema recorded as ``held`` is at, when an image whose newest revision is ``newest`` is right for
    it (the image's own, or one ahead of it whose floor is in the image's chain), or what refuses it.

    The chain is linear and every release extends the one before, so a revision on the schema's chain that this image
    knows is at or below the image's head, and one it does not know is above it: the image judges the floor by its own
    chain alone.
    """
    if held.revision == newest:
        return newest
    known = _known()
    if held.revision is None or held.revision in known:
        return SchemaMismatchError(
            f"the catalog's database schema is at revision {held.revision or 'none'} and this image needs {newest}: the migration Job has not applied it"
        )
    if held.serves_from in known:
        return held.revision
    return SchemaAheadError(
        f"the catalog's database schema is at revision {held.revision}, which this image does not know (its newest is {newest}), "
        f"and serves images from revision {held.serves_from or 'none recorded'} on: a newer release migrated this database past what "
        "this image is right for; run a release at least as new as that revision"
    )


async def _verdict(database: Database, newest: str) -> str | SchemaMismatchError | ServiceUnavailableError:
    """The revision the database's schema is at, when this image is right for it, or what refuses it: a mismatch, or
    the database not answering."""
    try:
        return _judge(await state(database), newest)
    except ServiceUnavailableError as unanswered:
        return unanswered


async def require_schema(database: Database) -> None:
    """Return when this image is right for the database's schema: its own revision, or a newer one whose floor is at or
    below this image's head.

    Raises:
        SchemaMismatchError: The schema is behind this image's revision, or ahead of it with a floor above it.
        ServiceUnavailableError: The database did not answer.
        InternalError: The database refused the read (a privilege, a name it does not know).
    """
    if isinstance(verdict := _judge(await state(database), head()), SchemaMismatchError):
        raise verdict


async def wait(settings: SchemaSettings) -> str:
    """Wait until this image is right for the database's schema (:func:`require_schema`), and return the revision the
    database holds; a pod's init step. A database that does not answer yet is asked again, as a schema still behind is,
    and so is a login it refuses, which reaches the catalog as a failed connection (:mod:`lakehouse.database`) and which
    in development heals once the role is provisioned. A statement the database refuses (a privilege, a name) is not
    asked again.

    Raises:
        SchemaMismatchError: The schema is ahead of this image with a floor above it, at once, or still behind once
            ``database_schema_wait_seconds`` have passed.
        ServiceUnavailableError: The database still did not answer once ``database_schema_wait_seconds`` had passed.
        InternalError: The database refused the read (a privilege, a name it does not know), at once.
    """
    database = open_database(settings, application_name=_WAIT_APPLICATION_NAME)
    deadline = time.monotonic() + settings.database_schema_wait_seconds
    newest = head()
    try:
        while not isinstance(verdict := await _verdict(database, newest), str):
            # Retrying never makes a newer schema older, nor lowers its floor.
            if isinstance(verdict, SchemaAheadError) or time.monotonic() >= deadline:
                raise verdict
            await asyncio.sleep(_POLL_SECONDS)
    finally:
        await database.dispose()
    return verdict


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


def record_floor(*, ctx: MigrationContext, step: MigrationInfo) -> None:
    """Record the floor the revision ``step`` applied declares (:data:`SERVES_FROM`), in the transaction that applied it,
    from Alembic's ``on_version_apply`` hook, which the migration environment installs. A revision that declares none
    leaves the floor where it was.

    Raises:
        TypeError: Alembic hands something other than a catalog revision, or no connection.
        SchemaFloorError: The revision declares a floor the schema cannot take (:func:`declare_floor`).
    """
    if not step.is_upgrade:
        return
    script = step.up_revision
    if not isinstance(script, Script):
        raise TypeError(f"the catalog's revisions are Alembic scripts, not {type(script).__name__}")
    connection = ctx.connection
    if connection is None:
        raise TypeError("the catalog's revisions run only on the connection catalog.core.schema.upgrade is handed")
    declare_floor(connection, script.revision, getattr(script.module, SERVES_FROM, None))


def declare_floor(connection: Connection, revision: str, declared: object) -> None:
    """Record ``declared``, the floor revision ``revision`` declares, on ``connection``'s database; ``None`` (no
    declaration) leaves the floor where it was.

    Raises:
        SchemaFloorError: ``declared`` is not a revision id, is not a revision at or below ``revision``, or is below the
            floor the schema records: a schema contracted for an image is never right for it again.
    """
    if declared is None:
        return
    if not isinstance(declared, str):
        raise SchemaFloorError(f"revision {revision} declares {SERVES_FROM} as a {type(declared).__name__}, not a revision id")
    scripts = ScriptDirectory.from_config(_config())
    if declared not in _chain(scripts, revision):
        raise SchemaFloorError(f"revision {revision} declares {SERVES_FROM} = {declared!r}, which is not a revision at or below it")
    floor_table = table(_FLOOR_TABLE, column("singleton"), column(_FLOOR_COLUMN), schema=SCHEMA)
    recorded = connection.execute(select(floor_table.c[_FLOOR_COLUMN])).scalar_one_or_none()
    if recorded is not None and recorded not in _chain(scripts, declared):
        raise SchemaFloorError(f"revision {revision} declares {SERVES_FROM} = {declared!r}, below the floor {recorded} the schema records")
    upsert = insert(floor_table).values({"singleton": True, _FLOOR_COLUMN: declared})
    connection.execute(upsert.on_conflict_do_update(index_elements=["singleton"], set_={_FLOOR_COLUMN: declared}))


def _chain(scripts: ScriptDirectory, revision: str) -> frozenset[str]:
    """``revision`` and every revision below it."""
    return frozenset(script.revision for script in scripts.iterate_revisions(revision, "base"))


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


async def _apply(connection: AsyncConnection, roles: MigrationRoles, *, lock_timeout_seconds: float) -> str:
    """Every pending revision on ``connection``, in one transaction behind the advisory lock, each change waiting at most
    ``lock_timeout_seconds`` for a lock another session holds, and the revision the database holds after. A schema ahead
    of this image whose floor it knows is left as it is: a rollback's Job applies nothing.

    Raises:
        SchemaAheadError: The database holds a revision this image does not know, with a floor above this image's head;
            nothing was applied.
    """
    async with connection.begin():
        await connection.execute(select(func.pg_advisory_xact_lock(_MIGRATION_LOCK)))
        await connection.execute(select(func.set_config("lock_timeout", f"{round(lock_timeout_seconds * 1000)}ms", True)))
        newest = head()
        verdict = _judge(await _held(connection), newest)
        if isinstance(verdict, SchemaAheadError):
            raise verdict
        if isinstance(verdict, str) and verdict != newest:
            return verdict
        await connection.run_sync(upgrade, roles)
    return newest


async def migrate(settings: MigrateSettings) -> str:
    """Apply every pending revision as the migrator, in one transaction behind the advisory lock, and return the revision
    the database holds after: a run that finds the schema at its head, or ahead of it with a floor at or below it,
    applies nothing.

    Raises:
        SchemaAheadError: The database holds a revision this image does not know, with a floor above this image's head;
            nothing was applied.
        ServiceUnavailableError: The store gave the migration no login, or issued it no database credential.
    """
    roles = MigrationRoles(catalog=settings.database_catalog_role, maintenance=settings.database_maintenance_role)
    async with _migrators_credential(settings) as credential:
        connect = connector(settings, credential=credential, application_name=_MIGRATE_APPLICATION_NAME)
        engine = create_async_engine("postgresql+psycopg://", async_creator=connect, poolclass=NullPool)
        try:
            connection = await _connect_patiently(engine, settings.database_connect_wait_seconds)
            try:
                return await _apply(connection, roles, lock_timeout_seconds=settings.database_lock_timeout_seconds)
            finally:
                await connection.close()
        finally:
            await engine.dispose()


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
