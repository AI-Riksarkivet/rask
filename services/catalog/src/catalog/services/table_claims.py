"""The table a door acts on, read from its row ([[LH-204]], ADR 0230 §1): the row is the table's claim on its location,
and its uuid the table's (ADR 0173 §2).

A door resolves its table once (ADR 0173 §7, [[LH-521]]): :func:`resolve` reads the table's location and the row that
holds it when the request reaches the door, and every door acts on that reading through :class:`DoorTable`
([[LH-530]]), which refuses an open once the row's revision moved. A change of the table's name is a step owed on its
row (:func:`mark`, :mod:`catalog.services.table_rows`): it lands only on the row as the resolution read it, so of two
such changes at once one is refused.
"""

import logging
from collections.abc import Awaitable, Callable, Collection, Generator
from contextlib import contextmanager
from functools import partial
from typing import Any, Protocol
from uuid import UUID, uuid4

import lance
from lance_namespace import (
    ConcurrentModificationError,
    CreateTableVersionRequest,
    DescribeTableRequest,
    DescribeTableResponse,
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
from catalog.services import commit_rows, contracts, hidden_branch_rows, provenance, table_rows
from catalog.services.hidden_branch_rows import HiddenBranch
from catalog.services.object_uuids import UnidentifiedTableError
from catalog.services.table_governance import TableGovernance, read_governance
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.process.own_threads import ThreadSet
from lakehouse.records import commit_turns, committed_files, history_holds
from lakehouse.records import table_rows as rows
from lakehouse.records.control_root import ControlRoot
from lakehouse.records.table_rows import TableRow
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


class ResolvedTable(BaseModel):
    """The table a request's name named when the request reached its door: the one the door acts on.

    The table's uuid is its row's (ADR 0173 §6). No location means the name named no table.
    """

    segments: list[str]
    location: str | None = None
    #: The row holding the location as the resolution read it, with its revision; ``None`` when no row holds it.
    claim: TableRow | None = None
    #: The name named no table because its namespace does not exist, as the backend answered (code 1, not 4).
    namespace_absent: bool = False
    #: The backend's answer to the plain DescribeTable the resolution made, which a describe door answering the same
    #: request answers from; ``None`` when the name named no table.
    described: DescribeTableResponse | None = None

    @property
    def uuid(self) -> str | None:
        """The table's uuid as its row held it when the request reached the door."""
        return self.claim.uuid if self.claim is not None else None

    def require_uuid(self) -> str:
        """The table's uuid, for a door that reads or writes a record kept for it (ADR 0173 §8).

        Raises:
            TableNotFoundError: The name named no table.
            UnidentifiedTableError: No row holds the table's location; the estate admin's deregister or a cascade of its namespace or warehouse ends it.
        """
        return self.require_row().uuid

    def require_row(self) -> TableRow:
        """The row holding the table's location.

        Raises:
            TableNotFoundError: The name named no table.
            UnidentifiedTableError: No row holds the table's location; the estate admin's deregister or a cascade of its namespace or warehouse ends it.
        """
        if self.location is None:
            raise TableNotFoundError(f"table not found: {self.segments}")
        if self.claim is None:
            log.warning("table_uuid_unrecorded", extra={"table": self.segments, "location": self.location})
            raise UnidentifiedTableError(self.segments, location=self.location)
        return self.claim


class TableClaims(ControlRoot):
    """Where a door reads its table's row, the catalog's database, beside the control root its other records live on."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # A pool is no pydantic type; what the caller was handed is what the rows are read through.
    database: SkipValidation[Database]


def control_root(settings: CatalogStore) -> ControlRoot:
    """The control root a table's commit turns and history fences live on, written with its credential."""
    return ControlRoot(control_root=settings.registry_root, storage_options=settings.storage_options())


def claims_of(settings: CatalogStore, database: Database) -> TableClaims:
    """:func:`control_root` with the database a table's row is read from."""
    return TableClaims(control_root=settings.registry_root, storage_options=settings.storage_options(), database=database)


def resolve(ns: LanceNamespace, database: Database, segments: list[str]) -> ResolvedTable:
    """Resolve the table ``segments`` names to its location and the row holding it, once. Blocking: asked from a thread.

    A declared table resolves too; whether it holds a version is ``table_objects.holds_a_version``'s to judge where a door
    asks, never the backend's verdict ([[LH-528]]). A name that names no table, in a namespace that exists or one that does
    not (the ``dir`` backend answers ``NamespaceNotFoundError`` for that, measured on pylance 13.0.0), resolves to no
    location rather than raising, so a door answers for that itself after the checks it makes first, an idempotent
    replay of a request that already ended the table among them.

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
    """The table a door acts on: what its name resolved to when the request reached the door (ADR 0173 §7, [[LH-530]]).

    The router authorized the uuid this resolution read, and the door acts at the location it read, never at the name:
    every handle it reads or commits through opens there. Each open asks first whether that is still the table authorized
    (:meth:`require_held`): the row holding the location is the one the resolution read, at its revision, and not in the
    trash. A drop, an undrop, a rename and a deregister each move the revision, and a table created or registered at the
    location since holds another uuid, so the door answers 409 and acts on no other table and on none in the trash.

    A call to the native backend takes the name and no location, so around one the door asks whether the name still
    resolves to the location under that row (:meth:`require_named`): after a read, discarding its answer when the name
    moved (:meth:`read_natively`), and right before a write (:meth:`write_natively`). Every checked open judges the
    bases the opened ref declares by the judge the door was built with (:meth:`open`).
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
    ) -> None:
        self._ns = ns
        self._claims = claims
        self._resolved = resolved
        self._judge = judge
        self._file_commit = file_commit
        self._database = database
        #: The inputs the door's commit declares, written just before each pending entry it files (ADR 0231).
        self._declaration: provenance.Declaration | None = None

    @property
    def segments(self) -> list[str]:
        """The name the door is addressed by."""
        return list(self._resolved.segments)

    @property
    def namespace(self) -> LanceNamespace:
        """The connection the name resolves through: for a native describe the door judges itself, and a readback after its commit."""
        return self._ns

    @property
    def resolved(self) -> ResolvedTable:
        """The resolution the router authorized."""
        return self._resolved

    @property
    def judge(self) -> BaseJudge:
        """What judges the bases a ref of this table declares: at every checked open, and at the read-back after a commit."""
        return self._judge

    @property
    def location(self) -> str:
        """The location the name resolved to.

        Raises:
            TableNotFoundError: The name named no table.
            NamespaceNotFoundError: The name named no table because its namespace does not exist.
        """
        if self._resolved.location is None:
            missing = NamespaceNotFoundError if self._resolved.namespace_absent else TableNotFoundError
            raise missing(f"table not found: {fga_ids.canonical_object_id(self.segments)}")
        return self._resolved.location

    def require_held(self) -> None:
        """Refuse the door's act unless the row holding the location is the one the resolution read, unchanged and not in
        the trash. Blocking: asked from a thread.

        Raises:
            TableNotFoundError: The name named no table.
            TableChangedError: The row changed since the resolution read it, or its table was dropped.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        self.require_held_as(self._database.read_blocking(partial(rows.at_path, location=self.location)))

    def require_held_as(self, now: TableRow | None) -> None:
        """:meth:`require_held` on ``now``, the caller's own reading of the row, made on the transaction it holds: a second
        read of the catalog's database would need a second connection inside that transaction.

        Raises:
            TableNotFoundError: The name named no table.
            TableChangedError: The row changed since the resolution read it, or its table was dropped.
        """
        location = self.location
        if not _same_table(now, self._resolved.claim) or (now is not None and now.dropped):
            self._refuse(location)

    def require_named(self) -> None:
        """Refuse the door's act unless the name still resolves to the location, under the row the resolution read.

        Raises:
            TableNotFoundError: The name named no table.
            TableChangedError: The name resolves elsewhere or to nothing now, or the row changed.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        now = resolve(self._ns, self._database, self.segments)
        if now.location != self.location or not _same_table(now.claim, self._resolved.claim):
            self._refuse(now.location)

    def require_described_at(self, location: str | None) -> None:
        """:meth:`require_named` for a door whose own native describe, made as it acted, found the name at ``location``.

        Raises:
            TableNotFoundError: The name named no table.
            TableChangedError: ``location`` is not the door's, or the row changed.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        if location != self.location:
            self._refuse(location)
        self.require_held()

    def _refuse(self, now: str | None) -> None:
        log.warning("door_table_changed", extra={"table": self.segments, "location": self.location, "resolves_to": now})
        raise TableChangedError(f"table {fga_ids.canonical_object_id(self.segments)} changed while this request was being served; describe it and retry")

    def read_natively(self, method: str, *args: object, via: LanceNamespace | None = None) -> Any:  # noqa: ANN401 — the backend's own answer, as `native.call` types it
        """``native.call`` of a read that names the table, through ``via`` (the door's own connection when ``None``), kept only
        while the name still resolves to the door's location (:meth:`require_named`).

        The read may have reached whatever table the name names by then, so its answer, or its failure, is the door's
        only once the name is found still resolving there after it.

        Raises:
            TableChangedError: The table changed since the request's resolution.
        """
        return _checked(lambda: native.call(via if via is not None else self._ns, method, *args), self.require_named)

    def write_natively(self, method: str, *args: object, via: LanceNamespace | None = None) -> Any:  # noqa: ANN401 — the backend's own answer, as `native.call` types it
        """``native.call`` of a write that names the table, through ``via`` (the door's own connection when ``None``), made
        once the name is found still resolving to the door's location (:meth:`require_named`).

        For a write Lance serves only through the namespace: the version finalize (the backend's put-if-not-exists) and a
        backfill. The write takes no location, so a
        drop and a create landing between this check and the backend's own resolution of the name, one describe later,
        would reach the table created; a write Lance serves on a handle is made through :meth:`open` instead.

        Raises:
            TableChangedError: The table changed since the request's resolution.
        """
        self.require_named()
        return native.call(via if via is not None else self._ns, method, *args)

    def finalize_version(self, request: CreateTableVersionRequest, *, turn: str | None = None) -> Any:  # noqa: ANN401 — the backend's own answer, as `native.call` types it
        """Finalize a catalog door's version through the backend's put-if-not-exists (:meth:`write_natively`), once no commit
        but the one holding ``turn`` holds the commit turn of the ref it names ([[LH-259]],
        :mod:`lakehouse.records.commit_turns`).

        Raises:
            ConcurrentModificationError: Another writer took the version first.
            TableChangedError: The table changed since the request's resolution.
            TurnWaitRefusedError: Every seat a thread waits in was taken.
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
        """
        self.wait_for_turn(recorded_branch(request.branch), mine=turn)
        return self.write_natively("create_table_version", request)

    def finalize_staged_version(self, request: CreateTableVersionRequest, *, writer: commit_turns.Writer | None, kept: bool) -> Any:  # noqa: ANN401 — the backend's own answer, as `native.call` types it
        """Finalize a stock writer's staged version through the backend's put-if-not-exists (:meth:`write_natively`), once
        its door waited out a door's commit turn in the event loop (:meth:`wait_for_turn_in_loop`), which answered whether
        the record ``kept`` the turn ``writer`` was handed when it lost a race before ([[LH-259]]).

        A writer that loses the race is handed the ref's next turn (:meth:`hand_turn`), so its retry, staged again under the
        same transaction, finalizes before the catalog's own writers of the ref. A retry that reaches its finalize releases
        it; one refused before its finalize, or a writer that never retries, leaves it to lapse at its hold. ``None``, a
        ``Merge``, which pylance never stages again, holds no turn and is handed none.

        Raises:
            ConcurrentModificationError: Another writer took the version first.
            TableChangedError: The table changed since the request's resolution.
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
        """
        ref = recorded_branch(request.branch)
        token = writer.token if writer is not None else None
        handed = False
        try:
            return self.write_natively("create_table_version", request)
        except TableChangedError:
            raise
        except ConcurrentModificationError:
            handed = self.hand_turn(ref, writer)
            raise
        finally:
            if kept and not handed and token is not None:
                self._turns().release(token)

    def hand_turn(self, ref: str | None, writer: commit_turns.Writer | None) -> bool:
        """Hand ``ref``'s next turn to the stock writer whose commit just lost its race, unless another commit holds the turn
        now or ``writer`` let a handed turn lapse unused within the cooldown; whether it was handed. Never raises: the writer's
        409 is the answer, and a turn not handed leaves its retry an ordinary race.

        A commit whose staged version another writer took is the loser, whether its finalize lost or ``version/create``
        found the version taken before judging it; a version/create naming a version beyond the next is refused before.
        """
        if writer is None:
            return False
        try:
            self._turns().hand(ref, writer)
        except Exception as exc:  # noqa: BLE001 — see the docstring
            log.warning("commit_turn_not_handed", extra={"table": self.segments, "ref": ref, "error": f"{type(exc).__name__}: {exc}"[:300]})
            return False
        return True

    def wait_for_turn(self, ref: str | None, *, mine: str | None = None) -> None:
        """Return once no commit but the one holding ``mine`` holds ``ref``'s commit turn: a write Lance commits itself asks
        this right before it, and every finalize of a door's commit does (:meth:`finalize_version`). The calling thread
        sleeps while it waits, in one of a bounded number of seats.

        Raises:
            TurnWaitRefusedError: Every seat a thread waits in was taken ([[LH-259]]).
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
        """
        try:
            self._turns().wait(ref, mine=mine)
        except commit_turns.CommitTurnBusyError as exc:
            raise TurnWaitRefusedError(f"commit refused: {exc}; retry it") from exc

    async def wait_for_turn_in_loop(self, ref: str | None, *, reads: ThreadSet, mine: str | None = None) -> bool:
        """:meth:`wait_for_turn` from the event loop, holding no request thread while it waits, so a door awaits it before
        it enters the thread pool ([[LH-259]]; measured 2026-10-31: 50 writers waiting in threads made a describe of another
        table wait 26.8 s); then whether the record keeps a turn under ``mine``, read from the store
        (:meth:`commit_turns.TableTurns.keeps`). The record is read on ``reads``, the turn reads' own threads, which the
        catalog's start builds and ends.

        Raises:
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
        """
        return await self._turns().wait_in_loop(ref, reads=reads, mine=mine)

    async def wait_for_doors_turn_in_loop(self, ref: str | None, *, reads: ThreadSet, mine: str | None = None) -> bool:
        """:meth:`wait_for_turn_in_loop`, waiting out only a catalog door's turn, never one handed to a stock writer, which a
        stock writer's peers race.

        Raises:
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
        """
        return await self._turns().wait_doors_in_loop(ref, reads=reads, mine=mine)

    @contextmanager
    def commit_turn(self, ref: str | None) -> Generator[str]:
        """``ref``'s commit turn held while the block runs, its token handed to the block: every other finalize of the ref
        waits until the block ends, or the turn lapses (:data:`lakehouse.records.commit_turns.HOLD`).

        Raises:
            CommitTurnBusyError: Every round of the take lost to another writer of the turn's record; the block did not run.
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
        """
        with self._turns().held(ref) as token:
            yield token

    def _turns(self) -> commit_turns.TableTurns:
        return commit_turns.TableTurns(
            control_root=self._claims.control_root, storage_options=self._claims.storage_options, table_uuid=self._resolved.require_uuid()
        )

    def open(self, so: StorageOptions, *, version: int | None = None, branch: str | None = None) -> lance.LanceDataset:
        """The checked open of the ref named at the location (``namespace.open_resolved_dataset``), once it still holds the table (:meth:`require_held`).

        Raises:
            TableNotFoundError: The name named no table.
            TableChangedError: The table changed since the request's resolution.
            InvalidTableStateError: The opened ref declares a base the catalog did not sanction.
        """
        return self._opened(partial(open_resolved_dataset, judge=self._judge), so, version=version, branch=branch)

    def open_unchecked(self, so: StorageOptions, *, version: int | None = None, branch: str | None = None) -> lance.LanceDataset:
        """:meth:`open` without the base judge, for a door that reads no row through the handle.

        Raises:
            TableNotFoundError: The name named no table.
            TableChangedError: The table changed since the request's resolution.
        """
        return self._opened(open_resolved_dataset_unchecked, so, version=version, branch=branch)

    def open_within_a_transaction(self, so: StorageOptions, *, now: TableRow | None, branch: str | None = None) -> lance.LanceDataset:
        """:meth:`open_unchecked` for a door holding a transaction on the catalog's database, which read on it the row
        holding the location (``now``, :meth:`require_held_as`). ``branch`` is one the table's branch listing named, which
        names no branch a recoverable delete hid, so whether it is hidden is not asked: that is a read of the database,
        which would need a second connection inside the caller's transaction.

        Raises:
            TableNotFoundError: The name named no table.
            TableChangedError: The table changed since the request's resolution.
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
        # Asked after the open: a row unchanged since the resolution means no other table took the location in
        # between, so the handle holds the manifest of the table the router authorized. Asked when the open fails too,
        # since a table destroyed since its resolution fails the open first, and the change is what the caller needs.
        # A branch a recoverable delete hid has no reference file, and Lance refuses its checkout "Ref not found"
        # (measured on pylance 15.0.0), which the open answers as the missing branch it lists as.
        return _checked(lambda: opener(self.location, so, self.segments, version=version, branch=branch), self.require_held)

    @property
    def database(self) -> Database:
        """The catalog's database the door reads and writes its table's rows through."""
        return self._database

    def hidden_branches(self) -> list[HiddenBranch]:
        """Every branch of the table a recoverable delete keeps a row for, by name, whatever step it owes.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
        """
        return self._database.read_blocking(partial(hidden_branch_rows.of_table, table_uuid=self._resolved.require_uuid()))

    @contextmanager
    def history_held(self, work: history_holds.HistoryWork) -> Generator[None]:
        """The table's history held for ``work`` while the block runs: no reclaim deletes a version while a tag or branch
        is written, and no ref is written while a reclaim runs ([[LH-308]], :mod:`lakehouse.records.history_holds`).

        Raises:
            ConcurrentModificationError: Work that excludes ``work`` holds the history (another kind, or another branch
                create); the block did not run.
            TableChangedError: The table's row is gone: it ended while the request was served; the block did not run.
            ServiceUnavailableError: The catalog's database did not answer the take; the block did not run.
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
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
        """Record what a commit about to land adds to the table, in the catalog's database, before the version is final:
        maintenance's sweep reads each file again from then on ([[LH-419]]).

        Raises:
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
            TableChangedError: The table's row is gone: it ended while the request was served.
            ServiceUnavailableError: The catalog's database did not answer, and the commit is not made.
        """
        table_uuid = self._resolved.require_uuid()
        if not self._database.file_blocking(partial(committed_files.record, table_uuid=table_uuid, committed=committed)):
            raise TableChangedError(f"table {fga_ids.canonical_object_id(self.segments)} ended while this request was being served; describe it and retry")

    def contract(self) -> contracts.Contract | None:
        """The data contract the table holds now (ADR 0212), read from the catalog's database as a commit judges the version
        it commits, so a contract set before then binds the commit; ``None`` for a table holding none. Blocking: asked from
        a thread, as a commit's judging runs (`Database.read_blocking`); on the event loop, :meth:`read_governance`.

        Raises:
            TableNotFoundError: The name named no table.
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        record = self._database.read_blocking(partial(read_governance, table_uuid=self._resolved.require_uuid())).contract
        return record.contract() if record is not None else None

    async def read_governance(self) -> TableGovernance:
        """What governs the table now (`catalog.services.table_governance`), read in a transaction of its own.

        Raises:
            TableNotFoundError: The name named no table.
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        table_uuid = self._resolved.require_uuid()
        async with self._database.reading() as session:
            return await read_governance(session, table_uuid)

    def forget_committed_files(self, transaction_uuid: str) -> None:
        """Delete the record of what the commit of ``transaction_uuid`` added, a commit that did not land ([[LH-564]]).

        Raises:
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
            ServiceUnavailableError: The catalog's database did not answer.
        """
        table_uuid = self._resolved.require_uuid()
        self._database.file_blocking(partial(committed_files.forget, table_uuid=table_uuid, transaction_uuids=[transaction_uuid]))

    def declares(self, declaration: provenance.Declaration) -> None:
        """Have every pending entry this door files declare ``declaration``'s inputs first (:meth:`file_pending_commit`)."""
        self._declaration = declaration

    def file_pending_commit(self) -> None:
        """File that this door is about to commit to the table, before a commit it announces can land, through the filer
        the door was built with (:func:`commit_filer`); nothing where it was built with none, as where no reconciler runs.
        The inputs the door's commit declares (:meth:`declares`) are declared immediately before, from the commit's thread,
        so a declaration is at least as old as its entry; an attempt filed again declares again under the same filing.

        Raises:
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
            ServiceUnavailableError: The database or the store did not answer, and the commit is not made.
        """
        if self._declaration is not None and self._declaration.inputs:
            output = provenance.SeenTable(
                uuid=UUID(self._resolved.require_uuid()), name=fga_ids.canonical_object_id(self._resolved.segments), location=self.location
            )
            self._declaration.declare_from_thread(output)
        if self._file_commit is not None:
            self._file_commit(self._resolved.require_uuid(), location=self.location)

    def record_author(self, transaction_uuid: str, *, version: int, ref: str, author: str, manifest: str | None) -> bool:
        """Record ``author``, the caller this door authenticated, as the maker of the commit of ``transaction_uuid`` at
        ``version`` of the ref ``ref`` (:func:`commit_rows.ref_key`), its manifest ``manifest`` (``None`` when the record
        is read off the landed version): the one author the reconciler signs a re-announcement of it for (ADR 0187).
        Whether this call created the record, rather than finding it a retry's.

        Raises:
            UnidentifiedTableError: The table's location carries no claim recording a uuid.
            commit_rows.InvalidTransactionUuidError: The transaction names no canonical uuid.
            commit_rows.AuthorRecordedError: The transaction is recorded at the version for another commit.
            commit_rows.TableEndedError: The table's row is gone: it ended while the request was served.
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
            )
        )

    def forget_author(self, transaction_uuid: str, *, version: int) -> None:
        """Delete the author recorded for the commit of ``transaction_uuid`` at ``version``, one that did not land.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
        """
        table_uuid = self._resolved.require_uuid()
        self._database.file_blocking(partial(commit_rows.forget_authors, table_uuid=table_uuid, commits=[(transaction_uuid, version)]))


class CommitFiler(Protocol):
    """What files that a door is about to commit to the table ``table_uuid``, claimed at ``location``."""

    def __call__(self, table_uuid: str, *, location: str) -> None: ...


def commit_filer(database: Database) -> CommitFiler:
    """What a door files a commit it is about to make with, in the catalog's ``database``
    (:func:`commit_rows.file_pending`, [[XC-204]]): the reconciler's tick looks for a lost announcement only on a table a
    filing names, so a commit is not made without one. A catalog that runs no reconciler builds its doors with no filer,
    since nothing would read the filings or remove them.

    The filer raises ``ServiceUnavailableError`` when the database does not answer, and ``TableEndedError`` (409 code 14)
    when the table ended meanwhile; either way the commit is not made.
    """
    return partial(_file_commit, database)


def _file_commit(database: Database, table_uuid: str, *, location: str) -> None:
    database.file_blocking(partial(commit_rows.file_pending, table_uuid=table_uuid, location=location))


class TableChangedError(ConcurrentModificationError):
    """The table a door resolved changed while the request was served (the spec's code 14).

    Apart from a commit's lost race, which its writer retries by planning again on the new version: a table that
    changed is retried by its caller, who describes it first.
    """


class TurnWaitRefusedError(ConcurrentModificationError):
    """A commit refused before it waited for its ref's commit turn, every seat a thread waits in being taken (the spec's
    code 14, [[LH-259]]). Apart from a lost race, its commit does not plan again: its caller retries, as a bulkhead's
    refused caller does, so a refused writer frees its request thread at once."""


def _same_table(now: TableRow | None, read: TableRow | None) -> bool:
    """Whether ``now`` is the row ``read`` was, unchanged: one uuid at one revision. Two absences are the same."""
    if now is None or read is None:
        return now is read
    return now.uuid == read.uuid and now.revision == read.revision


def _checked[T](act: Callable[[], T], check: Callable[[], None]) -> T:
    """``act()``, its answer or its failure the door's only once ``check`` passes after it."""
    try:
        answer = act()
    except Exception:
        check()
        raise
    check()
    return answer


def uuid_at(database: Database, location: str, segments: list[str]) -> str:
    """The uuid of the table whose row holds ``location``, for the table ``segments`` resolved to there. Blocking.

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
    """What a record kept for a table records of it: the location and the uuid."""

    location: str
    uuid: str


def names_now(database: Database, records: list[TableRecord]) -> list[str | None]:
    """The name each record's table holds now, ``None`` for a table that is gone, in the trash, or no longer at the
    record's location. One read of the database however many records. Blocking.

    A record kept for a table names the location and the uuid; a rename keeps both and changes the name its row holds, so
    a surface listing the record names the table as its callers address it now. A gone table's record names no table:
    authorised under the name it kept, it would be shown to whoever holds a table created at that name since, which
    inherits nothing of the old one (ADR 0173 §8).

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
    """:func:`names_now` for one record. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return names_now(database, [TableRecord(location=location, uuid=uuid)])[0]


class Marked(BaseModel):
    """A change of a table's name a door owes on its row: the row as the mark left it, and the request that owes it."""

    model_config = ConfigDict(frozen=True)

    row: TableRow
    step: table_rows.ClaimingStep | table_rows.NameStep
    by: str

    @property
    def path(self) -> str:
        """The path the row holds, which the change leaves as it is: the key every record of the location is filed under
        (:func:`lakehouse.lancekit.base_refs.decoded_path`), never a location a store is asked at."""
        return self.row.path


def mark(
    database: Database,
    table: ResolvedTable,
    *,
    step: table_rows.NameStep,
    verb: str,
    detail: dict[str, Any] | None = None,
    then: Callable[[AsyncSession, str], Awaitable[object]] | None = None,
) -> Marked:
    """Owe ``step`` on the row ``table`` resolved to, before the door's first ``__manifest`` call. Blocking.

    The mark lands only on the row as the resolution read it, at its revision and owed nothing: a rename, drop, undrop
    or deregister landed since moved the revision, and one under way owes its step, so of two such changes at once one
    is refused here, before either reaches ``__manifest``. ``then`` writes what the step owes beside the mark, in its
    transaction and under its token, only where the mark landed: a refused mark leaves nothing of it.

    Raises:
        TableNotFoundError: The name named no table.
        ConcurrentModificationError: The row changed since the resolution read it, or owes another change.
        UnidentifiedTableError: No row holds the table's location.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    holder = fga_ids.canonical_object_id(table.segments)
    if table.location is None:
        raise TableNotFoundError(f"table not found: {holder}")
    read = table.require_row()
    by = uuid4().hex

    async def marking(session: AsyncSession) -> rows.TableRow | None:
        marked = await table_rows.mark(session, read, step=step, by=by, detail=detail)
        if marked is not None and then is not None:
            await then(session, by)
        return marked

    marked = database.write_blocking(marking)
    if marked is None:
        log.warning("door_refused_changed_table", extra={"table": holder, "verb": verb})
        raise ConcurrentModificationError(f"cannot {verb} {holder}: it changed while this request was being served; describe it and retry")
    return Marked(row=marked, step=step, by=by)


def settle(database: Database, marked: Marked, *, name: str | None = None) -> bool:
    """Clear the step ``marked`` owes, the row held under ``name`` from now on where one is given; whether the request
    still owed it. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.write_blocking(partial(table_rows.settle, table_uuid=marked.row.uuid, step=marked.step, by=marked.by, name=name))


def record(database: Database, marked: Marked, detail: dict[str, Any]) -> bool:
    """Record ``detail`` beside the step ``marked`` owes, for the catalog to settle the step by; whether the request still
    owed it. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.write_blocking(partial(table_rows.record, table_uuid=marked.row.uuid, step=marked.step, by=marked.by, detail=detail))


def end(database: Database, marked: Marked) -> bool:
    """End the row ``marked`` owes its step on, and with it its data directories' claims; whether the request still owed
    the step. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.write_blocking(partial(table_rows.end, table_uuid=marked.row.uuid, step=marked.step, by=marked.by))


def withdraw(database: Database, marked: Marked) -> bool:
    """Mark the create ``marked`` owes as withdrawn, so neither a retried create nor the catalog keeps the declared table
    while its request drops the name; whether the request still owed it. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    return database.write_blocking(partial(table_rows.withdraw, table_uuid=marked.row.uuid, by=marked.by))


def leave_to_the_catalog(database: Database, marked: Marked) -> None:
    """Hand the step ``marked`` owes to the catalog at once, a request that fails after its mark acting no further on it.
    Logged, never raised: where the database does not answer, the step's lease hands it over."""
    try:
        database.write_blocking(partial(table_rows.hand_over, table_uuid=marked.row.uuid, step=marked.step, by=marked.by))
    except LanceNamespaceError as exc:
        log.error("table_step_not_handed_over", extra={"table": marked.row.name, "step": marked.step, "error": str(exc)[:300]})


def put_back(ns: LanceNamespace, database: Database, marked: Marked, *, undo: Callable[[Database, Marked], bool] = settle) -> None:
    """Undo the mark of a door whose ``__manifest`` call failed. Blocking. Logged, never raised.

    Where the name still resolves to the row's location the call changed nothing, and the mark is undone by ``undo``:
    the step cleared so the table stands as it was, or, for a row made for the step (:func:`hold_unidentified`), the row
    ended. Otherwise the call may have landed before its answer was lost, and the step is the catalog's to settle on what
    ``__manifest`` shows (`catalog.api.owed_steps`).
    """
    if resolves_at(ns, marked.row.segments, marked.path):
        try:
            undo(database, marked)
        except LanceNamespaceError as exc:
            log.error("table_step_not_put_back", extra={"table": marked.row.name, "step": marked.step, "error": str(exc)[:300]})
        return
    leave_to_the_catalog(database, marked)


def resolves_at(ns: LanceNamespace, segments: list[str], path: str) -> bool | None:
    """Whether ``segments`` names, in ``__manifest`` now, the table at ``path`` (a row's claimed path); ``None``, logged,
    where the backend did not answer, so a ``__manifest`` call that raised may have landed. Blocking."""
    try:
        now = native.call(ns, "describe_table", DescribeTableRequest(id=segments)).location
    except TableNotFoundError, NamespaceNotFoundError:
        return False
    except LanceNamespaceError as exc:
        log.warning("table_name_unresolved", extra={"table": CATALOG_DELIMITER.join(segments), "error": str(exc)[:300]})
        return None
    return now is not None and rows.claimed_path(now) == path


def still_listed(resolved: ResolvedTable, *, listed_uuid: str) -> bool:
    """Whether the name a cascade listed a table by still names that table: ``False`` where it names none, the table
    having left since the listing by a drop of its own, which ended what it held, or by a rename, under which it lives on
    with every grant, so it is not the cascade's to remove or to end ([[LH-586]]).

    Raises:
        ConcurrentModificationError: Another table took the name since the listing, which the cascade held to no check.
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
    """Make the table ``table_uuid`` the one holder of ``location`` under the name ``table``, owing ``step`` to this
    request (:func:`catalog.services.table_rows.claim`). Blocking. ``then`` writes what the table holds from its first
    moment beside the row, in its transaction, so a refused claim leaves nothing of it.

    Raises:
        LocationHeldError: Another table holds the location or one of ``directories``, one containing it, or one beneath it.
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
    """Owe the deregister of ``table``, which no row identifies, on a row made for it at its location ([[LH-534]]).
    Blocking.

    The row holds the location as an identified table's does, so of two such deregisters at once, or one and a register
    of the location, one is refused, and a deregister its request stopped is settled by the catalog on that row's path
    (`catalog.api.name_steps`). It is ended by the door that made it, the table left unidentified where the door
    detached nothing.

    Raises:
        TableNotFoundError: The name named no table.
        ConcurrentModificationError: A row holds the location since the resolution read none, or another claim held an
            overlapping lock past the wait.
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
    """Owe the first write of the table declared at ``location`` to this request. Blocking.

    Raises:
        UnidentifiedTableError: No row holds the location, which no declaration leaves; the estate admin's deregister or a cascade ends such a table.
        ConcurrentModificationError: The table was dropped, or a change of its name is under way.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    held = database.read_blocking(partial(rows.at_path, location=location))
    if held is None:
        log.warning("table_uuid_unrecorded", extra={"table": table, "location": location})
        raise UnidentifiedTableError(table.split(CATALOG_DELIMITER), location=location)
    by = uuid4().hex
    taken = database.write_blocking(partial(table_rows.take_declared, table_uuid=held.uuid, by=by))
    if taken is None:
        log.warning("door_refused_changed_table", extra={"table": table, "verb": "create"})
        raise ConcurrentModificationError(f"cannot create {table}: it changed while this request was being served; describe it and retry")
    return Marked(row=taken, step="create", by=by)


def add_directories(database: Database, marked: Marked, directories: Collection[str]) -> None:
    """Claim the data ``directories`` a write is about to register for the table ``marked`` owes its step on. Blocking.

    Raises:
        LocationHeldError: Another table holds one, a location containing one, or one beneath one.
        ConcurrentModificationError: Another claim held an overlapping location past the wait.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    database.write_blocking(partial(table_rows.add_directories, table_uuid=marked.row.uuid, directories=directories))


def remove_directories(database: Database, marked: Marked, directories: Collection[str]) -> None:
    """Give up the claims :func:`add_directories` took for a write that failed. Blocking.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    database.write_blocking(partial(table_rows.remove_directories, table_uuid=marked.row.uuid, directories=directories))


def require_no_other_holder(database: Database, location: str, *, table: str, table_uuid: str | None) -> None:
    """Refuse destroying the bytes at ``location`` while another table's row holds them. Blocking.

    A destructive drop deletes the location, not the id: the row says whose bytes they are, where ``__manifest`` alone
    cannot.

    Raises:
        InvalidTableStateError: Another table holds the location.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    held = database.read_blocking(partial(rows.at_path, location=location))
    if held is None or held.uuid == table_uuid:
        return
    log.warning("drop_refused_held_location", extra={"table": table, "location": held.path, "holder": held.name})
    raise InvalidTableStateError(f"cannot destroy table {table}: its location is held by another table")
