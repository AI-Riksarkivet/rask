"""The table a door acts on, and the row that holds its location and uuid.

A door resolves its table's name once, with `resolve`, and acts on that reading through `DoorTable`, which refuses once the
row has changed (ADR 0173). A door that changes the table's name first marks the row with `mark`. The mark lands only on
the row as it was read, so of two such changes at once one is refused.
"""

import logging
from collections.abc import Awaitable, Callable, Collection, Generator
from contextlib import contextmanager
from functools import partial
from typing import Any, Final, Protocol
from uuid import UUID, uuid4

import lance
from lance_namespace import (
    ConcurrentModificationError,
    CreateTableVersionRequest,
    DescribeTableRequest,
    DescribeTableResponse,
    InternalError,
    InvalidTableStateError,
    LanceNamespace,
    LanceNamespaceError,
    NamespaceNotFoundError,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import native
from catalog.core.base_judge import BaseJudge
from catalog.core.config import CatalogStore
from catalog.core.namespace import open_resolved_dataset, open_resolved_dataset_unchecked
from catalog.core.version_retention import recorded_branch
from catalog.services import commit_rows, commit_turns, contracts, hidden_branch_rows, provenance, table_rows
from catalog.services.hidden_branch_rows import HiddenBranch
from catalog.services.object_uuids import UnidentifiedTableError
from catalog.services.protections import require_not_protected
from catalog.services.table_governance import TableGovernance, read_governance
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError
from lakehouse.records import committed_files, history_holds
from lakehouse.records import table_rows as rows
from lakehouse.records.control_root import ControlRoot
from lakehouse.records.table_rows import TableRow
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.outage import reads_as_store_outage


log = logging.getLogger(__name__)


class ResolvedTable(BaseModel):
    """What a table's name meant when the request reached its door."""

    segments: list[str]
    #: `None` when the name names no table.
    location: str | None = None
    #: The row that holds the location, as it was read. `None` when no row holds it.
    claim: TableRow | None = None
    #: The name names no table because its namespace does not exist.
    namespace_absent: bool = False
    #: The backend's answer to a plain describe of the name. `None` when the name names no table.
    described: DescribeTableResponse | None = None

    @property
    def uuid(self) -> str | None:
        """The table's uuid, or `None` when no row holds its location."""
        return self.claim.uuid if self.claim is not None else None

    def require_uuid(self) -> str:
        """The table's uuid.

        Raises:
            TableNotFoundError: The name names no table.
            UnidentifiedTableError: No row holds the table's location.
        """
        return self.require_row().uuid

    def require_row(self) -> TableRow:
        """The row that holds the table's location.

        Raises:
            TableNotFoundError: The name names no table.
            UnidentifiedTableError: No row holds the table's location.
        """
        if self.location is None:
            raise TableNotFoundError(f"table not found: {self.segments}")
        if self.claim is None:
            log.warning("table_uuid_unrecorded", extra={"table": self.segments, "location": self.location})
            raise UnidentifiedTableError(self.segments, location=self.location)
        return self.claim


class TableClaims(ControlRoot):
    """The control root, with the database that holds the tables' rows."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    database: SkipValidation[Database]


def control_root(settings: CatalogStore) -> ControlRoot:
    """The catalog's control root, with the credential that writes it."""
    return ControlRoot(control_root=settings.registry_root, storage_options=settings.storage_options())


def claims_of(settings: CatalogStore, database: Database) -> TableClaims:
    """`control_root`, with the database that holds the tables' rows."""
    return TableClaims(control_root=settings.registry_root, storage_options=settings.storage_options(), database=database)


def resolve(ns: LanceNamespace, database: Database, segments: list[str]) -> ResolvedTable:
    """Resolve a table's name to its location and the row that holds it. Blocking.

    A declared table without a version resolves too. A name that names no table gives a result without a location, so that a
    door can make its other checks before it answers, such as finding that a repeated request already ended the table.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    if not segments:
        return ResolvedTable(segments=[])
    try:
        described = native.call(ns, "describe_table", DescribeTableRequest(id=segments))
    except TableNotFoundError:
        return ResolvedTable(segments=segments)
    except NamespaceNotFoundError:
        return ResolvedTable(segments=segments, namespace_absent=True)
    location = described.location or None
    if location is None:
        return ResolvedTable(segments=segments)
    held = database.read_blocking(partial(rows.at_path, location=location))
    return ResolvedTable(segments=segments, location=location, claim=held, described=described)


type _Open = Callable[..., lance.LanceDataset]


class DoorTable:
    """The table a door acts on, as its name resolved when the request reached the door.

    The caller was authorized for the uuid that was read then, so every open checks that the location still belongs to that
    table: the row is unchanged and not in the trash (`require_held`). A drop, an undrop, a rename and a deregister each
    change the row, and the door then answers 409 and does not act on another table.

    A call to the native backend takes the name and no location. A read is therefore checked after the call
    (`read_natively`), and a write right before it (`write_natively`, `finalize_version`).
    """

    def __init__(
        self,
        ns: LanceNamespace,
        claims: TableClaims,
        resolved: ResolvedTable,
        *,
        judge: BaseJudge,
        file_commit: CommitFiler | None,
        database: Database,
        originator: str | None,
    ) -> None:
        self._ns = ns
        self._claims = claims
        self._resolved = resolved
        self._judge = judge
        self._file_commit = file_commit
        self._database = database
        #: The person the request named, stored with each commit. It authorizes nothing.
        self._originator = originator
        self._declaration: provenance.Declaration | None = None

    @property
    def segments(self) -> list[str]:
        """The table's name in the request."""
        return list(self._resolved.segments)

    @property
    def namespace(self) -> LanceNamespace:
        """The connection the name was resolved through. A call made on it directly is not checked."""
        return self._ns

    @property
    def resolved(self) -> ResolvedTable:
        """The reading the caller was authorized on."""
        return self._resolved

    @property
    def judge(self) -> BaseJudge:
        """What judges the bases a ref of this table declares."""
        return self._judge

    @property
    def location(self) -> str:
        """The location the name resolved to.

        Raises:
            TableNotFoundError: The name names no table.
            NamespaceNotFoundError: The table's namespace does not exist.
        """
        if self._resolved.location is None:
            missing = NamespaceNotFoundError if self._resolved.namespace_absent else TableNotFoundError
            raise missing(f"table not found: {fga_ids.canonical_object_id(self.segments)}")
        return self._resolved.location

    def require_held(self) -> None:
        """Refuse unless the location's row is unchanged and not in the trash. Blocking.

        Raises:
            TableNotFoundError: The name names no table.
            TableChangedError: The row changed, or its table was dropped.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        self.require_held_as(self._database.read_blocking(partial(rows.at_path, location=self.location)))

    def require_held_as(self, now: TableRow | None) -> None:
        """`require_held` for a caller inside a transaction, which passes the row it read there as `now`.

        Reading the row here would take a second connection while the transaction holds the first.

        Raises:
            TableNotFoundError: The name names no table.
            TableChangedError: The row changed, or its table was dropped.
        """
        location = self.location
        if not _same_table(now, self._resolved.claim) or (now is not None and now.dropped):
            self._refuse(location)

    def require_named(self) -> None:
        """Refuse unless the name still resolves to the same location and the row is unchanged. Blocking.

        Raises:
            TableNotFoundError: The name names no table.
            TableChangedError: The name resolves elsewhere or to nothing now, or the row changed.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        self._named_now()

    def _named_now(self) -> TableRow | None:
        """`require_named`, answering the row it read."""
        now = resolve(self._ns, self._database, self.segments)
        if now.location != self.location or not _same_table(now.claim, self._resolved.claim):
            self._refuse(now.location)
        return now.claim

    def require_described_at(self, location: str | None) -> None:
        """`require_named` for a door that has just described the name itself and found it at `location`. Blocking.

        Raises:
            TableNotFoundError: The name names no table.
            TableChangedError: `location` is not the door's, or the row changed.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        if location != self.location:
            self._refuse(location)
        self.require_held()

    def _refuse(self, now: str | None) -> None:
        log.warning("door_table_changed", extra={"table": self.segments, "location": self.location, "resolves_to": now})
        raise TableChangedError(f"table {fga_ids.canonical_object_id(self.segments)} changed while this request was being served; describe it and retry")

    def read_natively(self, method: str, *args: object, via: LanceNamespace | None = None) -> Any:  # noqa: ANN401 — the backend's own answer, as `native.call` types it
        """Call a read of the backend that takes the table's name, through `via` or the door's own connection.

        The name may lead to another table by the time the backend reads it, so the answer or the error is passed on only
        after the name is found unchanged.

        Raises:
            TableChangedError: The table changed since it was resolved.
        """
        return _checked(lambda: native.call(via if via is not None else self._ns, method, *args), self.require_named)

    def write_natively(self, method: str, *args: object, via: LanceNamespace | None = None) -> Any:  # noqa: ANN401 — the backend's own answer, as `native.call` types it
        """Call a write of the backend that takes the table's name, through `via` or the door's own connection.

        The name is checked right before the call. A drop and a create that land between the check and the backend's own
        lookup would send the write to the new table, so use this only for a write Lance offers through the namespace alone,
        and `open` for any other. A version is made final with `finalize_version`.

        Raises:
            TableChangedError: The table changed since it was resolved.
        """
        self.require_named()
        return native.call(via if via is not None else self._ns, method, *args)

    def _finalize(self, request: CreateTableVersionRequest) -> Any:  # noqa: ANN401 — the backend's own answer, as `native.call` types it
        """Make the version final, after checking the name and taking over a create that the row still owes.

        The request that declared the table drops the name again if it fails (`withdraw`), and this version would be lost
        with it after its writer was told it landed. Once the create is taken over, that request can no longer withdraw it.

        The step is cleared even when the call fails, since the declared table stands either way.

        Raises:
            CommitOutcomeUnknownError: The store stopped answering once the version may have been written.
            TableChangedError: The table changed since it was resolved, or its create is being withdrawn.
        """
        now = self._named_now()
        if now is None or now.owed_step != "create":
            return _written_final(self._ns, request)
        taken = _taken_over(self._database, now.uuid)
        if taken is None:
            self._refuse(self.location)
        try:
            return _written_final(self._ns, request)
        finally:
            settle_the_create(self._database, taken)

    def finalize_version(self, request: CreateTableVersionRequest) -> Any:  # noqa: ANN401 — the backend's own answer, as `native.call` types it
        """Make a version the catalog itself staged final, unless it already exists. Call `wait_for_turn` first.

        Raises:
            ConcurrentModificationError: Another writer took the version first.
            TableChangedError: The table changed since it was resolved.
        """
        return self._finalize(request)

    def finalize_staged_version(self, request: CreateTableVersionRequest, *, writer: commit_turns.Writer | None, kept: bool) -> Any:  # noqa: ANN401 — the backend's own answer, as `native.call` types it
        """Make a version a client staged final, unless it already exists. Call `wait_for_doors_turn_in_loop` first.

        A writer that loses the race is given the ref's next commit turn, so that its retry goes before the catalog's own
        writers. The retry gives the turn back here. A turn that is never given back ends with its hold.

        Args:
            request: The version to finalize.
            writer: The client's writer. `None` for a commit pylance does not retry, a `Merge`, which gets no turn.
            kept: Whether the ref's row still holds the turn `writer` was given before, as the wait answered.

        Raises:
            ConcurrentModificationError: Another writer took the version first.
            TableChangedError: The table changed since it was resolved.
            UnidentifiedTableError: No row holds the table's location.
        """
        ref = recorded_branch(request.branch)
        token = writer.token if writer is not None else None
        handed = False
        try:
            return self._finalize(request)
        except TableChangedError:
            raise
        except ConcurrentModificationError:
            handed = self.hand_turn(ref, writer)
            raise
        finally:
            if kept and not handed and token is not None:
                self._turns().release(ref, token)

    def hand_turn(self, ref: str | None, writer: commit_turns.Writer | None) -> bool:
        """Give the next commit turn of `ref` to a client's writer that has just lost a race.

        It never raises, because the caller is about to answer the writer's own 409. `False` when `writer` is `None` or the
        turn could not be given, and the retry then races as any other commit.
        """
        if writer is None:
            return False
        try:
            self._turns().hand(ref, writer)
        except Exception as exc:  # noqa: BLE001 — the writer's 409 is the answer
            log.warning("commit_turn_not_handed", extra={"table": self.segments, "ref": ref, "error": f"{type(exc).__name__}: {exc}"[:300]})
            return False
        return True

    def wait_for_turn(self, ref: str | None, *, mine: str | None = None) -> None:
        """Wait until no other commit holds the commit turn of `ref`. Blocking.

        Call it right before every attempt to commit, whether Lance commits or `finalize_version` does. `mine` is the token
        of a turn the caller holds itself. Only a limited number of threads may wait at once.

        Raises:
            TurnWaitRefusedError: Too many threads are waiting already.
            UnidentifiedTableError: No row holds the table's location.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        try:
            self._turns().wait(ref, mine=mine)
        except commit_turns.CommitTurnBusyError as exc:
            raise TurnWaitRefusedError(f"commit refused: {exc}; retry it") from exc

    async def wait_for_turn_in_loop(self, ref: str | None, *, mine: str | None = None) -> bool:
        """`wait_for_turn` on the event loop. Await it before entering the thread pool.

        Writers that wait in threads take the threads that reads of other tables need.

        Returns:
            Whether the ref's row holds a turn for the token `mine` once the wait ends.

        Raises:
            UnidentifiedTableError: No row holds the table's location.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        return await self._turns().wait_in_loop(ref, mine=mine)

    async def wait_for_doors_turn_in_loop(self, ref: str | None, *, mine: str | None = None) -> bool:
        """`wait_for_turn_in_loop` for a client's writer, which does not wait for a turn given to another client's writer.

        Raises:
            UnidentifiedTableError: No row holds the table's location.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        return await self._turns().wait_doors_in_loop(ref, mine=mine)

    @contextmanager
    def commit_turn(self, ref: str | None) -> Generator[str]:
        """Hold the commit turn of `ref` while the block runs, and hand the block its token.

        Other commits to the ref wait until the block ends, or until the turn has been held for `commit_turns.HOLD`.

        Raises:
            CommitTurnBusyError: Another commit still held the turn after the wait, or the table's row is gone. The block
                did not run.
            UnidentifiedTableError: No row holds the table's location.
            ServiceUnavailableError: The catalog's database did not answer when the turn was taken.
        """
        with self._turns().held(ref) as token:
            yield token

    def _turns(self) -> commit_turns.TableTurns:
        return commit_turns.TableTurns(database=self._database, table_uuid=self._resolved.require_uuid())

    def open(self, so: StorageOptions, *, version: int | None = None, branch: str | None = None) -> lance.LanceDataset:
        """Open a ref of the table, and judge the bases it declares. Blocking.

        Raises:
            TableNotFoundError: The name names no table.
            TableChangedError: The table changed since it was resolved.
            InvalidTableStateError: The ref declares a base the catalog did not allow.
        """
        return self._opened(partial(open_resolved_dataset, judge=self._judge), so, version=version, branch=branch)

    def open_unchecked(self, so: StorageOptions, *, version: int | None = None, branch: str | None = None) -> lance.LanceDataset:
        """`open` without judging the bases, for a door that reads no row through the handle.

        Raises:
            TableNotFoundError: The name names no table.
            TableChangedError: The table changed since it was resolved.
        """
        return self._opened(open_resolved_dataset_unchecked, so, version=version, branch=branch)

    def open_within_a_transaction(self, so: StorageOptions, *, now: TableRow | None, branch: str | None = None) -> lance.LanceDataset:
        """`open_unchecked` for a caller inside a transaction, which passes the row it read there as `now`.

        `branch` must come from the table's branch listing. The check for a hidden branch is left out here, because it would
        take a second connection while the transaction holds the first.

        Raises:
            TableNotFoundError: The name names no table.
            TableChangedError: The table changed since it was resolved.
        """
        return _checked(
            lambda: open_resolved_dataset_unchecked(self.location, so, self.segments, version=None, branch=branch), partial(self.require_held_as, now)
        )

    def _opened(
        self,
        opener: _Open,
        so: StorageOptions,
        *,
        version: int | None,
        branch: str | None,
    ) -> lance.LanceDataset:
        # A row that is unchanged after the open proves that the handle is of the table the caller was authorized for.
        return _checked(lambda: opener(self.location, so, self.segments, version=version, branch=branch), self.require_held)

    @property
    def database(self) -> Database:
        """The catalog's database."""
        return self._database

    def hidden_branches(self) -> list[HiddenBranch]:
        """The table's branches that a recoverable delete keeps a row for, by name, even while a step is owed. Blocking.

        Raises:
            UnidentifiedTableError: No row holds the table's location.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        return self._database.read_blocking(partial(hidden_branch_rows.of_table, table_uuid=self._resolved.require_uuid()))

    @contextmanager
    def history_held(self, work: history_holds.HistoryWork) -> Generator[None]:
        """Hold the table's history for `work` while the block runs.

        No version is reclaimed while a tag or a branch is written, and no ref is written while versions are reclaimed.
        When it raises one of the errors below, the block did not run.

        Raises:
            ConcurrentModificationError: Work that may not run beside `work` holds the history.
            TableChangedError: The table ended while the request was served.
            ServiceUnavailableError: The catalog's database did not answer when the hold was taken.
            UnidentifiedTableError: No row holds the table's location.
        """
        history = history_holds.TableHistory(database=self._database, table_uuid=self._resolved.require_uuid())
        try:
            with history.held(work):
                yield
        except history_holds.HistoryEndedError as exc:
            raise TableChangedError(
                f"table {fga_ids.canonical_object_id(self.segments)} ended while this request was being served; describe it and retry"
            ) from exc
        except history_holds.HistoryFencedError as exc:
            log.info("table_history_fenced", extra={"table": self.segments, "work": work, "reason": str(exc)})
            raise ConcurrentModificationError(f"table {fga_ids.canonical_object_id(self.segments)}: {exc}") from exc

    def record_committed_files(self, committed: committed_files.CommittedFiles) -> None:
        """Record the files a commit adds. Call it before the version is final: maintenance's sweep finds the files here.

        The commit must not be made when this raises.

        Raises:
            UnidentifiedTableError: No row holds the table's location.
            TableChangedError: The table ended while the request was served.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        table_uuid = self._resolved.require_uuid()
        if not self._database.file_blocking(partial(committed_files.record, table_uuid=table_uuid, committed=committed)):
            raise TableChangedError(f"table {fga_ids.canonical_object_id(self.segments)} ended while this request was being served; describe it and retry")

    def contract(self) -> contracts.Contract | None:
        """The table's data contract as it is now, or `None`. Blocking. On the event loop use `read_governance`.

        Read it when a commit is judged, so that a contract set before then binds the commit.

        Raises:
            TableNotFoundError: The name names no table.
            UnidentifiedTableError: No row holds the table's location.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        record = self._database.read_blocking(partial(read_governance, table_uuid=self._resolved.require_uuid())).contract
        return record.contract() if record is not None else None

    async def read_governance(self) -> TableGovernance:
        """What governs the table now, read in a transaction of its own.

        Raises:
            TableNotFoundError: The name names no table.
            UnidentifiedTableError: No row holds the table's location.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        table_uuid = self._resolved.require_uuid()
        async with self._database.reading() as session:
            return await read_governance(session, table_uuid)

    def forget_committed_files(self, transaction_uuid: str) -> None:
        """Delete the record of what a commit added, once the commit is known not to have landed. Blocking.

        Raises:
            UnidentifiedTableError: No row holds the table's location.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        table_uuid = self._resolved.require_uuid()
        self._database.file_blocking(partial(committed_files.forget, table_uuid=table_uuid, transaction_uuids=[transaction_uuid]))

    def declares(self, declaration: provenance.Declaration) -> None:
        """Set the inputs that `file_pending_commit` declares."""
        self._declaration = declaration

    def file_pending_commit(self) -> None:
        """Record that this door is about to commit to the table. Call it before the commit can land. Blocking.

        The commit must not be made when this raises. It may be repeated for another attempt. The inputs are declared first,
        so that an entry never exists without its declaration. A door built without a filer writes no entry.

        Raises:
            UnidentifiedTableError: No row holds the table's location.
            ServiceUnavailableError: The database or the store did not answer.
        """
        if self._declaration is not None and self._declaration.inputs:
            output = provenance.SeenTable(
                uuid=UUID(self._resolved.require_uuid()), name=fga_ids.canonical_object_id(self._resolved.segments), location=self.location
            )
            self._declaration.declare_from_thread(output)
        if self._file_commit is not None:
            self._file_commit(self._resolved.require_uuid(), location=self.location)

    def record_author(self, transaction_uuid: str, *, version: int, ref: str, author: str, manifest: str | None) -> bool:
        """Record the caller this door authenticated as the author of a commit. Blocking.

        When the commit's announcement is lost, the catalog signs the new one for this author only (ADR 0187).

        Args:
            transaction_uuid: The commit's transaction.
            version: The version it makes.
            ref: The ref it is on, as `commit_rows.ref_key` spells it.
            author: The authenticated caller.
            manifest: The version's manifest, or `None` when the record is made from a version that already landed.

        Returns:
            Whether this call created the record. `False` when an earlier attempt did.

        Raises:
            UnidentifiedTableError: No row holds the table's location.
            commit_rows.InvalidTransactionUuidError: The transaction names no canonical uuid.
            commit_rows.AuthorRecordedError: The transaction is recorded at the version for another commit.
            commit_rows.TableEndedError: The table ended while the request was served.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        return self._database.file_blocking(
            partial(
                commit_rows.record_author,
                table_uuid=self._resolved.require_uuid(),
                transaction_uuid=transaction_uuid,
                version=version,
                ref=ref,
                author=author,
                manifest=manifest,
                originator=self._originator,
            )
        )

    def forget_author(self, transaction_uuid: str, *, version: int) -> None:
        """Delete the author recorded for a commit, once the commit is known not to have landed. Blocking.

        Raises:
            UnidentifiedTableError: No row holds the table's location.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        table_uuid = self._resolved.require_uuid()
        self._database.file_blocking(partial(commit_rows.forget_authors, table_uuid=table_uuid, commits=[(transaction_uuid, version)]))


class CommitFiler(Protocol):
    """Records that a door is about to commit to a table."""

    def __call__(self, table_uuid: str, *, location: str) -> None: ...


def commit_filer(database: Database) -> CommitFiler:
    """The filer for a catalog that looks for lost announcements. It looks only at tables an entry names.

    A catalog that does not look builds its doors without a filer, since nothing would remove the entries. The filer raises
    `ServiceUnavailableError` when the database does not answer and `TableEndedError` when the table has ended. The commit
    must not be made then.
    """
    return partial(_file_commit, database)


def _file_commit(database: Database, table_uuid: str, *, location: str) -> None:
    database.file_blocking(partial(commit_rows.file_pending, table_uuid=table_uuid, location=location))


class TableChangedError(ConcurrentModificationError):
    """The table changed while the request was served.

    The catalog does not retry it, as it does a commit that lost a race. The caller describes the table and tries again.
    """


class TurnWaitRefusedError(ConcurrentModificationError):
    """Too many threads were waiting for a commit turn.

    The catalog does not retry it, as it does a commit that lost a race, so that the request's thread is free at once.
    """


def _same_table(now: TableRow | None, read: TableRow | None) -> bool:
    """Whether the row is unchanged. No row then and no row now counts as unchanged."""
    if now is None or read is None:
        return now is read
    return now.uuid == read.uuid and now.revision == read.revision


def _checked[T](act: Callable[[], T], check: Callable[[], None]) -> T:
    """Run `act` and then `check`. When both raise, the error is `check`'s, which tells the caller the table changed."""
    try:
        answer = act()
    except Exception:
        check()
        raise
    check()
    return answer


def uuid_at(database: Database, location: str, segments: list[str]) -> str:
    """The uuid of the table at `location`. `segments` is its name, for the error. Blocking.

    Raises:
        UnidentifiedTableError: No row holds the location.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    held = database.read_blocking(partial(rows.at_path, location=location))
    if held is None:
        log.warning("table_uuid_unrecorded", extra={"table": segments, "location": location})
        raise UnidentifiedTableError(segments, location=location)
    return held.uuid


class TableRecord(BaseModel):
    """The location and uuid that a record kept for a table names it by."""

    location: str
    uuid: str


def names_now(database: Database, records: list[TableRecord]) -> list[str | None]:
    """The name each record's table has now. `None` when it is gone, in the trash, or not at the record's location. Blocking.

    A record must never be shown or authorized under the name it was made with. A new table may have that name, and its
    readers would see the old table's record.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    if not records:
        return []
    held = database.read_blocking(partial(rows.of_uuids, table_uuids=[record.uuid for record in records]))
    return [_named(held.get(record.uuid), record.location) for record in records]


def _named(row: TableRow | None, location: str) -> str | None:
    if row is None or row.dropped or row.path != rows.claimed_path(location):
        return None
    return row.name


def current_name(database: Database, location: str, uuid: str) -> str | None:
    """`names_now` for one record. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return names_now(database, [TableRecord(location=location, uuid=uuid)])[0]


class Marked(BaseModel):
    """A step that a request owes on a table's row: the row after the mark, the step, and the request's token."""

    model_config = ConfigDict(frozen=True)

    row: TableRow
    step: table_rows.ClaimingStep | table_rows.NameStep
    by: str
    #: The step was taken over from the request that declared the table, so this request must not drop the table's name.
    takes_over: bool = False

    @property
    def path(self) -> str:
        """The decoded path that records of the location are keyed by. Do not open a store with it."""
        return self.row.path


def mark(
    database: Database,
    table: ResolvedTable,
    *,
    step: table_rows.NameStep,
    verb: str,
    force: bool,
    detail: dict[str, Any] | None = None,
    then: Callable[[AsyncSession, str], Awaitable[object]] | None = None,
) -> Marked:
    """Mark the table's row with a step this request owes. Call it before the first change to `__manifest`. Blocking.

    When the request stops half-way, the catalog finds the step on the row and settles it. A refused mark leaves nothing.

    Args:
        database: The catalog's database.
        table: The table as it was resolved.
        step: The step the request owes.
        verb: What the request does, for the error's text.
        force: Whether the caller overrides the table's protection.
        detail: What the catalog needs to settle the step.
        then: Called with the request's token after the mark lands, to write more in the same transaction.

    Raises:
        TableNotFoundError: The name names no table.
        ProtectedTableError: The table is protected and `force` is not set.
        ConcurrentModificationError: The row changed since it was read, or owes another step.
        UnidentifiedTableError: No row holds the table's location.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    holder = fga_ids.canonical_object_id(table.segments)
    if table.location is None:
        raise TableNotFoundError(f"table not found: {holder}")
    read = table.require_row()
    by = uuid4().hex

    async def marking(session: AsyncSession) -> rows.TableRow | None:
        marked = await table_rows.mark(session, read, step=step, by=by, force=force, detail=detail)
        if marked is None:
            require_not_protected(protected=await table_rows.only_protected(session, read), kind="table", obj_id=holder, force=force)
        elif then is not None:
            await then(session, by)
        return marked

    marked = database.write_blocking(marking)
    if marked is None:
        log.warning("door_refused_changed_table", extra={"table": holder, "verb": verb})
        raise ConcurrentModificationError(f"cannot {verb} {holder}: it changed while this request was being served; describe it and retry")
    return Marked(row=marked, step=step, by=by)


def settle(database: Database, marked: Marked, *, name: str | None = None) -> bool:
    """Clear the owed step, and give the row the name `name` if there is one. `False` when the request owed it no more. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.write_blocking(partial(table_rows.settle, table_uuid=marked.row.uuid, step=marked.step, by=marked.by, name=name))


def settle_the_create(database: Database, owed: Marked | None) -> None:
    """Clear the owed create, if there is one. It logs a failure and does not raise. Blocking.

    The catalog clears a create that is left owed while the name still resolves to the table.
    """
    if owed is None:
        return
    try:
        settled = settle(database, owed)
    except Exception as exc:  # noqa: BLE001 — what the door did stands, and its answer is what the caller is told
        log.warning("create_left_owed", extra={"table": owed.row.name, "error": str(exc)[:300]})
        return
    if not settled:
        log.warning("create_settled_by_another", extra={"table": owed.row.name})


def record(database: Database, marked: Marked, detail: dict[str, Any]) -> bool:
    """Record what the catalog needs to settle the owed step. `False` when the request owed it no more. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.write_blocking(partial(table_rows.record, table_uuid=marked.row.uuid, step=marked.step, by=marked.by, detail=detail))


def end(database: Database, marked: Marked) -> bool:
    """End the row, and with it the claims on its data directories. `False` when the request owed the step no more. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.write_blocking(partial(table_rows.end, table_uuid=marked.row.uuid, step=marked.step, by=marked.by))


def withdraw(database: Database, marked: Marked) -> bool:
    """Mark the owed create as withdrawn. `False` when the request owed it no more. Blocking.

    Neither a repeated create nor the catalog then keeps the declared table while this request drops its name.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.write_blocking(partial(table_rows.withdraw, table_uuid=marked.row.uuid, by=marked.by))


def leave_to_the_catalog(database: Database, marked: Marked) -> None:
    """Hand the owed step to the catalog at once. The request must not act on it afterwards. Blocking.

    It logs a failure and does not raise. The catalog then takes the step over when its lease ends.
    """
    try:
        database.write_blocking(partial(table_rows.hand_over, table_uuid=marked.row.uuid, step=marked.step, by=marked.by))
    except LanceNamespaceError as exc:
        log.error("table_step_not_handed_over", extra={"table": marked.row.name, "step": marked.step, "error": str(exc)[:300]})


def put_back(ns: LanceNamespace, database: Database, marked: Marked, *, undo: Callable[[Database, Marked], bool] = settle) -> None:
    """Undo the mark of a door whose change to `__manifest` failed. It logs a failure and does not raise. Blocking.

    If the name still resolves to the row's location, nothing was changed and `undo` runs. Otherwise the change may have
    landed, and the step is left to the catalog.

    Args:
        ns: The namespace the change was made in.
        database: The catalog's database.
        marked: The mark to undo.
        undo: Pass `end` for a row that `hold_unidentified` made. The default clears the step and keeps the row.
    """
    if resolves_at(ns, marked.row.segments, marked.path):
        try:
            undo(database, marked)
        except LanceNamespaceError as exc:
            log.error("table_step_not_put_back", extra={"table": marked.row.name, "step": marked.step, "error": str(exc)[:300]})
        return
    leave_to_the_catalog(database, marked)


def resolves_at(ns: LanceNamespace, segments: list[str], path: str) -> bool | None:
    """Whether the name leads to the table at `path`, a row's claimed path. `None` when the backend did not answer. Blocking."""
    try:
        now = native.call(ns, "describe_table", DescribeTableRequest(id=segments)).location
    except TableNotFoundError, NamespaceNotFoundError:
        return False
    except LanceNamespaceError as exc:
        log.warning("table_name_unresolved", extra={"table": CATALOG_DELIMITER.join(segments), "error": str(exc)[:300]})
        return None
    return now is not None and rows.claimed_path(now) == path


def still_listed(resolved: ResolvedTable, *, listed_uuid: str) -> bool:
    """Whether a table that a cascade listed still has its name.

    `False` when the name names no table now. The table was dropped, or renamed and still has its grants, so the cascade
    must not end them.

    Raises:
        ConcurrentModificationError: Another table took the name since. The cascade has not checked that one.
    """
    if resolved.location is None:
        return False
    if resolved.uuid != listed_uuid:
        holder = fga_ids.canonical_object_id(resolved.segments)
        log.warning("cascade_refused_replaced_table", extra={"table": holder, "listed": listed_uuid, "found": resolved.uuid})
        raise ConcurrentModificationError(f"cannot remove {holder}: another table took its name while this request was being served; retry")
    return True


def claim(
    database: Database,
    location: str,
    *,
    table_uuid: str,
    table: str,
    laid_out: bool,
    step: table_rows.ClaimingStep,
    directories: Collection[str] = (),
    then: Callable[[AsyncSession], Awaitable[object]] | None = None,
) -> Marked:
    """Make a new table the only holder of a location, with a step this request owes. Blocking.

    A refused claim leaves nothing.

    Args:
        database: The catalog's database.
        location: The location to claim.
        table_uuid: The new table's uuid.
        table: The new table's name.
        laid_out: `True` for a create, `False` for a register of a location that was given.
        step: The step the request owes.
        directories: Data directories outside the location to claim too.
        then: Called after the row is written, to write more in the same transaction.

    Raises:
        LocationHeldError: Another table holds the location or one of `directories`, or a place containing or beneath one.
        ConcurrentModificationError: Another claim held an overlapping location past the wait.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    by = uuid4().hex

    async def claiming(session: AsyncSession) -> TableRow:
        row = await table_rows.claim(
            session, location=location, table_uuid=table_uuid, name=table, laid_out=laid_out, step=step, by=by, directories=directories
        )
        if then is not None:
            await then(session)
        return row

    return Marked(row=database.write_blocking(claiming), step=step, by=by)


def hold_unidentified(database: Database, table: ResolvedTable) -> Marked:
    """Make a row for a table that has none, with the deregister this request owes on it. Blocking.

    The row keeps the location, so another deregister or a register of it at the same time is refused, and the catalog can
    settle the deregister if the request stops. The door must end the row, also when it detached nothing.

    Raises:
        TableNotFoundError: The name names no table.
        ConcurrentModificationError: A row holds the location now, or another claim held an overlapping location past the
            wait.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    holder = fga_ids.canonical_object_id(table.segments)
    if table.location is None:
        raise TableNotFoundError(f"table not found: {holder}")
    by = uuid4().hex
    held = database.write_blocking(partial(table_rows.hold_unidentified, location=table.location, table_uuid=str(uuid4()), name=holder, by=by))
    if held is None:
        log.warning("door_refused_changed_table", extra={"table": holder, "verb": "deregister"})
        raise ConcurrentModificationError(f"cannot deregister {holder}: it changed while this request was being served; describe it and retry")
    return Marked(row=held, step="deregister", by=by)


def take_declared(database: Database, location: str, *, table: str) -> Marked:
    """Mark the row of a declared table with the first write, which this request owes. Blocking.

    Raises:
        UnidentifiedTableError: No row holds the location.
        ConcurrentModificationError: The table was dropped, or a change of its name is under way.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    held = database.read_blocking(partial(rows.at_path, location=location))
    if held is None:
        log.warning("table_uuid_unrecorded", extra={"table": table, "location": location})
        raise UnidentifiedTableError(table.split(CATALOG_DELIMITER), location=location)
    taken = _taken_over(database, held.uuid)
    if taken is None:
        log.warning("door_refused_changed_table", extra={"table": table, "verb": "create"})
        raise ConcurrentModificationError(f"cannot create {table}: it changed while this request was being served; describe it and retry")
    return taken


#: How the backend begins what it says once it may have sent the version to the store (pylance 15.0.0).
_MAY_BE_WRITTEN: Final = ("Internal error: Failed to create version ", "Internal error: Failed to stat created version ")


def _written_final(ns: LanceNamespace, request: CreateTableVersionRequest) -> Any:  # noqa: ANN401 — the backend's own answer, as `native.call` types it
    try:
        return native.call(ns, "create_table_version", request)
    except InternalError as exc:
        if str(exc).startswith(_MAY_BE_WRITTEN) and reads_as_store_outage(exc):
            raise CommitOutcomeUnknownError(f"the store did not confirm version {request.version}, which may be the table's now") from exc
        raise


def _taken_over(database: Database, table_uuid: str) -> Marked | None:
    by = uuid4().hex
    row = database.write_blocking(partial(table_rows.take_declared, table_uuid=table_uuid, by=by))
    return Marked(row=row, step="create", by=by, takes_over=True) if row is not None else None


def require_still_named(database: Database, declared: Marked) -> None:
    """Refuse the first version of a declared table that no longer has the name its create was given. Blocking.

    Call it right before the backend makes the version, which it does wherever the name leads then. A create that outlived
    its lease no longer keeps the table from being dropped, and its version would land in the next table of that name.

    The row alone decides: each door that takes a name away marks the row before it changes `__manifest`. Another create
    or a client may have taken this one over. The table is the same, so whichever puts its version first wins.

    Raises:
        TableChangedError: The table was dropped, renamed or ended, or one of these is under way.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    given = declared.row
    now = database.read_blocking(partial(rows.of_uuids, table_uuids=[given.uuid])).get(given.uuid)
    if now is None or now.dropped or now.name != given.name or now.owed_step not in {None, "create"}:
        log.warning("door_refused_changed_table", extra={"table": given.name, "verb": "create"})
        raise TableChangedError(f"table {given.name} changed while this create was being served; describe it and retry")


def add_directories(database: Database, marked: Marked, directories: Collection[str]) -> None:
    """Claim data directories for the marked table. Call it before the write that registers them. Blocking.

    Raises:
        LocationHeldError: Another table holds one of them, or a place containing or beneath one.
        ConcurrentModificationError: Another claim held an overlapping location past the wait.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    database.write_blocking(partial(table_rows.add_directories, table_uuid=marked.row.uuid, directories=directories))


def require_no_other_holder(database: Database, location: str, *, table: str, table_uuid: str | None) -> None:
    """Refuse to destroy the bytes at `location` when another table holds them. Blocking.

    The row says whose bytes they are, which `__manifest` cannot.

    Raises:
        InvalidTableStateError: Another table holds the location.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    held = database.read_blocking(partial(rows.at_path, location=location))
    if held is None or held.uuid == table_uuid:
        return
    log.warning("drop_refused_held_location", extra={"table": table, "location": held.path, "holder": held.name})
    raise InvalidTableStateError(f"cannot destroy table {table}: its location is held by another table")
