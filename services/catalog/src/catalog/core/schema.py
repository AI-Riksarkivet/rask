"""The catalog's database schema: the migration that applies it, and the check that an image can run on it (ADR 0230 §11).

A schema behind the image refuses it. A newer schema is accepted while the image is at or above the schema's floor, the
oldest image that still works on it. A revision that breaks older images raises the floor with `serves_from` in its file.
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
from sqlalchemy import Connection, column, func, select, table, true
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

_SCRIPT_LOCATION: Final = "catalog:migrations"
#: The advisory lock every migration takes first, so that two at once run one after the other. No other code may use it.
_MIGRATION_LOCK: Final = 0x7261736B5F6D6967
_POLL_SECONDS: Final = 2.0
#: How long the migrator retries a refused connection. In development its role may not have been created yet.
_CONNECT_WAIT_SECONDS: Final = 600
#: How long a revision waits for a lock before the migration fails, for the Job to run again. While an `ALTER TABLE` waits,
#: every reader of the table waits behind it.
_LOCK_TIMEOUT_SECONDS: Final = 10
#: The key of `MigrationRoles` in Alembic's `config.attributes`.
MIGRATION_ROLES: Final = "roles"
_MIGRATE_APPLICATION_NAME: Final = "rask-catalog-migrate"
_WAIT_APPLICATION_NAME: Final = "rask-schema-wait"
#: The module constant in which a revision declares the schema's new floor. Without it the floor stays where it was.
SERVES_FROM: Final = "serves_from"
#: The one-row table the floor is recorded in, and its column.
_FLOOR_TABLE: Final = "schema_floor"
_FLOOR_COLUMN: Final = "serves_from"


class SchemaSettings(DatabaseSettings):
    """The settings of `python -m catalog.schema wait`."""

    #: Seconds a pod waits for the migration before it fails. Keep it below the timeout of the Helm release.
    database_schema_wait_seconds: float = Field(default=600, gt=0, alias="RASK_DATABASE_SCHEMA_WAIT_SECONDS")


class StoreIssue(BaseModel):
    """Where the secret store issues the migration's database credential: the engine's mount, and the role in it."""

    model_config = ConfigDict(frozen=True)

    mount: str
    engine_role: str


class MigrateSettings(DatabaseAddress):
    """The settings of `python -m catalog.schema migrate`.

    The credential comes either from the secret store, or from files where no secret store runs.
    """

    database_catalog_role: str = Field(alias="RASK_DATABASE_CATALOG_ROLE")
    database_maintenance_role: str = Field(alias="RASK_DATABASE_MAINTENANCE_ROLE")
    #: The directory with the credential in the files `username` and `password`.
    database_credentials_dir: Path | None = Field(default=None, alias="RASK_DATABASE_CREDENTIALS_DIR")
    #: The mount of the store's database engine, and the role there that issues the credential.
    database_credentials_mount: str | None = Field(default=None, alias="RASK_DATABASE_CREDENTIALS_MOUNT", pattern=rf"^{STORE_PATH_SEGMENT}$")
    database_engine_role: str | None = Field(default=None, alias="RASK_DATABASE_ENGINE_ROLE", pattern=rf"^{STORE_PATH_SEGMENT}$")
    #: The secret store, from `RASK_SECRET_STORE_*`. Not used when the credential comes from files.
    secret_store: SecretStoreSettings = Field(default_factory=SecretStoreSettings, exclude=True)

    @model_validator(mode="after")
    def _one_credential_source(self) -> Self:
        self.credential_source()
        return self

    def credential_source(self) -> Path | StoreIssue:
        """Where the credential comes from: a directory of files, or the secret store.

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
    """The database roles a revision grants to, by the names this deployment gives them."""

    model_config = ConfigDict(frozen=True)

    catalog: str
    maintenance: str


def grant(privileges: str, table_name: str, *, to: Literal["catalog", "maintenance"]) -> None:
    """Grant `privileges` on a table of the catalog's schema, from the revision being applied.

    Raises:
        TypeError: The revision was not started by `migrate`.
    """
    op.execute(f"GRANT {privileges} ON {SCHEMA}.{table_name} TO {_quoted_role(to)}")


def revoke(privileges: str, table_name: str, *, of: Literal["catalog", "maintenance"]) -> None:
    """Revoke `privileges` on a table of the catalog's schema, from the revision being applied.

    Raises:
        TypeError: The revision was not started by `migrate`.
    """
    op.execute(f"REVOKE {privileges} ON {SCHEMA}.{table_name} FROM {_quoted_role(of)}")


def _quoted_role(role: Literal["catalog", "maintenance"]) -> str:
    """The database name of `role`, quoted for SQL.

    Raises:
        TypeError: The revision was not started by `migrate`, so it was given no roles.
    """
    roles = context.config.attributes.get(MIGRATION_ROLES)
    if not isinstance(roles, MigrationRoles):
        raise TypeError(f"the roles a revision grants to are a MigrationRoles, not {type(roles).__name__}")
    return op.get_bind().dialect.identifier_preparer.quote_identifier(roles.catalog if role == "catalog" else roles.maintenance)


class SchemaMismatchError(RuntimeError):
    """This image cannot run on the database's schema."""


class SchemaAheadError(SchemaMismatchError):
    """A newer release has migrated the schema past what this image can run on."""


class SchemaFloorError(SchemaMismatchError):
    """A revision declares a floor that is no revision, lies above itself, or lies below the recorded floor."""


class SchemaState(BaseModel):
    """The revision and the floor the database records, each `None` when it records none."""

    model_config = ConfigDict(frozen=True)

    revision: str | None
    serves_from: str | None


def _config() -> Config:
    config = Config()
    config.set_main_option("script_location", _SCRIPT_LOCATION)
    return config


def head() -> str:
    """The newest revision in this image."""
    revision = ScriptDirectory.from_config(_config()).get_current_head()
    if revision is None:
        raise SchemaMismatchError("this image carries no revision of the catalog's database schema")
    return revision


def _known() -> frozenset[str]:
    """Every revision in this image."""
    return frozenset(script.revision for script in ScriptDirectory.from_config(_config()).walk_revisions())


async def state(database: Database) -> SchemaState:
    """Read the revision and the floor from the database.

    Raises:
        ServiceUnavailableError: The database did not answer.
        InternalError: The database refused the read.
    """
    async with database.reading() as session:
        return await _held(await session.connection())


async def _held(connection: AsyncConnection) -> SchemaState:
    return SchemaState(
        revision=await _one_value(connection, "alembic_version", "version_num"),
        serves_from=await _one_value(connection, _FLOOR_TABLE, _FLOOR_COLUMN),
    )


async def _one_value(connection: AsyncConnection, table_name: str, column_name: str) -> str | None:
    """The value of `column_name` in a one-row table, or `None` when the table does not exist yet or is empty."""
    found = await connection.execute(select(func.to_regclass(f"{SCHEMA}.{table_name}").is_not(None)))
    if found.scalar_one() is not True:
        return None
    value = (await connection.execute(select(column(column_name)).select_from(table(table_name, schema=SCHEMA)))).scalar_one_or_none()
    return value if isinstance(value, str) else None


def _judge(held: SchemaState, newest: str) -> str | SchemaMismatchError:
    """The revision the schema is at when this image can run on it, else the error that says why not.

    The revisions form one line and each release adds to its end, so a floor this image does not know is above it.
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
    """Like `_judge`, with an unanswered read as one more error to return."""
    try:
        return _judge(await state(database), newest)
    except ServiceUnavailableError as unanswered:
        return unanswered


async def require_schema(database: Database) -> None:
    """Refuse a schema this image cannot run on.

    Raises:
        SchemaMismatchError: The schema is behind this image, or its floor is above it.
        ServiceUnavailableError: The database did not answer.
        InternalError: The database refused the read.
    """
    if isinstance(verdict := _judge(await state(database), head()), SchemaMismatchError):
        raise verdict


async def wait(settings: SchemaSettings) -> str:
    """Wait until this image can run on the schema, and return the revision the database is at.

    Retries for `database_schema_wait_seconds` while the schema is behind, the database does not answer or it refuses the
    login.

    Raises:
        SchemaMismatchError: The schema was still behind when the time ran out, or its floor is above this image, which is
            raised at once.
        ServiceUnavailableError: The database still did not answer when the time ran out.
        InternalError: The database refused the read. Raised at once.
    """
    database = open_database(settings, application_name=_WAIT_APPLICATION_NAME)
    deadline = time.monotonic() + settings.database_schema_wait_seconds
    newest = head()
    try:
        while not isinstance(verdict := await _verdict(database, newest), str):
            # A floor is never lowered, so waiting would not help.
            if isinstance(verdict, SchemaAheadError) or time.monotonic() >= deadline:
                raise verdict
            await asyncio.sleep(_POLL_SECONDS)
    finally:
        await database.dispose()
    return verdict


def upgrade(connection: Connection, roles: MigrationRoles, revision: str = "head") -> None:
    """Apply the pending revisions up to `revision`, inside the transaction `connection` is in."""
    # Alembic writes its version table into the schema before the first revision, so the schema must exist.
    connection.execute(CreateSchema(SCHEMA, if_not_exists=True))
    config = _config()
    config.attributes["connection"] = connection
    config.attributes[MIGRATION_ROLES] = roles
    command.upgrade(config, revision)


def record_floor(*, ctx: MigrationContext, step: MigrationInfo) -> None:
    """Record the floor declared by the revision just applied, in its transaction. Alembic's `on_version_apply` hook.

    Raises:
        TypeError: Alembic gave no connection, or something that is not a revision script.
        SchemaFloorError: The declared floor is not a valid one.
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
    """Record `declared` as the schema's floor; `None` leaves the floor where it was.

    Raises:
        SchemaFloorError: `declared` is not a revision at or below `revision`, or is below the recorded floor, which can
            only rise.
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
    """`revision` and every revision before it."""
    return frozenset(script.revision for script in scripts.iterate_revisions(revision, "base"))


async def _connect_patiently(engine: AsyncEngine) -> AsyncConnection:
    """Connect, retrying a refused connection for `_CONNECT_WAIT_SECONDS`."""
    deadline = time.monotonic() + _CONNECT_WAIT_SECONDS
    while True:
        try:
            return await engine.connect()
        except sa_exc.OperationalError:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(_POLL_SECONDS)


async def _apply(connection: AsyncConnection, roles: MigrationRoles) -> str:
    """Apply the pending revisions in one transaction, and return the revision the database is at.

    A newer schema this image can run on is left as it is, which is what a rollback meets.

    Raises:
        SchemaAheadError: The schema's floor is above this image. Nothing was applied.
    """
    async with connection.begin():
        await connection.execute(select(func.pg_advisory_xact_lock(_MIGRATION_LOCK)))
        # Set after the advisory lock, so that a second migration waits for the first as long as it takes.
        await connection.execute(select(func.set_config("lock_timeout", f"{_LOCK_TIMEOUT_SECONDS}s", true())))
        newest = head()
        verdict = _judge(await _held(connection), newest)
        if isinstance(verdict, SchemaAheadError):
            raise verdict
        if isinstance(verdict, str) and verdict != newest:
            return verdict
        await connection.run_sync(upgrade, roles)
    return newest


async def migrate(settings: MigrateSettings) -> str:
    """Apply every pending revision in one transaction, and return the revision the database is at.

    May be run again at any time: it applies nothing when none is pending, and a failed run leaves the schema as it was.

    Raises:
        SchemaAheadError: The schema's floor is above this image. Nothing was applied.
        ServiceUnavailableError: The secret store refused the login, or issued no database credential.
    """
    roles = MigrationRoles(catalog=settings.database_catalog_role, maintenance=settings.database_maintenance_role)
    async with _migrators_credential(settings) as credential:
        connect = connector(settings, credential=credential, application_name=_MIGRATE_APPLICATION_NAME)
        engine = create_async_engine("postgresql+psycopg://", async_creator=connect, poolclass=NullPool)
        try:
            connection = await _connect_patiently(engine)
            try:
                return await _apply(connection, roles)
            finally:
                await connection.close()
        finally:
            await engine.dispose()


@asynccontextmanager
async def _migrators_credential(settings: MigrateSettings) -> AsyncGenerator[CredentialSource]:
    """The credential the migration connects with, from files or issued by the secret store for this migration only.

    An issued credential is revoked when the block ends, unless the process is killed first.

    Raises:
        ServiceUnavailableError: The secret store refused the login, or issued no credential.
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
        # Also after a failed issue: when only its answer was lost, a credential exists and ends with this login.
        try:
            await run_in_threadpool(store.revoke_own_login)
        finally:
            store.close()
