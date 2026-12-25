"""The catalog's database: one connection pool a process, and one transaction at a time on a request path.

Open a transaction with `Database.reading` or `Database.writing` and pass its session down to every query. A second
transaction in the same context is refused. Leave the block, which commits, before announcing or answering: a FastAPI
`yield` dependency would commit after the response is sent.

A failure of the database leaves this module as an error of the Lance Namespace spec: unanswered (503, nothing applied),
rolled back for another transaction's sake (409, nothing applied, and the same request may land), refused (500, nothing
applied), or `CommitOutcomeUnknownError` when a commit got no answer and may have applied.

Credentials are short-lived. Each new connection reads the current one, and every session acts as the base role
(`RASK_DATABASE_ROLE`), so a credential's own role owns nothing when it is dropped.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Generator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from enum import StrEnum
from pathlib import Path
from time import perf_counter
from typing import Any, Final, Literal

import anyio.from_thread
import anyio.lowlevel
import psycopg
import sqlalchemy.ext.asyncio as sqlalchemy_asyncio
from fastapi.concurrency import run_in_threadpool
from lance_namespace import InternalError, LanceNamespaceError
from opentelemetry import metrics
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.metrics import NoOpMeterProvider
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel, ConfigDict, Field, FilePath, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import event
from sqlalchemy import exc as sa_exc
from sqlalchemy.engine import Connection, ExceptionContext, ExecutionContext
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import QueuePool
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.problems.ns_errors import CommitOutcomeUnknownError, DatabaseUnansweredError, TransactionRolledBackError
from lakehouse.process.health import Dependency
from lakehouse.process.own_threads import ThreadSet
from lakehouse.process.request_commits import commit_begins


__all__ = [
    "SCHEMA",
    "CredentialSource",
    "Database",
    "DatabaseAddress",
    "DatabaseCredential",
    "DatabaseSettings",
    "SecondTransactionError",
    "SessionLock",
    "connector",
    "credential_files",
    "database_dependency",
    "held_credential",
    "open_database",
    "refusal",
]

#: The schema of every table in the catalog's database, Alembic's version table included.
SCHEMA: Final = "rask"

#: How long opening one connection may take. A request waits for a connection under the pool's own acquire timeout.
_CONNECT_TIMEOUT_SECONDS: Final = 5

#: What the readiness check's connection appends to the application name.
_HEALTH_SUFFIX: Final = "-health"
#: What a held lock's connection appends to the application name.
_LOCK_SUFFIX: Final = "-lock"
#: Takes the session lock named by a key, or answers false at once. The catalog names its transaction locks the same way.
_TRY_LOCK: Final = "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))"
_STILL_HERE: Final = "SELECT 1"

#: Whether a transaction is open in the running context.
_OPEN: Final[ContextVar[bool]] = ContextVar("database_transaction_open", default=False)

#: OpenTelemetry's attributes for a pool's metrics: its name (`server.address:server.port/db.namespace`), whether a
#: connection is in use, and the class name of the error a wait ended with.
_POOL_NAME: Final = "db.client.connection.pool.name"
_STATE: Final = "db.client.connection.state"
_ERROR_TYPE: Final = "error.type"
#: Histogram bounds in seconds, up to twice the pool's default acquire timeout.
_WAIT_BOUNDS: Final = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10)
#: OpenTelemetry's attributes for a statement's duration, and the bounds in seconds it advises.
_SYSTEM: Final = "db.system.name"
_OPERATION: Final = "db.operation.name"
_RESPONSE_STATUS: Final = "db.response.status_code"
_STATEMENT_BOUNDS: Final = (0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1, 5, 10)
#: The first words a statement is named by. Any other is `_OTHER`, so the metric's series stay few.
_OPERATIONS: Final = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "WITH", "SET", "LOCK"})
_OTHER: Final = "_OTHER"
#: The execution context's attribute that holds when its statement was sent.
_SENT: Final = "_rask_sent"


class DatabaseTls(StrEnum):
    """How a connection to the database uses TLS, by libpq's `sslmode` names.

    `verify-full` refuses a server whose certificate does not name the host dialled. `disable` is for a server without
    TLS. The modes between them are left out because each accepts a server it cannot verify or falls back to plain text.
    """

    VERIFY_FULL = "verify-full"
    DISABLE = "disable"


class DatabaseAddress(BaseSettings):
    """Where the catalog's database is and how a session there is opened, from `RASK_DATABASE_*`."""

    model_config = SettingsConfigDict(validate_by_name=True, validate_by_alias=True, env_prefix="RASK_", extra="ignore")

    database_host: str = Field(alias="RASK_DATABASE_HOST")
    database_port: int = Field(default=5432, alias="RASK_DATABASE_PORT")
    database_name: str = Field(alias="RASK_DATABASE_NAME")
    #: The base role every session acts as, whichever credential opened it.
    database_role: str = Field(alias="RASK_DATABASE_ROLE", pattern=r"^[a-z_][a-z0-9_]{0,62}$")
    #: How long a session may sit idle inside a transaction before the server ends it, and with it the locks it holds. Keep
    #: it far above the longest wait between two statements of one transaction, such as a call to OpenFGA.
    database_idle_in_transaction_timeout_seconds: int = Field(default=300, gt=0, alias="RASK_DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS")
    #: How long one statement may run before the server cancels it. Keep it above the ten seconds a write waits for a row
    #: lock, so that a lock wait still ends in its own conflict error.
    database_statement_timeout_seconds: int = Field(default=30, gt=0, alias="RASK_DATABASE_STATEMENT_TIMEOUT_SECONDS")
    database_sslmode: DatabaseTls = Field(default=DatabaseTls.VERIFY_FULL, alias="RASK_DATABASE_SSLMODE")
    #: The root certificate for `verify-full`: a file that exists at boot, or `system` for the image's trust store.
    database_sslrootcert: Literal["system"] | FilePath = Field(default="system", alias="RASK_DATABASE_SSLROOTCERT")


class DatabaseSettings(DatabaseAddress):
    """The database's address, the credential the pool logs in with, and the pool's size, from `RASK_DATABASE_*`."""

    #: Holds the files `username`, `password` and `issued_at`.
    database_credentials_dir: Path = Field(alias="RASK_DATABASE_CREDENTIALS_DIR")
    #: The seconds between two credentials. One older than twice this has stopped being renewed.
    database_credentials_refresh_seconds: int = Field(default=900, gt=0, alias="RASK_DATABASE_CREDENTIALS_REFRESH_SECONDS")
    database_pool_size: int = Field(default=4, ge=1, alias="RASK_DATABASE_POOL_SIZE")
    #: How long a transaction waits for a connection before it fails as unanswered.
    database_acquire_timeout_seconds: float = Field(default=5, gt=0, alias="RASK_DATABASE_ACQUIRE_TIMEOUT_SECONDS")
    #: The age at which a connection is replaced. Keep it within a credential's life.
    database_recycle_seconds: int = Field(default=900, gt=0, alias="RASK_DATABASE_RECYCLE_SECONDS")


class DatabaseCredential(BaseModel):
    """A login to the catalog's database."""

    model_config = ConfigDict(frozen=True)

    username: str
    password: SecretStr


#: Gives a connection its credential at the moment it opens.
type CredentialSource = Callable[[], Awaitable[DatabaseCredential]]


#: The link the kubelet points at the current version of a mounted Secret and swaps with one rename. Both files must be read
#: through one resolved link, or a swap between them pairs one credential's name with another's password.
_CURRENT_VERSION: Final = "..data"
#: Holds when the credential was issued, as Unix seconds. The files' own times say only when the pod mounted them.
CREDENTIAL_ISSUED_FILE: Final = "issued_at"


def _read_credential(directory: Path) -> DatabaseCredential:
    """The credential in `directory`, both files of one version."""
    current = directory / _CURRENT_VERSION
    if not current.is_symlink():
        return _read_version(directory)
    try:
        return _read_version(current.resolve(strict=True))
    except FileNotFoundError:
        # The kubelet swapped versions after the link was resolved and removed the old one.
        return _read_version(current.resolve(strict=True))


def _read_version(version: Path) -> DatabaseCredential:
    return DatabaseCredential(
        username=(version / "username").read_text(encoding="utf-8").strip(),
        password=SecretStr((version / "password").read_text(encoding="utf-8").strip()),
    )


def credential_files(directory: Path, *, threads: ThreadSet) -> CredentialSource:
    """A source that reads the files `username` and `password` in `directory` at each call.

    Give it threads of its own. On the request threadpool it deadlocks: every thread there may be waiting for the
    connection that this read is part of opening.
    """

    async def read() -> DatabaseCredential:
        return await threads.run(_read_credential, directory)

    return read


def held_credential(credential: DatabaseCredential) -> CredentialSource:
    """A source that gives the same credential at every call, for a process that runs one task."""

    async def held() -> DatabaseCredential:
        return credential

    return held


class SecondTransactionError(RuntimeError):
    """A transaction was opened while another was open on the same request path."""


#: The SQLSTATE of a session ended for idling in its transaction. At a commit it proves a rollback, because the session
#: ended before the commit reached it.
_IDLE_IN_TRANSACTION_ENDED: Final = "25P03"
#: Sessions the server ended or would not begin: a shutdown (57P01, 57P02), a server starting up (57P03), an idle
#: transaction. Nothing uncommitted applied.
_SESSION_ENDED: Final = frozenset({"57P01", "57P02", "57P03", _IDLE_IN_TRANSACTION_ENDED})
#: The SQLSTATE classes that leave a failed commit's outcome unknown: connection exception (08), insufficient resources
#: (53), operator intervention (57), system error (58) and internal error (XX).
_COMMIT_UNKNOWN_CLASSES: Final = ("08", "53", "57", "58", "XX")
#: The server's "statement completion unknown".
_COMPLETION_UNKNOWN: Final = "40003"
#: A statement cancelled at the statement timeout or by an operator.
_STATEMENT_CANCELLED: Final = "57014"
#: A write refused as read-only, as a standby answers during a switchover.
_WRITE_REFUSED_READ_ONLY: Final = "25006"
#: The two ends the server gives a transaction for another's sake: a serialization failure and a deadlock's victim. It
#: rolled the whole transaction back, and the same request asked again may land.
_ENDED_FOR_ANOTHER: Final = frozenset({"40001", "40P01"})


def _answered(exc: sa_exc.SQLAlchemyError, *, committing: bool, read_only: bool = False) -> LanceNamespaceError | None:
    """The spec's error for a failure of the database, or `None` when the failure is the calling code's own.

    `committing` says the failure came from a write's commit. Such a commit counts as rolled back only on an ERROR outside
    40003 and `_COMMIT_UNKNOWN_CLASSES`, on a session ended for idling, or on a write refused as read-only.

    A transaction the server ended for another's sake (`_ENDED_FOR_ANOTHER`), at a statement or at the commit, is the
    spec's conflict, which the caller retries.

    A refused write is unanswered when the server is read-only, since a retry may reach the primary. In a `read_only`
    session the same refusal is a mistake in the code. A login the server refuses carries no SQLSTATE (psycopg 3.3.9) and
    so counts as unanswered.
    """
    if isinstance(exc, sa_exc.TimeoutError):  # the pool gave no connection in time
        return DatabaseUnansweredError()
    if not isinstance(exc, sa_exc.DBAPIError) or not isinstance(exc.orig, psycopg.Error):
        return None
    sqlstate, severity = exc.orig.sqlstate, exc.orig.diag.severity_nonlocalized
    if sqlstate in _ENDED_FOR_ANOTHER:
        return TransactionRolledBackError()
    if committing:
        if (severity == "FATAL" and sqlstate == _IDLE_IN_TRANSACTION_ENDED) or (sqlstate == _WRITE_REFUSED_READ_ONLY and not read_only):
            return DatabaseUnansweredError()
        if severity == "ERROR" and sqlstate is not None and sqlstate != _COMPLETION_UNKNOWN and not sqlstate.startswith(_COMMIT_UNKNOWN_CLASSES):
            return refusal(exc.orig)
        return CommitOutcomeUnknownError("the catalog's database did not confirm the commit, which may have applied")
    if exc.connection_invalidated:
        return DatabaseUnansweredError()
    if sqlstate is None:
        # The server sent nothing, so this is a failed connection or a fault of the client's own.
        return DatabaseUnansweredError() if isinstance(exc, sa_exc.OperationalError | sa_exc.InterfaceError) else None
    if sqlstate.startswith("08") or sqlstate in _SESSION_ENDED or sqlstate == _STATEMENT_CANCELLED or (sqlstate == _WRITE_REFUSED_READ_ONLY and not read_only):
        return DatabaseUnansweredError()
    return refusal(exc.orig)


#: The SQLSTATE classes whose message names objects (a role, a table, a lock) and never a bound value: connection failure
#: (08), invalid authorization (28), syntax or access rule (42), insufficient resources (53), object state (55) and
#: operator intervention (57). Other classes, such as an integrity constraint (23), can quote what was bound.
_PRIMARY_NAMES_NO_VALUE: Final = ("08", "28", "42", "53", "55", "57")


def refusal(answer: psycopg.Error) -> InternalError:
    """The database's refusal as an error that is safe to log.

    It names the error's class and SQLSTATE, and quotes the server's message only where that cannot hold a bound value. A
    unique violation, for one, quotes the email address it was about. For the same reason, raise it `from None`.
    """
    named = f"{type(answer).__name__} (SQLSTATE {answer.sqlstate})"
    primary = answer.diag.message_primary
    if primary and answer.sqlstate is not None and answer.sqlstate.startswith(_PRIMARY_NAMES_NO_VALUE):
        return InternalError(f"the catalog's database refused: {' '.join(primary.split())}: {named}")
    return InternalError(f"the catalog's database refused: {named}")


@contextmanager
def _answered_as_the_spec(*, committing: bool = False, read_only: bool = False) -> Generator[None]:
    """Raise a failure of the database as the spec's error for it (`_answered`)."""
    try:
        yield
    except sa_exc.SQLAlchemyError as exc:
        if (answered := _answered(exc, committing=committing, read_only=read_only)) is None:
            raise
        if isinstance(answered, InternalError | TransactionRolledBackError):
            # The driver's error quotes bound values, and a cause is printed with the traceback.
            raise answered from None
        raise answered from exc


class _MeasuredPool(BaseModel):
    """What the metrics of one pool read, and the attributes that name it."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    connections: QueuePool
    limit: int
    credentials_dir: Path
    refresh_seconds: int
    attributes: dict[str, str]


#: Every pool this process has open, read at each metrics export.
_OPEN_POOLS: Final[list[_MeasuredPool]] = []


def _held(_options: metrics.CallbackOptions) -> list[metrics.Observation]:
    """Each open pool's connections in use and idle."""
    return [
        observation
        for measured in tuple(_OPEN_POOLS)
        for observation in (
            metrics.Observation(measured.connections.checkedout(), {**measured.attributes, _STATE: "used"}),
            metrics.Observation(measured.connections.checkedin(), {**measured.attributes, _STATE: "idle"}),
        )
    ]


def _limit(_options: metrics.CallbackOptions) -> list[metrics.Observation]:
    return [metrics.Observation(measured.limit, measured.attributes) for measured in tuple(_OPEN_POOLS)]


def _credential_issued(_options: metrics.CallbackOptions) -> list[metrics.Observation]:
    """When each open pool's credential was issued. A pool whose files hold no readable time reports none."""
    issued: list[metrics.Observation] = []
    for measured in tuple(_OPEN_POOLS):
        try:
            stamp = int((measured.credentials_dir / CREDENTIAL_ISSUED_FILE).read_text(encoding="utf-8").strip())
        except OSError, ValueError:
            continue
        issued.append(metrics.Observation(stamp, measured.attributes))
    return issued


def _credential_refresh(_options: metrics.CallbackOptions) -> list[metrics.Observation]:
    return [metrics.Observation(measured.refresh_seconds, measured.attributes) for measured in tuple(_OPEN_POOLS)]


class _PoolInstruments(BaseModel):
    """What a transaction's wait for a connection is recorded on, and each statement it runs."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    wait_time: metrics.Histogram
    timeouts: metrics.Counter
    statements: metrics.Histogram


def _pool_instruments(meter: metrics.Meter) -> _PoolInstruments:
    """Create the pools' metrics on `meter`."""
    meter.create_observable_up_down_counter(
        "db.client.connection.count",
        callbacks=[_held],
        unit="{connection}",
        description="Connections in the pool on the catalog's database, by state: used or idle.",
    )
    meter.create_observable_up_down_counter(
        "db.client.connection.max",
        callbacks=[_limit],
        unit="{connection}",
        description="The most connections the pool on the catalog's database opens.",
    )
    meter.create_observable_gauge(
        "database.credential.issued",
        callbacks=[_credential_issued],
        unit="s",
        description=(
            "When the pool's database credential was issued, in Unix seconds. One older than two refreshes is no longer renewed, "
            "and the pool cannot log in once it expires."
        ),
    )
    meter.create_observable_gauge(
        "database.credential.refresh",
        callbacks=[_credential_refresh],
        unit="s",
        description="The configured seconds between two database credentials of the pool.",
    )
    return _PoolInstruments(
        wait_time=meter.create_histogram(
            "db.client.connection.wait_time",
            unit="s",
            description=(
                "How long a transaction waited for a connection from the pool on the catalog's database, including the login of a new "
                "one. A wait that failed carries error.type."
            ),
            explicit_bucket_boundaries_advisory=list(_WAIT_BOUNDS),
        ),
        timeouts=meter.create_counter(
            "db.client.connection.timeouts",
            unit="{timeout}",
            description="Transactions that got no connection from the pool on the catalog's database within the acquire timeout.",
        ),
        statements=meter.create_histogram(
            "db.client.operation.duration",
            unit="s",
            description=(
                "How long a statement on the catalog's database took, by its first word, its wait for a lock included. One that failed "
                "carries error.type: its SQLSTATE, or the error's class where the server sent none."
            ),
            explicit_bucket_boundaries_advisory=list(_STATEMENT_BOUNDS),
        ),
    )


_INSTRUMENTS: Final = _pool_instruments(metrics.get_meter("lance.database"))


class SessionLock:
    """A lock `Database.holding` asked for. Check `taken` before relying on it."""

    def __init__(self, connection: psycopg.AsyncConnection, *, taken: bool) -> None:
        self.taken = taken
        self._connection = connection

    async def lost(self, *, every: float) -> None:
        """Return once the session holding the lock has ended, asking the server every `every` seconds."""
        while True:
            await asyncio.sleep(every)
            try:
                await self._connection.execute(_STILL_HERE)
            except psycopg.Error:
                return


class Database:
    """A process's pool on the catalog's database. Create it with `open_database`."""

    def __init__(
        self,
        engine: AsyncEngine,
        measured: _MeasuredPool,
        loop: anyio.lowlevel.EventLoopToken,
        *,
        threads: ThreadSet,
        lock_login: Callable[[], Awaitable[psycopg.AsyncConnection]],
    ) -> None:
        self._engine = engine
        self._measured = measured
        self._loop = loop
        self._threads = threads
        self._lock_login = lock_login

    @asynccontextmanager
    async def holding(self, key: str) -> AsyncGenerator[SessionLock]:
        """Try once to take the lock named `key` for the block, on a connection outside the pool.

        The block runs whether or not the lock was taken, and may use the pool. The lock ends with the connection, so it
        can be lost inside the block when the server ends the session: watch `SessionLock.lost`.

        Raises:
            DatabaseUnansweredError: The login was refused or the database did not answer; nothing is held.
        """
        try:
            connection = await self._lock_login()
        except psycopg.Error as exc:
            raise DatabaseUnansweredError(f"the catalog's database took no login for the lock {key!r}: {type(exc).__name__}") from exc
        async with connection:
            try:
                await connection.set_autocommit(True)
                taken = await (await connection.execute(_TRY_LOCK, (key,))).fetchone()
            except psycopg.Error as exc:
                raise DatabaseUnansweredError(f"the catalog's database did not answer the lock {key!r}: {type(exc).__name__}") from exc
            yield SessionLock(connection, taken=bool(taken and taken[0]))

    @asynccontextmanager
    async def reading(self) -> AsyncGenerator[AsyncSession]:
        """One read-only transaction for the block.

        Raises:
            ServiceUnavailableError: No connection was given in time, or the database did not answer.
            InternalError: The database refused a statement.
            SecondTransactionError: A transaction is already open in this context.
        """
        async with self._session() as session:
            with _answered_as_the_spec(read_only=True):
                await self._begin(session, read_only=True)
                yield session
                await session.commit()

    def read_blocking[R](self, read: Callable[[AsyncSession], Awaitable[R]]) -> R:
        """Run `read` in one `reading` transaction, from a thread without an event loop.

        Raises:
            RuntimeError: This thread runs an event loop. Await `reading` there.
            ServiceUnavailableError: No connection was given in time, or the database did not answer.
            InternalError: The database refused a statement.
        """
        return self._from_a_thread(lambda: self._read(read), awaited="reading()")

    def _from_a_thread[R](self, call: Callable[[], Coroutine[Any, Any, R]], *, awaited: str) -> R:
        """Run `call` on the pool's event loop and wait for it. On a thread that runs a loop, raise and name `awaited`."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return anyio.from_thread.run(call, token=self._loop)
        raise RuntimeError(f"a blocking call on the catalog's database was asked on a thread whose event loop runs; await {awaited} there")

    async def _read[R](self, read: Callable[[AsyncSession], Awaitable[R]]) -> R:
        async with self.reading() as session:
            return await read(session)

    def write_blocking[R](self, change: Callable[[AsyncSession], Awaitable[R]]) -> R:
        """Run `change` in one `writing` transaction, from a thread without an event loop.

        Raises:
            RuntimeError: This thread runs an event loop. Await `writing` there.
            ServiceUnavailableError: No connection was given in time, or the database did not answer before the commit;
                nothing applied.
            TransactionRolledBackError: The database rolled it back for another transaction's sake; nothing applied.
            InternalError: The database refused a statement or the commit; nothing applied.
            CommitOutcomeUnknownError: The commit may have applied.
            LateCommitRefusedError: The request was answered at its deadline before the commit began; nothing applied.
        """
        return self._from_a_thread(lambda: self._write(change), awaited="writing()")

    async def _write[R](self, change: Callable[[AsyncSession], Awaitable[R]]) -> R:
        async with self.writing() as session:
            return await change(session)

    def file_blocking[R](self, change: Callable[[AsyncSession], Awaitable[R]]) -> R:
        """Run `change` in one `filing` transaction, from a thread without an event loop.

        Raises:
            RuntimeError: This thread runs an event loop. Await `filing` there.
            ServiceUnavailableError: No connection was given in time, or the database did not answer, the commit included.
            TransactionRolledBackError: The database rolled it back for another transaction's sake.
            InternalError: The database refused a statement or the commit.
        """
        return self._from_a_thread(lambda: self._file(change), awaited="filing()")

    async def _file[R](self, change: Callable[[AsyncSession], Awaitable[R]]) -> R:
        async with self.filing() as session:
            return await change(session)

    def run_blocking[R](self, call: Callable[[], Coroutine[Any, Any, R]]) -> R:
        """Run `call` on the pool's event loop, from a thread without one of its own. What `call` raises passes through.

        Raises:
            RuntimeError: This thread runs an event loop. Await `call` there.
        """
        return self._from_a_thread(call, awaited="the call")

    @asynccontextmanager
    async def writing(self) -> AsyncGenerator[AsyncSession]:
        """One read-write transaction for the block, committed when it returns and rolled back when it raises.

        Raises:
            ServiceUnavailableError: No connection was given in time, or the database did not answer before the commit;
                nothing applied.
            TransactionRolledBackError: The database rolled it back for another transaction's sake; nothing applied.
            InternalError: The database refused a statement or the commit; nothing applied.
            CommitOutcomeUnknownError: The commit got no answer that proves it rolled back, so the write may have applied.
            LateCommitRefusedError: The request was answered at its deadline before the commit began; nothing applied.
            SecondTransactionError: A transaction is already open in this context.
        """
        async with self._session() as session:
            with _answered_as_the_spec():
                await self._begin(session, read_only=False)
                yield session
                await session.flush()
            commit_begins()
            with _answered_as_the_spec(committing=True):
                await session.commit()

    @asynccontextmanager
    async def filing(self) -> AsyncGenerator[AsyncSession]:
        """One read-write transaction for bookkeeping around a request's change.

        That is an announcement owed, a commit turn, or the bare row the change will hold. Its commit does not count as the
        request's commit, so a deadline that passes after it still answers that nothing applied. Never write the change
        itself in it: an unanswered commit is reported here as unavailable.

        Raises:
            ServiceUnavailableError: No connection was given in time, or the database did not answer, the commit included.
            TransactionRolledBackError: The database rolled it back for another transaction's sake.
            InternalError: The database refused a statement or the commit.
            SecondTransactionError: A transaction is already open in this context.
        """
        async with self._session() as session:
            with _answered_as_the_spec():
                await self._begin(session, read_only=False)
                yield session
                await session.commit()

    @asynccontextmanager
    async def _session(self) -> AsyncGenerator[AsyncSession]:
        """The context's one session. What it did not commit is rolled back when it closes."""
        if _OPEN.get():
            raise SecondTransactionError("a transaction is already open on this request path: pass its session down instead of opening another")
        opened = _OPEN.set(True)
        try:
            async with AsyncSession(self._engine, expire_on_commit=False) as session:
                yield session
        finally:
            _OPEN.reset(opened)

    async def _begin(self, session: AsyncSession, *, read_only: bool) -> None:
        """Take a connection for one transaction and record how long that took."""
        attributes = self._measured.attributes
        started = perf_counter()
        # `None` leaves the access mode to the server, so a standby refuses a write. `False`, which the pool leaves on a
        # connection that served a read (SQLAlchemy 2.1.9), begins `READ WRITE` whatever `default_transaction_read_only` says.
        access: dict[str, bool | None] = {"postgresql_readonly": True if read_only else None}
        try:
            await session.connection(execution_options=access)
        except sa_exc.SQLAlchemyError as failed:
            _INSTRUMENTS.wait_time.record(perf_counter() - started, {**attributes, _ERROR_TYPE: type(failed).__name__})
            if isinstance(failed, sa_exc.TimeoutError):
                _INSTRUMENTS.timeouts.add(1, attributes)
            raise
        _INSTRUMENTS.wait_time.record(perf_counter() - started, attributes)

    async def dispose(self) -> None:
        """Close every pooled connection and end the pool's threads and metrics."""
        if self._measured in _OPEN_POOLS:
            _OPEN_POOLS.remove(self._measured)
        await self._engine.dispose()
        await run_in_threadpool(self._threads.close)


def connector(
    address: DatabaseAddress, *, credential: CredentialSource, application_name: str, session: str = ""
) -> Callable[[], Awaitable[psycopg.AsyncConnection]]:
    """A function that opens one connection to `address`, asking `credential` for its login each time.

    Args:
        address: The database and the base role to act as.
        credential: Gives the login.
        application_name: The name the connection reports to the server.
        session: More `-c` settings for each session.
    """

    async def connect() -> psycopg.AsyncConnection:
        return await _connect(address, await credential(), application_name=application_name, session=session)

    return connect


async def _connect(address: DatabaseAddress, credential: DatabaseCredential, *, application_name: str, session: str = "") -> psycopg.AsyncConnection:
    """A new connection to `address`, logged in with `credential` and acting as the base role."""
    return await psycopg.AsyncConnection.connect(
        host=address.database_host,
        port=address.database_port,
        dbname=address.database_name,
        user=credential.username,
        password=credential.password.get_secret_value() or None,
        connect_timeout=_CONNECT_TIMEOUT_SECONDS,
        # Refuse a server that asks for the password in clear text or lets the client in without one.
        require_auth="scram-sha-256",
        sslmode=address.database_sslmode.value,
        # libpq refuses `system` under any mode but `verify-full`, and psycopg leaves out a parameter that is None.
        sslrootcert=str(address.database_sslrootcert) if address.database_sslmode is DatabaseTls.VERIFY_FULL else None,
        # A server that vanishes without a reset is noticed in about a minute. The kernel's default is two hours, during
        # which the statement would hold its pool slot.
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
        tcp_user_timeout=60_000,
        application_name=application_name,
        # The server probes the client in the same way, so a client that vanishes loses its locks in about a minute.
        options=(
            f"-c TimeZone=UTC -c role={address.database_role} -c idle_in_transaction_session_timeout={address.database_idle_in_transaction_timeout_seconds}s "
            f"-c statement_timeout={address.database_statement_timeout_seconds}s "
            f"-c tcp_keepalives_idle=30 -c tcp_keepalives_interval=10 -c tcp_keepalives_count=3 -c tcp_user_timeout=60000 {session}"
        ).strip(),
    )


def database_dependency(settings: DatabaseSettings, *, threads: ThreadSet, application_name: str) -> Dependency:
    """The readiness check of the catalog's database: a new login with the current credential that answers one query.

    A new login shows a refused credential, which a pooled connection opened earlier would hide, and it takes no
    connection a transaction waits for. The check is reported and never takes the process out of rotation, since each door
    answers the outage itself (ADR 0230). Give it threads other than the request threadpool's, which a burst can use up.
    """

    async def read() -> None:
        credential = await threads.run(_read_credential, settings.database_credentials_dir)
        async with await _connect(settings, credential, application_name=f"{application_name}{_HEALTH_SUFFIX}") as connection:
            await connection.execute("SELECT 1")

    return Dependency(name="database", read=read, required=False)


def _trace_every_engine() -> None:
    """Trace the statements of every engine built after this call. Later calls do nothing.

    `opentelemetry-instrument` skips SQLAlchemy, because the instrumentation (0.66b2) declares `sqlalchemy < 2.1.0` and
    2.1.9 is installed, so it is installed here without that check. Its one metric repeats `db.client.connection.count`
    under an older name and is dropped. A span carries a statement's text with placeholders and no bound value.
    """
    instrumentor = SQLAlchemyInstrumentor()
    if not instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.instrument(skip_dep_check=True, meter_provider=NoOpMeterProvider())


def _failed_without_values(context: ExceptionContext) -> None:
    """End a refused statement's span with the error's class and SQLSTATE only.

    The instrumentation would set the span's status to the error's text, which quotes bound values such as an email
    address. This handler must run before it, and removes the span so that the instrumentation finds none.
    """
    execution = context.execution_context
    span = getattr(execution, "_otel_span", None)
    if span is None:
        return
    setattr(execution, "_otel_span", None)  # noqa: B010 — the instrumentation's own attribute, which a type does not declare
    failed = context.original_exception
    sqlstate = getattr(failed, "sqlstate", None)
    span.set_status(Status(StatusCode.ERROR, f"{type(failed).__name__} (SQLSTATE {sqlstate})" if sqlstate else type(failed).__name__))
    span.set_attributes(_failure_attributes(failed))
    span.end()


def _failure_attributes(failed: BaseException) -> dict[str, str]:
    """What a refused statement failed with: the server's SQLSTATE, or the error's class where the server named none."""
    sqlstate = getattr(failed, "sqlstate", None)
    return {_ERROR_TYPE: type(failed).__name__} if sqlstate is None else {_ERROR_TYPE: sqlstate, _RESPONSE_STATUS: sqlstate}


def _statement_sent(_connection: Connection, _cursor: object, _statement: str, _parameters: object, execution: ExecutionContext, _many: object) -> None:
    vars(execution)[_SENT] = perf_counter()


def _statement_answered(_connection: Connection, _cursor: object, statement: str, _parameters: object, execution: ExecutionContext, _many: object) -> None:
    _record_statement(execution, statement)


def _statement_failed(context: ExceptionContext) -> None:
    # A failed login, commit, rollback or fetch has no statement.
    if context.execution_context is not None and context.statement is not None:
        _record_statement(context.execution_context, context.statement, failed=context.original_exception)


def _record_statement(execution: ExecutionContext, statement: str, *, failed: BaseException | None = None) -> None:
    """Record how long `statement` took, by its first word: its text, its table and its values stay in the process."""
    if (sent := vars(execution).pop(_SENT, None)) is None:
        return  # it failed before it was sent, or after it was answered and recorded
    word = statement.split(maxsplit=1)[0].upper()
    attributes = {_SYSTEM: "postgresql", _OPERATION: word if word in _OPERATIONS else _OTHER}
    if failed is not None:
        attributes |= _failure_attributes(failed)
    _INSTRUMENTS.statements.record(perf_counter() - sent, attributes)


def open_database(settings: DatabaseSettings, *, application_name: str) -> Database:
    """A pool on the database `settings` names, bound to the running event loop. It connects at the first transaction.

    Raises:
        TypeError: The engine's pool is not a `QueuePool`, so its connections cannot be counted.
        RuntimeError: No event loop runs on this thread.
    """
    threads = ThreadSet("database-credentials")
    credential = credential_files(settings.database_credentials_dir, threads=threads)
    _trace_every_engine()
    # The instrumentation wraps the module's attribute, so an imported name would build an engine that is not traced.
    engine = sqlalchemy_asyncio.create_async_engine(
        "postgresql+psycopg://",
        async_creator=connector(settings, credential=credential, application_name=application_name),
        pool_size=settings.database_pool_size,
        max_overflow=0,
        pool_timeout=settings.database_acquire_timeout_seconds,
        pool_recycle=settings.database_recycle_seconds,
        pool_pre_ping=True,
        # Bound values are names, emails and searches, and would otherwise be printed in every error.
        hide_parameters=True,
        # A statement after a lock must see what was committed while it waited, whatever the server's default level is.
        isolation_level="READ COMMITTED",
    )
    if not isinstance(engine.pool, QueuePool):
        raise TypeError(f"a pool on the catalog's database must be a QueuePool, got {type(engine.pool).__name__}")
    # Registered on the dialect's class so that it runs before the instrumentation's handler, which is on the engine.
    # SQLAlchemy 2.1.9 ignores `insert=True` for an engine's `handle_error`.
    dialect = type(engine.sync_engine.dialect)
    if not event.contains(dialect, "handle_error", _failed_without_values):
        event.listen(dialect, "handle_error", _failed_without_values)
    event.listen(engine.sync_engine, "before_cursor_execute", _statement_sent)
    event.listen(engine.sync_engine, "after_cursor_execute", _statement_answered)
    event.listen(engine.sync_engine, "handle_error", _statement_failed)
    measured = _MeasuredPool(
        connections=engine.pool,
        limit=settings.database_pool_size,
        credentials_dir=settings.database_credentials_dir,
        refresh_seconds=settings.database_credentials_refresh_seconds,
        attributes={_POOL_NAME: f"{application_name}@{settings.database_host}:{settings.database_port}/{settings.database_name}"},
    )
    # Export the series at 0 from the start, or an alert on its increase would miss the first timeout.
    _INSTRUMENTS.timeouts.add(0, measured.attributes)
    _OPEN_POOLS.append(measured)
    # A held lock's connection is idle while its holder works, so the server must not end it for that.
    lock_login = connector(settings, credential=credential, application_name=f"{application_name}{_LOCK_SUFFIX}", session="-c idle_session_timeout=0")
    return Database(engine, measured, anyio.lowlevel.current_token(), threads=threads, lock_login=lock_login)
