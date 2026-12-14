"""The catalog's database as a lakehouse process opens it: one async engine a process, and one transaction a request path
(ADR 0230 §8, §10). The catalog and maintenance each open their own pool, as their own base role.

The engine is private to this module. A door reaches the database only through :meth:`Database.reading` and
:meth:`Database.writing`, each one transaction on one pooled connection, and passes the session it yields down to every
query of its path, so no path holds two connections at once: a second transaction opened while one is open in the same
context is refused (:class:`SecondTransactionError`). A door leaves its block, and so commits, before it announces and
before it answers, which is why the session is no FastAPI dependency (a ``yield`` dependency would commit after the
response is sent).

What the database answers leaves this module as the spec's errors (:func:`_answered`). A write's commit is a step of
its own, after what the block sent is flushed. Before it, nothing applied: a database that did not answer is the outage a
retry may heal (503), and one that refused is an internal error (500). A commit is proven rolled back only by the
server's answer; without it the write may have applied, which is an error of its own and never a retryable one
(:class:`~lakehouse.problems.ns_errors.CommitOutcomeUnknownError`, ADR 0230 §6). A write reports its commit to its
request just before it begins (:func:`~lakehouse.process.request_commits.commit_begins`): a request deadline passing from
then on answers the same, and a request its deadline already answered 503 refuses the commit, so the write rolls back.

Each NEW connection reads its ``username`` and ``password`` from the credential directory the secret store renders, both
from one version of it, so a credential replaced there is the next connection's, with no restart; a connection is
recycled within the credential's life (``pool_recycle``). A process that runs one task connects instead on a credential
the store issued it for that task alone, held in memory (:func:`held_credential`: the migration's). The secret store's
database engine issues each credential as a login role of its own in the base role, which it drops when the lease ends
([[LH-614]]), so every session acts as the base role (``RASK_DATABASE_ROLE``): what it may do is that role's grants, and
what it creates is that role's, so the credential's own role owns nothing when it is dropped. A login the server refuses
(a revoked or expired credential; psycopg 3.3.9 reports it with no SQLSTATE, measured 2026-11-28) is the outage the
store's next credential heals.

What the pool holds, how long a transaction waits for the pool to give it a connection (a wait that ends without one
under the ``error.type`` it ended with), and each wait the pool gives up on are exported as OpenTelemetry's database
client connection metrics (``db.client.connection.*``), every pool a process holds open under a name of its own
(``db.client.connection.pool.name``: the name its connections report to the server, and the database they reach), so a
pool whose every connection is held shows before its doors' 503s are what says so. Readiness reads the database apart
from the pool (:func:`database_dependency`), and a lock held across work that uses the pool is held on a login of its own
(:meth:`Database.holding`).

Every statement a pool runs is a span of the request's trace (`opentelemetry-instrumentation-sqlalchemy`,
:func:`_trace_every_engine`), named by its operation and carrying its text with the placeholders, never a value bound to
it: a statement's values are a caller's names, emails and searches.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Generator, Sequence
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
from sqlalchemy import TextClause, event, text
from sqlalchemy import exc as sa_exc
from sqlalchemy.engine import ExceptionContext
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import QueuePool
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.problems.ns_errors import CommitOutcomeUnknownError, DatabaseUnansweredError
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

#: The schema every table of the catalog's database lives in, Alembic's version table among them.
SCHEMA: Final = "rask"

#: What the readiness read's own connection appends to its process's application name, so an operator counts the doors'
#: sessions apart from it.
_HEALTH_SUFFIX: Final = "-health"
#: What a held lock's own login appends to its process's application name (:meth:`Database.holding`).
_LOCK_SUFFIX: Final = "-lock"
#: Takes the session lock named by a key at once or not at all: a bigint of the key's text, as the catalog's
#: transaction-scoped locks are named.
_TRY_LOCK: Final = "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))"
#: What a held lock's login asks to learn its session still stands.
_STILL_HERE: Final = "SELECT 1"

#: Whether a transaction of this module is open in the running context: the guard a second open is refused by.
_OPEN: Final[ContextVar[bool]] = ContextVar("database_transaction_open", default=False)

_READ_ONLY: Final = (text("SET TRANSACTION READ ONLY"),)

#: OpenTelemetry's attributes for a pool's metrics: which pool (``server.address:server.port/db.namespace``, as the
#: semantic conventions name a pool that has no name of its own), whether a connection is in use, and what a wait that
#: ended without a connection ended with (the exception's class name, as every lakehouse metric names one).
_POOL_NAME: Final = "db.client.connection.pool.name"
_STATE: Final = "db.client.connection.state"
_ERROR_TYPE: Final = "error.type"
#: The waits a transaction's connection takes, up to twice the pool's default acquire timeout.
_WAIT_BOUNDS: Final = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10)


class DatabaseTls(StrEnum):
    """How a connection to the catalog's database holds TLS, as libpq's ``sslmode`` names it.

    ``verify-full`` refuses a server whose certificate the root does not sign for the host the connection dialled, so a
    session reaches only the server it names, encrypted; ``disable`` is for a server that serves no TLS, the development
    fixture inside the namespace. No mode between them is offered: each either admits a server it cannot verify or
    falls back to plain text.
    """

    VERIFY_FULL = "verify-full"
    DISABLE = "disable"


class DatabaseAddress(BaseSettings):
    """Where the catalog's database is and how a session there is opened, from ``RASK_DATABASE_*``: what every
    connection to it needs, whichever credential it opens with. The host and the database are required."""

    model_config = SettingsConfigDict(validate_by_name=True, validate_by_alias=True, env_prefix="RASK_", extra="ignore")

    database_host: str = Field(alias="RASK_DATABASE_HOST")
    database_port: int = Field(default=5432, alias="RASK_DATABASE_PORT")
    database_name: str = Field(alias="RASK_DATABASE_NAME")
    #: The base role every session acts as, whichever credential opened it: a role name the chart writes.
    database_role: str = Field(alias="RASK_DATABASE_ROLE", pattern=r"^[a-z_][a-z0-9_]{0,62}$")
    database_connect_timeout_seconds: int = Field(default=5, gt=0, alias="RASK_DATABASE_CONNECT_TIMEOUT_SECONDS")
    #: How long the server lets a session sit idle inside a transaction before it ends the session and the locks it holds:
    #: a bound on a process that stopped driving its transaction, far above any wait a transaction makes on purpose between
    #: two of its statements (a grant or a revoke in OpenFGA).
    database_idle_in_transaction_timeout_seconds: int = Field(default=300, gt=0, alias="RASK_DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS")
    #: How long the server lets one statement run before it cancels it: the bound on a statement nothing waits for any
    #: more (a request answered at its deadline leaves its statement running), above the ten seconds a write waits on a
    #: row lock (`catalog.services.row_locks`), so a lock wait still answers its conflict first.
    database_statement_timeout_seconds: int = Field(default=30, gt=0, alias="RASK_DATABASE_STATEMENT_TIMEOUT_SECONDS")
    #: How a connection holds TLS (libpq's ``sslmode``): the platform's database is dialled ``verify-full``, the
    #: development fixture, which serves none inside the namespace, ``disable`` (ADR 0220).
    database_sslmode: DatabaseTls = Field(default=DatabaseTls.VERIFY_FULL, alias="RASK_DATABASE_SSLMODE")
    #: The root a server's certificate is verified against under ``verify-full``: a certificate file that exists at
    #: boot, or ``system`` for the image's trust store (its `SSL_CERT_FILE`, `.docker/rest-catalog.dockerfile`).
    database_sslrootcert: Literal["system"] | FilePath = Field(default="system", alias="RASK_DATABASE_SSLROOTCERT")


class DatabaseSettings(DatabaseAddress):
    """Where the catalog's database is, the credential a process's pool opens its sessions with, and how the pool is
    sized, from ``RASK_DATABASE_*``.

    The credential directory is required: a pool reads the credential from its files at every new connection.
    """

    #: Holds the files ``username`` and ``password``, read at every new connection, and the credential's issue time
    #: (:data:`CREDENTIAL_ISSUED_FILE`).
    database_credentials_dir: Path = Field(alias="RASK_DATABASE_CREDENTIALS_DIR")
    #: The seconds between the credentials the store issues into those files, as git declares them: a credential older
    #: than two of them stopped being renewed.
    database_credentials_refresh_seconds: int = Field(default=900, gt=0, alias="RASK_DATABASE_CREDENTIALS_REFRESH_SECONDS")
    database_pool_size: int = Field(default=4, ge=1, alias="RASK_DATABASE_POOL_SIZE")
    #: How long a transaction waits for a pooled connection before the door answers unavailable.
    database_acquire_timeout_seconds: float = Field(default=5, gt=0, alias="RASK_DATABASE_ACQUIRE_TIMEOUT_SECONDS")
    #: A connection older than this is replaced at its next checkout, inside the credential's life.
    database_recycle_seconds: int = Field(default=900, gt=0, alias="RASK_DATABASE_RECYCLE_SECONDS")


class DatabaseCredential(BaseModel):
    """A login to the catalog's database: a role the store's database engine issued, and its password."""

    model_config = ConfigDict(frozen=True)

    username: str
    password: SecretStr


#: What a connection asks for the credential it opens with, at the moment it opens.
type CredentialSource = Callable[[], Awaitable[DatabaseCredential]]


#: The kubelet keeps each version of a mounted Secret in a directory of its own and points ``..data`` at the current one,
#: swapping it with one rename and then removing the old version (`pkg/volume/util/atomic_writer.go`): both files read
#: through one resolved ``..data`` are one credential, where two files read by their own links can straddle a swap and
#: pair one credential's name with the next one's password.
_CURRENT_VERSION: Final = "..data"
#: The file beside ``username`` and ``password`` that holds when the credential was issued, as Unix seconds. The chart's
#: ExternalSecret stamps it at each issue (ESO's ``now``), so it travels with the credential: a pod started later reads
#: the time it was issued, where the files' own times are the kubelet's write at that pod's mount.
CREDENTIAL_ISSUED_FILE: Final = "issued_at"


def _read_credential(directory: Path) -> DatabaseCredential:
    """``directory``'s credential, both files of one version when the kubelet writes them, and as they are otherwise."""
    current = directory / _CURRENT_VERSION
    if not current.is_symlink():
        return _read_version(directory)
    try:
        return _read_version(current.resolve(strict=True))
    except FileNotFoundError:
        # Resolved just before a swap: the kubelet removed that version, so the one ``..data`` names now is read.
        return _read_version(current.resolve(strict=True))


def _read_version(version: Path) -> DatabaseCredential:
    return DatabaseCredential(
        username=(version / "username").read_text(encoding="utf-8").strip(),
        password=SecretStr((version / "password").read_text(encoding="utf-8").strip()),
    )


def credential_files(directory: Path, *, threads: ThreadSet) -> CredentialSource:
    """The credential the files ``username`` and ``password`` in ``directory`` hold, read at each call on ``threads``:
    the kubelet replaces them before a lease ends, so the next connection opens on the next credential with no restart.

    Never read on the request pool: a request thread waiting on its pool (:meth:`Database.read_blocking`) holds a thread
    of that pool while the pool opens the connection it waits for, so a read there would wait for a thread a full pool
    never frees."""

    async def read() -> DatabaseCredential:
        return await threads.run(_read_credential, directory)

    return read


def held_credential(credential: DatabaseCredential) -> CredentialSource:
    """``credential`` at every call: one issued for a single task, held in memory for that task alone."""

    async def held() -> DatabaseCredential:
        return credential

    return held


class SecondTransactionError(RuntimeError):
    """A transaction was opened while another of the same request path was open: a second connection, which no
    lakehouse process takes (ADR 0230 §10). A programming fault, answered 500."""


#: The one session end that proves a commit rolled back: idle in its transaction, the session ended before the commit
#: reached it (measured 2026-11-28 on psycopg 3.3.9: FATAL 25P03 at the commit and at the next statement alike).
_IDLE_IN_TRANSACTION_ENDED: Final = "25P03"
#: The SQLSTATEs of a session the server ended or would not begin, which leaves nothing uncommitted applied: an
#: administrator's or a crash's shutdown (57P01, 57P02), a server starting up or in recovery (57P03), and a session ended
#: for idling in its transaction.
_SESSION_ENDED: Final = frozenset({"57P01", "57P02", "57P03", _IDLE_IN_TRANSACTION_ENDED})
#: The SQLSTATE classes that leave a failed commit's outcome unknown even when the server answered: a connection
#: exception (08), insufficient resources (53), operator intervention (57: a terminated session, a shutdown, a cancel),
#: a system error (58) and an internal error (XX).
_COMMIT_UNKNOWN_CLASSES: Final = ("08", "53", "57", "58", "XX")
#: The server's own "statement completion unknown".
_COMPLETION_UNKNOWN: Final = "40003"
#: A statement the server cancelled, past the session's `statement_timeout` or at an operator's cancel: its transaction
#: did not commit, and the same request asked again may be answered.
_STATEMENT_CANCELLED: Final = "57014"
#: A write the server refused as read-only: a standby the pool reached through a switchover, or a database an operator
#: made read-only. Nothing applied, and the same request asked again once a primary answers may be.
_WRITE_REFUSED_READ_ONLY: Final = "25006"


def _answered(exc: sa_exc.SQLAlchemyError, *, committing: bool, read_only: bool = False) -> LanceNamespaceError | None:
    """The spec's error for what the database answered when ``exc`` was raised, ``committing`` a write's commit or not;
    ``None`` for a failure that is no answer of the database's, which is raised as it is: SQLAlchemy refusing how the session
    was used (one used after its transaction failed), or the client's own fault with no SQLSTATE.

    Every statement the server refuses is a refusal, whatever the reason: a constraint the write broke, a lock it could
    not take, and the code's own mistake the server names (a syntax error, a missing GRANT) alike. The answer is the 500 a
    fault gets, naming the refusal's class and SQLSTATE and never the server's words, which quote the values (`refusal`). A door that maps a refusal of its
    own (a constraint it broke) catches the statement's error inside its block, before the block's end answers it. A write
    refused as read-only (25006) in a read-write session is the one refusal answered as unanswered: a standby takes no
    write, and nothing applied. In a ``read_only`` session it is the code's own write or row lock, a refusal like any other.

    psycopg's ``OperationalError`` family holds refusals too (a password, a serialization failure, a deadlock, a lock not
    available, a limit), each carrying its SQLSTATE. A failure on the client's side of the connection (refused, reset,
    timed out) carries none, and the server reports a lost connection under class 08. A login the server refuses carries
    none either (psycopg 3.3.9 raises it as the connection's failure; measured 2026-11-28 on a role that does not exist),
    so it reads as unanswered. A write's commit is proven rolled back only by an ERROR outside 40003 and the classes of
    :data:`_COMMIT_UNKNOWN_CLASSES`, or by a session ended idle in its transaction (FATAL 25P03).
    """
    if isinstance(exc, sa_exc.TimeoutError):  # the pool gave no connection in time
        return DatabaseUnansweredError()
    if not isinstance(exc, sa_exc.DBAPIError) or not isinstance(exc.orig, psycopg.Error):
        return None
    sqlstate, severity = exc.orig.sqlstate, exc.orig.diag.severity_nonlocalized
    if committing:
        if (severity == "FATAL" and sqlstate == _IDLE_IN_TRANSACTION_ENDED) or (sqlstate == _WRITE_REFUSED_READ_ONLY and not read_only):
            return DatabaseUnansweredError()
        if severity == "ERROR" and sqlstate is not None and sqlstate != _COMPLETION_UNKNOWN and not sqlstate.startswith(_COMMIT_UNKNOWN_CLASSES):
            return refusal(exc.orig)
        return CommitOutcomeUnknownError("the catalog's database did not confirm the commit, which may have applied")
    if exc.connection_invalidated:
        return DatabaseUnansweredError()
    if sqlstate is None:
        # The server sent nothing: a connection's failure is the outage, and anything else the client's own fault.
        return DatabaseUnansweredError() if isinstance(exc, sa_exc.OperationalError | sa_exc.InterfaceError) else None
    if sqlstate.startswith("08") or sqlstate in _SESSION_ENDED or sqlstate == _STATEMENT_CANCELLED or (sqlstate == _WRITE_REFUSED_READ_ONLY and not read_only):
        return DatabaseUnansweredError()
    return refusal(exc.orig)


#: The SQLSTATE classes whose primary message names the objects a refusal is about (a role, a table, a privilege, a lock)
#: and never a value a statement bound: insufficient resources (53), object state (55: a lock not available), operator
#: intervention (57), invalid authorization (28), a connection's failure (08) and a syntax or access rule (42: a missing
#: GRANT, a table that does not exist). The others, a data exception (22) and an integrity constraint (23) among them,
#: quote what was bound, so their refusal is named by its class and SQLSTATE alone.
_PRIMARY_NAMES_NO_VALUE: Final = ("08", "28", "42", "53", "55", "57")


def refusal(answer: psycopg.Error) -> InternalError:
    """The database's refusal, named by its class and SQLSTATE, and in the server's primary words only where they name no
    value, on one line, as a pod's wait and the schema command print it.

    The server's words can quote what the statement bound: measured 2026-12-13 on the development fixture's Postgres
    through psycopg 3.3.9, a unique violation's detail reads ``Key (email)=(alice@example.com) already exists.`` and a
    failed cast's primary message ``invalid input syntax for type integer: "Alice Andersson"``. A refusal is logged with
    its traceback, which the pod log and the OTLP export print whole, chain and all, so it carries no detail and no
    context, its primary message only for :data:`_PRIMARY_NAMES_NO_VALUE`, and it is raised without the driver's error as
    its cause (:func:`_answered_as_the_spec`), as a refused statement's span is ended (:func:`_failed_without_values`).
    """
    named = f"{type(answer).__name__} (SQLSTATE {answer.sqlstate})"
    primary = answer.diag.message_primary
    if primary and answer.sqlstate is not None and answer.sqlstate.startswith(_PRIMARY_NAMES_NO_VALUE):
        return InternalError(f"the catalog's database refused: {' '.join(primary.split())}: {named}")
    return InternalError(f"the catalog's database refused: {named}")


@contextmanager
def _answered_as_the_spec(*, committing: bool = False, read_only: bool = False) -> Generator[None]:
    """Raise a failure of the database's as the spec's error for what it answered (:func:`_answered`) in a session that is
    ``read_only`` or not."""
    try:
        yield
    except sa_exc.SQLAlchemyError as exc:
        if (answered := _answered(exc, committing=committing, read_only=read_only)) is None:
            raise
        if isinstance(answered, InternalError):
            # A refusal names its class and SQLSTATE itself; the driver's error would print the values it quotes (`refusal`).
            raise answered from None
        raise answered from exc


class _MeasuredPool(BaseModel):
    """A pool as its metrics read and name it: its connections, the most it opens, the directory its logins come from and
    how often git renews them, and the pool's name."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    connections: QueuePool
    limit: int
    credentials_dir: Path
    refresh_seconds: int
    attributes: dict[str, str]


#: Every pool this process opened and has not disposed of, which the observed metrics read at each export: a process that
#: opens none exports none of them, and one that opens two (the catalog's and maintenance's, run in one process by a test)
#: exports each under its own name.
_OPEN_POOLS: Final[list[_MeasuredPool]] = []


def _held(_options: metrics.CallbackOptions) -> list[metrics.Observation]:
    """Each open pool's connections a transaction holds now and its idle ones."""
    return [
        observation
        for measured in tuple(_OPEN_POOLS)
        for observation in (
            metrics.Observation(measured.connections.checkedout(), {**measured.attributes, _STATE: "used"}),
            metrics.Observation(measured.connections.checkedin(), {**measured.attributes, _STATE: "idle"}),
        )
    ]


def _limit(_options: metrics.CallbackOptions) -> list[metrics.Observation]:
    """The most connections each open pool opens."""
    return [metrics.Observation(measured.limit, measured.attributes) for measured in tuple(_OPEN_POOLS)]


def _credential_issued(_options: metrics.CallbackOptions) -> list[metrics.Observation]:
    """When each open pool's credential was issued, as the stamp in its files says. A pool whose files carry no readable
    stamp reports none."""
    issued: list[metrics.Observation] = []
    for measured in tuple(_OPEN_POOLS):
        try:
            stamp = int((measured.credentials_dir / CREDENTIAL_ISSUED_FILE).read_text(encoding="utf-8").strip())
        except OSError, ValueError:
            continue
        issued.append(metrics.Observation(stamp, measured.attributes))
    return issued


def _credential_refresh(_options: metrics.CallbackOptions) -> list[metrics.Observation]:
    """The seconds between the credentials git declares for each open pool."""
    return [metrics.Observation(measured.refresh_seconds, measured.attributes) for measured in tuple(_OPEN_POOLS)]


class _PoolInstruments(BaseModel):
    """What a transaction's wait for a connection is recorded on; what the pool holds is observed (:func:`_held`)."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    wait_time: metrics.Histogram
    timeouts: metrics.Counter


def _pool_instruments(meter: metrics.Meter) -> _PoolInstruments:
    """The pools' metrics, made on ``meter``: the observed ones read :data:`_OPEN_POOLS`."""
    meter.create_observable_up_down_counter(
        "db.client.connection.count",
        callbacks=[_held],
        unit="{connection}",
        description="Connections the process's pool on the catalog's database holds, by state: in use by a transaction now, or idle.",
    )
    meter.create_observable_up_down_counter(
        "db.client.connection.max",
        callbacks=[_limit],
        unit="{connection}",
        description="The most connections the process's pool on the catalog's database opens.",
    )
    meter.create_observable_gauge(
        "database.credential.issued",
        callbacks=[_credential_issued],
        unit="s",
        description=(
            "When the credential the process's pool on the catalog's database logs in with was issued, as Unix seconds stamped into "
            "its files: a pod started later reads the same time. Older than two refreshes, its renewal stopped, and the pool loses "
            "its logins when its lease ends."
        ),
    )
    meter.create_observable_gauge(
        "database.credential.refresh",
        callbacks=[_credential_refresh],
        unit="s",
        description=(
            "The seconds between the credentials git declares for the process's pool on the catalog's database, which its credential's age is judged by."
        ),
    )
    return _PoolInstruments(
        wait_time=meter.create_histogram(
            "db.client.connection.wait_time",
            unit="s",
            description=(
                "How long a transaction waited for the process's pool on the catalog's database to give it an open connection, a new one's "
                "login included; a wait that ended without one carries the error.type it ended with."
            ),
            explicit_bucket_boundaries_advisory=list(_WAIT_BOUNDS),
        ),
        timeouts=meter.create_counter(
            "db.client.connection.timeouts",
            unit="{timeout}",
            description="Transactions the process's pool on the catalog's database gave no connection within its acquire timeout.",
        ),
    )


_INSTRUMENTS: Final = _pool_instruments(metrics.get_meter("lance.database"))


class SessionLock:
    """A lock :meth:`Database.holding` asked for: whether it was taken, and how its holder learns it ended."""

    def __init__(self, connection: psycopg.AsyncConnection, *, taken: bool) -> None:
        self.taken = taken
        self._connection = connection

    async def lost(self, *, every: float) -> None:
        """Return once the session holding the lock has ended, asking the server every ``every`` seconds."""
        while True:
            await asyncio.sleep(every)
            try:
                await self._connection.execute(_STILL_HERE)
            except psycopg.Error:
                return


class Database:
    """A process's pool on the catalog's database, and the one way to a transaction on it (:func:`open_database`)."""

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
        """The lock named ``key``, which no other session holds while this one does, if this process took it for the block.

        A session lock on a login of its own, outside the pool, taken at once or not at all: it is held while work runs
        that takes the pool's connections itself, so it holds none of them, and it is in no transaction, so an idle lock
        holds back no vacuum and meets no idle-in-transaction timeout. The lock ends with the login: at the block's end,
        when the process dies, and when the server ends the session (an operator's terminate, a failover, a client
        lost for about a minute), which the holder learns from :meth:`SessionLock.lost`.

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
        """One read-only transaction, committed when the block returns; it applies nothing, so a commit the database did
        not answer is only the outage.

        Raises:
            ServiceUnavailableError: No connection was given in time, or the database did not answer.
            InternalError: The database refused a statement of the block.
            SecondTransactionError: A transaction is already open in this context.
        """
        async with self._session() as session:
            with _answered_as_the_spec(read_only=True):
                await self._begin(session, _READ_ONLY)
                yield session
                await session.commit()

    def read_blocking[R](self, read: Callable[[AsyncSession], Awaitable[R]]) -> R:
        """What ``read`` answers in one read-only transaction, run on the loop this pool was opened on, for code on a thread
        of its own that a governance read is one step of (a maintenance pass runs in the threadpool).

        Raises:
            RuntimeError: Called on a thread whose event loop runs, which would wait for itself: code on a loop awaits
                :meth:`reading`.
            ServiceUnavailableError: No connection was given in time, or the database did not answer.
            InternalError: The database refused a statement of ``read``.
        """
        return self._from_a_thread(self._read, read, awaited="reading()")

    def _from_a_thread[R, *Ts](self, call: Callable[[*Ts], Coroutine[Any, Any, R]], *args: *Ts, awaited: str) -> R:
        """What ``call(*args)`` answers, awaited on the loop this pool was opened on from a thread of its own.

        Raises:
            RuntimeError: Called on a thread whose event loop runs, which would wait for itself: code there awaits
                ``awaited``.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return anyio.from_thread.run(call, *args, token=self._loop)
        raise RuntimeError(f"a blocking call on the catalog's database was asked on a thread whose event loop runs; await {awaited} there")

    async def _read[R](self, read: Callable[[AsyncSession], Awaitable[R]]) -> R:
        async with self.reading() as session:
            return await read(session)

    def write_blocking[R](self, change: Callable[[AsyncSession], Awaitable[R]]) -> R:
        """What ``change`` answers in one read-write transaction, run on the loop this pool was opened on, for code on a
        thread of its own that a change of a row is one step of (a drop deletes a table's bytes in the threadpool).

        Raises:
            RuntimeError: Called on a thread whose event loop runs, which would wait for itself: code on a loop awaits
                :meth:`writing`.
            ServiceUnavailableError: No connection was given in time, or the database did not answer before the commit;
                nothing applied.
            InternalError: The database refused a statement of ``change`` or the commit; nothing applied.
            CommitOutcomeUnknownError: The commit got no answer that proves it rolled back, so the write may have applied.
        """
        return self._from_a_thread(self._write, change, awaited="writing()")

    async def _write[R](self, change: Callable[[AsyncSession], Awaitable[R]]) -> R:
        async with self.writing() as session:
            return await change(session)

    def file_blocking[R](self, change: Callable[[AsyncSession], Awaitable[R]]) -> R:
        """What ``change`` answers in one :meth:`filing` transaction, run on the loop this pool was opened on, for code on a
        thread of its own that records a step of a change it has still to make (a keyed write records the version it plans
        before it commits): not the request's commit, so it marks none begun.

        Raises:
            RuntimeError: Called on a thread whose event loop runs, which would wait for itself: code on a loop awaits
                :meth:`filing`.
            ServiceUnavailableError: No connection was given in time, or the database did not answer, the commit included.
            InternalError: The database refused a statement of ``change`` or the commit.
        """
        return self._from_a_thread(self._file, change, awaited="filing()")

    async def _file[R](self, change: Callable[[AsyncSession], Awaitable[R]]) -> R:
        async with self.filing() as session:
            return await change(session)

    def run_blocking[R](self, call: Callable[[], Coroutine[Any, Any, R]]) -> R:
        """What ``call`` answers, awaited on the loop this pool was opened on, for code on a thread of its own whose step
        awaits this pool and state kept on that loop with it (a door's wait for a commit turn).

        Raises:
            RuntimeError: Called on a thread whose event loop runs, which would wait for itself: code on a loop awaits
                ``call`` itself.
            Exception: Whatever ``call`` raises.
        """
        return self._from_a_thread(call, awaited="the call")

    @asynccontextmanager
    async def writing(self) -> AsyncGenerator[AsyncSession]:
        """One read-write transaction, committed when the block returns and rolled back when it raises.

        Raises:
            ServiceUnavailableError: No connection was given in time, or the database did not answer before the commit;
                nothing applied.
            InternalError: The database refused a statement of the block or the commit; nothing applied.
            CommitOutcomeUnknownError: The commit got no answer that proves it rolled back, so the write may have applied.
            LateCommitRefusedError: The request was answered at its deadline before the commit began; nothing applied.
            SecondTransactionError: A transaction is already open in this context.
        """
        async with self._session() as session:
            with _answered_as_the_spec():
                await self._begin(session)
                yield session
                await session.flush()
            commit_begins()
            with _answered_as_the_spec(committing=True):
                await session.commit()

    @asynccontextmanager
    async def filing(self) -> AsyncGenerator[AsyncSession]:
        """One read-write transaction that writes what a request will announce of a change it has still to make, or a commit
        turn it takes or releases around that change, committed when the block returns and rolled back when it raises. Its
        commit is not the request's commit: it applies nothing of the change, so a deadline passing after it still answers
        the request as one that applied nothing, and a commit whose outcome is unknown is only the outage.

        Raises:
            ServiceUnavailableError: No connection was given in time, or the database did not answer, the commit included.
            InternalError: The database refused a statement of the block or the commit.
            SecondTransactionError: A transaction is already open in this context.
        """
        async with self._session() as session:
            with _answered_as_the_spec():
                await self._begin(session)
                yield session
                await session.commit()

    @asynccontextmanager
    async def _session(self) -> AsyncGenerator[AsyncSession]:
        """A session of this context's one transaction; it rolls back whatever it did not commit when it closes."""
        if _OPEN.get():
            raise SecondTransactionError("a transaction is already open on this request path: pass its session down instead of opening another")
        opened = _OPEN.set(True)
        try:
            async with AsyncSession(self._engine, expire_on_commit=False) as session:
                yield session
        finally:
            _OPEN.reset(opened)

    async def _begin(self, session: AsyncSession, first: Sequence[TextClause] = ()) -> None:
        """Take the session's connection, which begins its transaction, and run ``first`` in it. How long the pool took to
        give the connection is recorded, a wait that ended without one under the type it ended with, and a wait the pool
        gave up on is counted."""
        attributes = self._measured.attributes
        started = perf_counter()
        try:
            connection = await session.connection()
        except sa_exc.SQLAlchemyError as failed:
            _INSTRUMENTS.wait_time.record(perf_counter() - started, {**attributes, _ERROR_TYPE: type(failed).__name__})
            if isinstance(failed, sa_exc.TimeoutError):
                _INSTRUMENTS.timeouts.add(1, attributes)
            raise
        _INSTRUMENTS.wait_time.record(perf_counter() - started, attributes)
        for statement in first:
            await connection.execute(statement)

    async def dispose(self) -> None:
        """Close every pooled connection and end the threads it read its credential on; the pool is measured no longer."""
        if self._measured in _OPEN_POOLS:
            _OPEN_POOLS.remove(self._measured)
        await self._engine.dispose()
        await run_in_threadpool(self._threads.close)


def connector(
    address: DatabaseAddress, *, credential: CredentialSource, application_name: str, session: str = ""
) -> Callable[[], Awaitable[psycopg.AsyncConnection]]:
    """What opens one connection to the database ``address`` names, with the credential ``credential`` answers as it
    opens, acting as the base role ``address`` names and reporting ``application_name`` to the server; ``session`` is
    further ``-c`` settings of each session it opens."""

    async def connect() -> psycopg.AsyncConnection:
        return await _connect(address, await credential(), application_name=application_name, session=session)

    return connect


async def _connect(address: DatabaseAddress, credential: DatabaseCredential, *, application_name: str, session: str = "") -> psycopg.AsyncConnection:
    """A new connection to the database ``address`` names, logged in with ``credential``, acting as the base role."""
    return await psycopg.AsyncConnection.connect(
        host=address.database_host,
        port=address.database_port,
        dbname=address.database_name,
        user=credential.username,
        password=credential.password.get_secret_value() or None,
        connect_timeout=address.database_connect_timeout_seconds,
        # The client refuses a server that asks for the password in clear or admits it with none: a credential is shown
        # only to a server that proves it holds its SCRAM verifier (libpq 16 and later; psycopg-binary bundles 18).
        require_auth="scram-sha-256",
        sslmode=address.database_sslmode.value,
        # Only `verify-full` reads a root, and libpq refuses `system` under any weaker mode (measured on libpq 18: `weak
        # sslmode "disable" may not be used with sslrootcert=system`); psycopg leaves out a parameter given as None.
        sslrootcert=str(address.database_sslrootcert) if address.database_sslmode is DatabaseTls.VERIFY_FULL else None,
        # A server lost with no reset (a node gone, a partition) is noticed in about a minute: a first probe after 30 s
        # idle, three 10 s apart, and sent data unacknowledged for 60 s, instead of the node's two hours of TCP keepalive
        # (measured 2026-11-29 on the development node: `net.ipv4.tcp_keepalive_time` 7200), so a statement in flight
        # frees its pool slot.
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
        tcp_user_timeout=60_000,
        application_name=application_name,
        # A time the database stamps is read back in UTC, as every time the catalog answers is. The server probes the
        # session as the client does (the `tcp_*` settings), so a client lost with no reset ends its session, and with it
        # any lock or transaction it held, in about a minute rather than the node's two hours.
        options=(
            f"-c TimeZone=UTC -c role={address.database_role} -c idle_in_transaction_session_timeout={address.database_idle_in_transaction_timeout_seconds}s "
            f"-c statement_timeout={address.database_statement_timeout_seconds}s "
            f"-c tcp_keepalives_idle=30 -c tcp_keepalives_interval=10 -c tcp_keepalives_count=3 -c tcp_user_timeout=60000 {session}"
        ).strip(),
    )


def database_dependency(settings: DatabaseSettings, *, threads: ThreadSet, application_name: str) -> Dependency:
    """The catalog's database as readiness reads it: a new login with the credential its files hold now, acting as the
    base role, that answers one query, reported to the server as ``application_name`` with ``-health`` after it. That is
    what the process's next connection needs, so a credential the server refuses reads as the outage it is, which a pooled
    connection opened earlier would not show; and the read takes no connection a transaction waits for. The files are read
    on ``threads``, the process's own, never behind a burst of sync doors holding every thread of the request pool.

    Reported, never gating (ADR 0230 §12): only what reads a governance record needs the database, and each answers its
    outage itself (a door the spec's 503 with a retry hint), which a replica out of rotation could not answer at all.
    """

    async def read() -> None:
        credential = await threads.run(_read_credential, settings.database_credentials_dir)
        async with await _connect(settings, credential, application_name=f"{application_name}{_HEALTH_SUFFIX}") as connection:
            await connection.execute("SELECT 1")

    return Dependency(name="database", read=read, required=False)


def _trace_every_engine() -> None:
    """Have every engine built through SQLAlchemy from now on trace its statements, once a process.

    INSTRUMENTED HERE, NOT BY `opentelemetry-instrument`: the locked instrumentation (0.66b2) declares
    ``sqlalchemy >= 1.0.0, < 2.1.0`` and the lock holds 2.1.9, so the launcher skips it as a dependency conflict; the
    dependency check is skipped here, and a catalog request's statements reaching its trace on 2.1.9 is
    `services/catalog/tests/test_a_requests_trace_carries_its_statements_and_none_of_their_values.py`. The engine is
    built through the module's own ``create_async_engine``, which the instrumentation wraps, so an engine built before or
    after another is traced alike.

    Its one metric, ``db.client.connections.usage`` (the semantic conventions' former name, keyed ``pool.name`` and
    ``state``), is this module's ``db.client.connection.count`` again, so it is given a meter that exports nothing: a
    pool exports its connections once, under the names its ``max``, ``wait_time`` and ``timeouts`` share. It records no
    bound value: it offers no option to (its options are the engines, the providers and the SQL commenter), and the
    commenter, which would append the trace context to every statement's text, stays off.
    """
    instrumentor = SQLAlchemyInstrumentor()
    if not instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.instrument(skip_dep_check=True, meter_provider=NoOpMeterProvider())


def _failed_without_values(context: ExceptionContext) -> None:
    """End a refused statement's span with a status naming the failure's class and SQLSTATE, never its text.

    A refused statement's text carries what was bound to it: measured 2026-12-13 on the development fixture's Postgres
    through psycopg 3.3.9, a unique violation reads ``DETAIL:  Key (email)=(alice@example.com) already exists.`` and a
    failed cast ``invalid input syntax for type integer: "Alice Andersson"``. The instrumentation sets its span's status
    to that text, so this handler, which runs before it, ends the span first and takes it from the statement's context,
    where the instrumentation then finds none (its ``_otel_span``).
    """
    execution = context.execution_context
    span = getattr(execution, "_otel_span", None)
    if span is None:
        return
    setattr(execution, "_otel_span", None)  # noqa: B010 — the instrumentation's own attribute, which a type does not declare
    failed = context.original_exception
    sqlstate = getattr(failed, "sqlstate", None)
    span.set_status(Status(StatusCode.ERROR, f"{type(failed).__name__} (SQLSTATE {sqlstate})" if sqlstate else type(failed).__name__))
    span.end()


def open_database(settings: DatabaseSettings, *, application_name: str) -> Database:
    """A pool over ``settings`` whose connections report ``application_name`` to the server, observed from now on; it
    connects at the first transaction, never here. Opened on the running event loop, which its connections and every
    :meth:`Database.read_blocking` are bound to.

    Raises:
        TypeError: The engine's pool is no queue of connections, so what it holds cannot be observed.
        RuntimeError: No event loop runs on this thread.
    """
    # The pool's own threads, so opening a connection for a request thread that waits on the pool needs none of the
    # request pool's.
    threads = ThreadSet("database-credentials")
    credential = credential_files(settings.database_credentials_dir, threads=threads)
    _trace_every_engine()
    engine = sqlalchemy_asyncio.create_async_engine(
        "postgresql+psycopg://",
        async_creator=connector(settings, credential=credential, application_name=application_name),
        pool_size=settings.database_pool_size,
        max_overflow=0,
        pool_timeout=settings.database_acquire_timeout_seconds,
        pool_recycle=settings.database_recycle_seconds,
        pool_pre_ping=True,
        # A statement's bound values are a caller's names, emails and searches: a refused statement's error carries them
        # (`[parameters: ...]`) into every log line that prints it, so the error names the statement alone.
        hide_parameters=True,
        # Every statement takes a snapshot of its own, whatever the platform's server defaults to: a principal's profile
        # lock orders a sighting after an offboarding only because the sighting's upsert, a statement after the lock,
        # reads what the offboarding committed (`catalog.services.principal_profiles.hold_principal`).
        isolation_level="READ COMMITTED",
    )
    if not isinstance(engine.pool, QueuePool):
        raise TypeError(f"a pool on the catalog's database must be a QueuePool, got {type(engine.pool).__name__}")
    # On the dialect's class, once a process: a class's handlers run before an engine's, where the instrumentation
    # registers its own, and `insert=True` cannot put one first, since SQLAlchemy 2.1.9 routes an engine's `handle_error`
    # to its dialect without it (`DialectEvents._listen`, measured).
    dialect = type(engine.sync_engine.dialect)
    if not event.contains(dialect, "handle_error", _failed_without_values):
        event.listen(dialect, "handle_error", _failed_without_values)
    measured = _MeasuredPool(
        connections=engine.pool,
        limit=settings.database_pool_size,
        credentials_dir=settings.database_credentials_dir,
        refresh_seconds=settings.database_credentials_refresh_seconds,
        attributes={_POOL_NAME: f"{application_name}@{settings.database_host}:{settings.database_port}/{settings.database_name}"},
    )
    # The series exists at 0 from the pool's opening, so the pool's first timeout is an increase the alert rule reads.
    _INSTRUMENTS.timeouts.add(0, measured.attributes)
    _OPEN_POOLS.append(measured)
    # A held lock's login sits idle while its holder's work runs, so a server's idle-session limit must not end it.
    lock_login = connector(settings, credential=credential, application_name=f"{application_name}{_LOCK_SUFFIX}", session="-c idle_session_timeout=0")
    return Database(engine, measured, anyio.lowlevel.current_token(), threads=threads, lock_login=lock_login)
