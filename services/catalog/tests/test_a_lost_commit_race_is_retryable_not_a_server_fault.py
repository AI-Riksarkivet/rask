"""A door's commit that loses its version to another commit is planned again on the version that won.

A commit is planned on the latest version and lands as exactly the next one, or not at all. One that loses every attempt
answers 409 code 14, which the spec makes retryable. After its first lost race a commit takes its ref's turn, so it lands
even beside a writer appending in a tight loop.
"""

import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import lance
import psycopg
import pyarrow as pa
import pytest
from lance_namespace import (
    AlterTableAddColumnsRequest,
    AlterTableAlterColumnsRequest,
    AlterTableDropColumnsRequest,
    ConcurrentModificationError,
    CreateNamespaceRequest,
    CreateTableVersionRequest,
    DeleteFromTableRequest,
    DeregisterTableRequest,
    InsertIntoTableRequest,
    InvalidInputError,
    RestoreTableRequest,
    ServiceUnavailableError,
    TableColumnNotFoundError,
    UpdateTableRequest,
    connect,
)
from lance_namespace_urllib3_client.models.add_columns_entry import AddColumnsEntry
from lance_namespace_urllib3_client.models.alter_columns_entry import AlterColumnsEntry
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.config import COMMIT_TURN_THREAD_WAITERS
from catalog.core.expression_bounds import Built
from catalog.core.modes import InsertMode
from catalog.services import commit_attempts, commit_rows, managed_versions, table_claims
from catalog.services.commit_turns import TableTurns
from catalog.services.table_claims import DoorTable
from catalog.services.tables.commits import committed_manifest_digest
from catalog.services.tables.creation import create_table
from catalog.services.tables.schema import add_columns, alter_columns, drop_columns, update_field_metadata
from catalog.services.tables.writes import delete_from_table, insert_into_table, restore, update_table
from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.database import SCHEMA as DATABASE_SCHEMA
from lakehouse.database import Database
from lakehouse.records import committed_files as recorded_files
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.database_credentials import IssuedCredential
from tests.door_tables import door_table, judged
from tests.exported_points import Exported
from tests.postgres_fixtures import opened_pool
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


TABLE_ID = ["db", "rows"]
SCHEMA = pa.schema([pa.field("id", pa.int64())])

#: Writers racing for the same next version: one wins each version, the rest plan again.
WRITERS = 6

#: The stamp a door commits with.
STAMP = {"rask.author": "alice", "rask.operation": "add_columns"}

#: What the door found that a new column's expression builds for a row.
BUILT = [Built(own_bytes=8, copies={"id": 1}, text_copies={"id": 1})]


@pytest.fixture
def ns(tmp_path: Path, catalog_pool: Database):  # noqa: ANN201 — LanceNamespace is runtime-only
    namespace = connect("dir", {"root": str(tmp_path / "data")})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    create_table(
        namespace,
        StorageOptions(),
        TABLE_ID,
        table=pa.table({"id": pa.array([1, 2, 3], pa.int64())}, schema=SCHEMA),
        root=str(tmp_path / "data"),
        mode="create",
        claims=judged(ControlRoot(control_root=str(tmp_path / "control"), storage_options={}), catalog_pool),
        holder="$".join(TABLE_ID),
    )
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    """The table as a door acts on it, resolved on `ns`."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)


def test_concurrent_add_columns_each_land_once_and_a_lost_attempt_leaves_nothing(table: DoorTable, tmp_path: Path) -> None:
    """Each landed version keeps its author record. A lost attempt deletes its own, with every file it wrote."""

    def add(i: int) -> int | BaseException:
        request = AlterTableAddColumnsRequest(id=TABLE_ID, new_columns=[AddColumnsEntry(name=f"c{i}", expression="id + 1")])
        try:
            return add_columns(table, StorageOptions(), request, built=BUILT, transaction_properties=STAMP)[0].version
        except BaseException as exc:  # noqa: BLE001 — every writer's outcome is inspected
            return exc

    with ThreadPoolExecutor(max_workers=WRITERS) as pool:
        outcomes = list(pool.map(add, range(WRITERS)))

    failed = [o for o in outcomes if isinstance(o, BaseException)]
    assert all(isinstance(o, ConcurrentModificationError) and o.code == 14 for o in failed), f"a racing add_columns answered {failed!r}"
    landed = sorted(o for o in outcomes if isinstance(o, int))
    assert landed == list(range(2, 2 + len(landed))), landed
    assert len(landed) == WRITERS, f"{len(failed)} of {WRITERS} writers lost all their attempts: {failed!r}"
    names = set(table.open(StorageOptions()).schema.names)
    assert {f"c{i}" for i in range(WRITERS)} <= names, names
    table_uuid = table.resolved.require_uuid()
    signed = [_signed(table, table_uuid, version) for version in landed]
    kept = table.database.read_blocking(partial(_authors_kept, table_uuid=table_uuid))
    assert (signed, kept) == ([("alice", True)] * WRITERS, WRITERS)
    latest = table.open(StorageOptions())
    root = Path(table.location.removeprefix("file://"))
    committed = {t.uuid for t in (latest.read_transaction(v["version"]) for v in latest.versions()) if t is not None}
    transactions = {path.name.split("-", 1)[1].removesuffix(".txn") for path in (root / "_transactions").iterdir()}
    named = {data_file.path for fragment in latest.get_fragments() for data_file in fragment.data_files()}
    data = {path.name for path in (root / "data").iterdir()}
    records = {commit.transaction_uuid for commit in table.database.read_blocking(partial(recorded_files.of_table, table_uuid=table_uuid))}
    staged = [path.name for path in (root / "_versions").iterdir() if ".manifest-" in path.name]
    assert (transactions, data, records - committed, staged) == (committed, named, set(), [])


def _left_unnamed(table: DoorTable) -> tuple[set[str], set[str], set[str]]:
    """The transaction files, data files and committed-files records of `table` that no committed version names."""
    latest = lance.dataset(table.location)
    root = Path(table.location.removeprefix("file://"))
    committed = {t.uuid for t in (latest.read_transaction(v["version"]) for v in latest.versions()) if t is not None}
    transactions = {path.name.split("-", 1)[1].removesuffix(".txn") for path in (root / "_transactions").iterdir()}
    named = {data_file.path for fragment in latest.get_fragments() for data_file in fragment.data_files()}
    data = {path.name for path in (root / "data").iterdir()}
    records = {commit.transaction_uuid for commit in table.database.read_blocking(partial(recorded_files.of_table, table_uuid=table.resolved.require_uuid()))}
    return transactions - committed, data - named, records - committed


def test_an_attempt_refused_its_turns_wait_leaves_nothing_it_wrote(
    ns,  # noqa: ANN001
    tmp_path: Path,
    postgres: PostgresServer,
    postgres_database: PostgresDatabase,
    catalog_credential: IssuedCredential,
) -> None:
    """Another commit holds the turn and every seat a thread may wait in is taken, so the wait is refused.

    Staged on the database: the seated threads' watch and the door's own read of the row both wait on the test's lock, which
    takes a pool of two.
    """
    application = "rask-catalog-turn-seats"
    with opened_pool(postgres, postgres_database, tmp_path / "pool", catalog_credential, role=ROLES.catalog, application_name=application, pool_size=2) as pool:
        table = door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=pool.database)
        turns = TableTurns(database=pool.database, table_uuid=table.resolved.require_uuid())
        held = turns.take(None)
        seated: list[threading.Thread] = []
        outcome: list[object] = []

        def update() -> None:
            try:
                outcome.append(
                    update_table(
                        table, StorageOptions(), UpdateTableRequest(id=TABLE_ID, predicate="id >= 0", updates=[["id", "id + 10"]]), transaction_properties=STAMP
                    )
                )
            except BaseException as exc:  # noqa: BLE001 — the door's answer is the claim
                outcome.append(exc)

        try:
            with psycopg.connect(postgres_database.url) as table_lock:
                table_lock.execute(f"LOCK TABLE {DATABASE_SCHEMA}.commit_turns IN ACCESS EXCLUSIVE MODE")
                for _ in range(COMMIT_TURN_THREAD_WAITERS):
                    seated.append(threading.Thread(target=lambda: turns.wait(None), daemon=True))
                    seated[-1].start()
                until_waiting_on_a_lock(postgres_database, 1, application=application)
                door = threading.Thread(target=update, daemon=True)
                door.start()
                # The door's commit finds every seat taken and reads the row itself, on the pool's second connection.
                until_waiting_on_a_lock(postgres_database, 2, application=application)
            door.join(timeout=60)
        finally:
            turns.release(None, held)
            for thread in seated:
                thread.join(timeout=60)

        assert ([type(answer) for answer in outcome], _left_unnamed(table)) == ([table_claims.TurnWaitRefusedError], (set(), set(), set()))


def test_a_restore_whose_attempt_loses_deletes_only_its_transaction_file(table: DoorTable, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Restore writes no data: the files it names belong to the version it restores. Deleting them with the lost attempt
    would destroy that version."""
    update_table(table, StorageOptions(), UpdateTableRequest(id=TABLE_ID, predicate="id >= 0", updates=[["id", "id + 10"]]), transaction_properties=STAMP)
    finalize = table_claims.DoorTable.finalize_version
    lost: list[str] = []

    def loses_once(door: DoorTable, request: CreateTableVersionRequest) -> object:
        if not lost:
            lost.append(request.manifest_path)
            raise ConcurrentModificationError("another commit took the version first")
        return finalize(door, request)

    monkeypatch.setattr(table_claims.DoorTable, "finalize_version", loses_once)

    _answer, readback = restore(table, StorageOptions(), RestoreTableRequest(id=TABLE_ID, version=1), transaction_properties=STAMP)

    restored = table.open(StorageOptions())
    root = Path(table.location.removeprefix("file://"))
    uuids = {t.uuid for t in (restored.read_transaction(v["version"]) for v in restored.versions()) if t is not None}
    left = sorted(p.name for p in (root / "_transactions").iterdir() if p.name.split("-", 1)[1].removesuffix(".txn") not in uuids)
    assert (len(lost), readback.version, sorted(restored.to_table(columns=["id"]).column("id").to_pylist()), left) == (1, 3, [1, 2, 3], [])


def test_each_attempt_of_a_commit_is_counted_by_how_it_ended(table: DoorTable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every attempt is counted once, so the landed and the given up add up to the commits. A create's first version and a
    plain append are committed by Lance itself, and are counted all the same."""
    exported = Exported()
    monkeypatch.setattr(commit_attempts, "_attempts", exported.meter.create_counter("catalog.commit.attempts"))
    commit_attempts.create_series(managed_versions.LINEAGE_OPERATION.values())
    at_the_start = {tuple(point.values()): count for point, count in exported.points("catalog.commit.attempts")}
    finalize = table_claims.DoorTable.finalize_version
    to_lose = 1

    def loses(door: DoorTable, request: CreateTableVersionRequest) -> object:
        nonlocal to_lose
        if to_lose:
            to_lose -= 1
            raise ConcurrentModificationError("another commit took the version first")
        return finalize(door, request)

    monkeypatch.setattr(table_claims.DoorTable, "finalize_version", loses)

    def update() -> object:
        request = UpdateTableRequest(id=TABLE_ID, predicate="id >= 0", updates=[["id", "id + 10"]])
        return update_table(table, StorageOptions(), request, transaction_properties={"rask.author": "alice", "rask.operation": "update"})

    def create() -> object:
        claims = table_claims.TableClaims(control_root="", storage_options={}, database=table.database)
        rows, root = pa.table({"id": [1]}), str(tmp_path / "data")
        return create_table(table.namespace, StorageOptions(), ["db", "made"], table=rows, root=root, mode="create", claims=claims, holder="db$made")

    update()
    to_lose = 1_000
    with pytest.raises(ConcurrentModificationError):
        update()
    create()
    body = encode_arrow_stream(pa.table({"id": pa.array([4], pa.int64())}))
    stamp = {"rask.author": "alice", "rask.operation": "insert"}
    insert_into_table(table, StorageOptions(), InsertIntoTableRequest(id=TABLE_ID), data=body, max_bytes=1 << 20, transaction_properties=stamp)

    counted = {tuple(point.values()): count for point, count in exported.points("catalog.commit.attempts") if count}
    expected = {
        ("catalog", "update", "landed"): 1,
        ("catalog", "update", "lost"): 10,
        ("catalog", "update", "gave_up"): 1,
        ("catalog", "create_table", "landed"): 1,
        ("catalog", "insert", "landed"): 1,
    }
    assert (counted, {series: at_the_start.get(series) for series in expected}) == (expected, dict.fromkeys(expected, 0))


def test_a_lost_finalize_whose_version_is_ambiguous_keeps_what_it_wrote(table: DoorTable, monkeypatch: pytest.MonkeyPatch) -> None:
    """The version exists under both manifest naming schemes, so the attempt cannot tell whether it landed. It keeps its files,
    since a version may name them; Lance's own cleanup judges them later."""
    finalize = table_claims.DoorTable.finalize_version
    lost: list[int] = []

    def loses_once(door: DoorTable, request: CreateTableVersionRequest) -> object:
        if not lost:
            lost.append(request.version)
            raise ConcurrentModificationError("another commit took the version first")
        return finalize(door, request)

    def ambiguous(location: str, so: StorageOptions, version: int) -> str | None:
        return "" if version in lost else committed_manifest_digest(location, so, version)

    monkeypatch.setattr(table_claims.DoorTable, "finalize_version", loses_once)
    monkeypatch.setattr("catalog.services.tables.commits.committed_manifest_digest", ambiguous)

    update_table(table, StorageOptions(), UpdateTableRequest(id=TABLE_ID, predicate="id >= 0", updates=[["id", "id + 10"]]), transaction_properties=STAMP)

    latest = table.open(StorageOptions())
    root = Path(table.location.removeprefix("file://"))
    uuids = {t.uuid for t in (latest.read_transaction(v["version"]) for v in latest.versions()) if t is not None}
    left = [p.name for p in (root / "_transactions").iterdir() if p.name.split("-", 1)[1].removesuffix(".txn") not in uuids]
    assert (len(lost), len(left)) == (1, 1), left


@pytest.mark.parametrize(
    ("refusal", "unread", "answer"),
    [
        pytest.param(ConcurrentModificationError("the store answered the put as a conflict after it landed"), False, None, id="answered-as-a-conflict"),
        pytest.param(
            ConcurrentModificationError("the store answered the put as a conflict after it landed"),
            True,
            ServiceUnavailableError,
            id="answered-as-a-conflict-and-its-landing-unread",
        ),
        pytest.param(
            table_claims.TableChangedError("the name left the location after the put landed"),
            False,
            table_claims.TableChangedError,
            id="the-table-changed-after",
        ),
    ],
)
def test_a_finalize_refused_after_its_version_landed_keeps_that_commits_record(
    table: DoorTable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: Exception, unread: bool, answer: type[Exception] | None
) -> None:
    """A finalize can be refused after its conditional put landed: the store answers a conflict, or the name has left the
    location. The author record is kept, and the change must not be applied a second time on top of its own version. Where the
    store does not say whether it landed, the door answers 503."""
    finalize = table_claims.DoorTable.finalize_version
    refused_after: list[int] = []

    def landed_then_refused(door: DoorTable, request: CreateTableVersionRequest) -> object:
        landed = finalize(door, request)
        if not refused_after:
            refused_after.append(request.version)
            raise refusal
        return landed

    def unanswered(*_args: object, **_kwargs: object) -> str | None:
        raise OSError("the store did not answer reading the version's manifest")

    monkeypatch.setattr(table_claims.DoorTable, "finalize_version", landed_then_refused)
    if unread:
        monkeypatch.setattr("catalog.services.tables.commits.committed_manifest_digest", unanswered)
    request = UpdateTableRequest(id=TABLE_ID, predicate="id >= 0", updates=[["id", "id + 10"]])
    try:
        updated, _ = update_table(table, StorageOptions(), request, transaction_properties={**STAMP, "rask.operation": "update"})
        outcome: int | type[Exception] = updated.version
    except Exception as error:  # noqa: BLE001 — the door's answer is the outcome under test
        outcome = type(error)

    (landed,) = refused_after
    latest = table.open(StorageOptions())
    ids = sorted(latest.to_table(columns=["id"]).column("id").to_pylist())
    signed = _signed(table, table.resolved.require_uuid(), landed)
    assert (outcome, latest.version, ids, signed) == (answer or landed, landed, [11, 12, 13], ("alice", True))


def _signed(table: DoorTable, table_uuid: str, version: int) -> tuple[str, bool]:
    """The author recorded for `version`, and whether the record names the manifest that landed there."""
    transaction = table.open(StorageOptions(), version=version).read_transaction(version)
    assert transaction is not None
    record = table.database.read_blocking(partial(commit_rows.recorded, table_uuid=table_uuid, transaction_uuid=transaction.uuid, version=version, ref=""))
    assert record is not None, version
    return record.author, record.manifest == committed_manifest_digest(table.location, StorageOptions(), version)


def test_an_attempt_whose_table_changes_at_its_finalize_leaves_nothing_it_wrote(
    ns,  # noqa: ANN001
    table: DoorTable,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The table is deregistered between the plan and the finalize, which resolves the name again before it writes."""
    finalize = table_claims.DoorTable.finalize_version

    def deregistered_first(door: DoorTable, request: CreateTableVersionRequest) -> object:
        ns.deregister_table(DeregisterTableRequest(id=TABLE_ID))
        return finalize(door, request)

    monkeypatch.setattr(table_claims.DoorTable, "finalize_version", deregistered_first)
    with pytest.raises(table_claims.TableChangedError):
        update_table(table, StorageOptions(), UpdateTableRequest(id=TABLE_ID, predicate="id >= 0", updates=[["id", "id + 10"]]), transaction_properties=STAMP)

    assert _left_unnamed(table) == (set(), set(), set())


def _insert(table: DoorTable, rows: pa.Table, mode: InsertMode) -> int | None:
    request = InsertIntoTableRequest(id=TABLE_ID, mode=mode.value)
    return insert_into_table(table, StorageOptions(), request, data=encode_arrow_stream(rows), max_bytes=1 << 20, transaction_properties=STAMP)[0].version


def _overwrite(table: DoorTable) -> object:
    return _insert(table, pa.table({"id": pa.array([9], pa.int64())}), InsertMode.OVERWRITE)


def _require_ids(table: DoorTable) -> object:
    request = AlterTableAlterColumnsRequest(id=TABLE_ID, alterations=[AlterColumnsEntry(path="id", nullable=False)])
    return alter_columns(table, StorageOptions(), request, transaction_properties=STAMP)


def _describe_ids(table: DoorTable) -> object:
    return update_field_metadata(table, StorageOptions(), [{"path": "id", "metadata": {"unit": "m"}}], transaction_properties=STAMP)


def _add_a_column(table: DoorTable) -> object:
    request = AlterTableAddColumnsRequest(id=TABLE_ID, new_columns=[AddColumnsEntry(name="n", expression="id + 1")])
    return add_columns(table, StorageOptions(), request, built=BUILT, transaction_properties=STAMP)


@pytest.fixture
def rival(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[DoorTable], object]], None]:
    """Run a rival commit once, as the next write is about to land: planned, and not yet committed."""

    def staged(commit: Callable[[DoorTable], object]) -> None:
        file_pending_commit = DoorTable.file_pending_commit

        def after_the_rival(door: DoorTable) -> None:
            monkeypatch.setattr(DoorTable, "file_pending_commit", file_pending_commit)
            commit(door)
            file_pending_commit(door)

        monkeypatch.setattr(DoorTable, "file_pending_commit", after_the_rival)

    return staged


@pytest.mark.parametrize(
    ("commit", "ids"),
    [
        pytest.param(_overwrite, [9], id="the-rows-replaced"),
        pytest.param(_require_ids, [1, 2, 3], id="a-column-made-required"),
    ],
)
def test_an_append_lance_cannot_rebase_over_a_rival_is_answered_as_a_conflict(
    table: DoorTable, rival: Callable[[Callable[[DoorTable], object]], None], commit: Callable[[DoorTable], object], ids: list[int]
) -> None:
    """pylance 15 refuses an append racing an `Overwrite` or a `Project` and writes nothing, so sending it again is safe."""
    rival(commit)

    with pytest.raises(ConcurrentModificationError) as lost:
        _insert(table, pa.table({"id": pa.array([4], pa.int64())}), InsertMode.APPEND)

    assert (lost.value.code, table.open(StorageOptions()).to_table().column("id").to_pylist()) == (14, ids)


def test_an_overwrite_keeps_the_schema_a_rival_committed_since_it_was_planned(table: DoorTable, rival: Callable[[Callable[[DoorTable], object]], None]) -> None:
    """pylance 15 takes an overwrite's schema from its rows and commits it over any schema change, so the door must align the
    rows to the version being replaced. Rows lacking a column added meanwhile are refused."""
    rival(_describe_ids)
    _overwrite(table)
    described = table.open(StorageOptions())
    rival(_add_a_column)
    with pytest.raises(InvalidInputError, match=r"missing column\(s\): n"):
        _overwrite(table)

    latest = table.open(StorageOptions())
    assert (described.to_table().to_pydict(), described.schema.field("id").metadata, latest.schema.names) == ({"id": [9]}, {b"unit": b"m"}, ["id", "n"])


def _replace(table: DoorTable, rows: pa.Table, *, before_commit: Callable[[str, str], None] | None = None) -> int | None:
    """Overwrite `table` with `rows` as the create door does, running `before_commit` once the table is read."""
    created = create_table(
        table.namespace,
        StorageOptions(),
        TABLE_ID,
        table=rows,
        root=str(Path(table.location).parent),
        mode="overwrite",
        holder="$".join(TABLE_ID),
        claims=table_claims.TableClaims(control_root="", storage_options={}, database=table.database),
        overwriting=table,
        before_commit=before_commit,
        transaction_properties={"rask.author": "alice", "rask.operation": "overwrite_table"},
    )
    return created.response.version


def test_a_create_overwrite_never_erases_a_schema_change_that_landed_while_it_wrote(table: DoorTable) -> None:
    """A create's Overwrite takes its schema from the rows it is sent, and Lance commits it whatever landed since the plan
    (`transaction.md`, Overwrite Compatibility). A column added meanwhile would vanish unseen, so the door
    answers a lost race, and the overwrite lands when it is sent again."""
    rows = pa.table({"id": pa.array([9], pa.int64())})

    def add_a_column(_uuid: str, _location: str) -> None:
        _add_a_column(table)

    with pytest.raises(ConcurrentModificationError) as lost:
        _replace(table, rows, before_commit=add_a_column)
    kept = table.open(StorageOptions()).schema.names
    left = _left_unnamed(table)
    _replace(table, rows)

    latest = table.open(StorageOptions())
    assert (lost.value.code, kept, left, latest.to_table().to_pydict()) == (14, ["id", "n"], (set(), set(), set()), {"id": [9]})


def test_a_create_overwrite_lands_after_another_overwrite_that_won_its_version(
    table: DoorTable, rival: Callable[[Callable[[DoorTable], object]], None]
) -> None:
    """The first overwrite left the schema as it was, so this one erases only the rows it was sent to replace."""
    rival(_overwrite)
    version = _replace(table, pa.table({"id": pa.array([7], pa.int64()), "n": ["x"]}))

    latest = table.open(StorageOptions())
    assert (version, latest.version, latest.to_table().to_pydict()) == (3, 3, {"id": [7], "n": ["x"]})
    # Three versions of one data file each, so the attempt that lost left none; the latest version names only its own.
    transactions, replaced, records = _left_unnamed(table)
    assert (transactions, len(replaced), records) == (set(), 2, set())


async def _authors_kept(session: AsyncSession, *, table_uuid: str) -> int:
    """How many author rows the table holds."""
    return len((await session.exec(select(commit_rows.CommitAuthorRow).where(col(commit_rows.CommitAuthorRow.table_uuid) == uuid.UUID(table_uuid)))).all())


#: An unkeyed table, so `/insert` appends through Lance's own commit.
APPENDED_TO = ["db", "appended"]


def _resolved(ns, tmp_path: Path, database: Database) -> DoorTable:  # noqa: ANN001
    """`APPENDED_TO` as a door acts on it, resolved now."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), APPENDED_TO, database=database)


def _row(row: int, columns: list[str]) -> pa.Table:
    """One appended row with these columns; `n` is the one a change adds, with nulls."""
    return pa.table({name: pa.array([None], pa.string()) if name == "n" else pa.array([row], pa.int64()) for name in columns})


def _add_a_null_column(table: DoorTable) -> int | None:
    request = AlterTableAddColumnsRequest(id=APPENDED_TO, new_columns=[AddColumnsEntry(name="n", expression="cast(NULL as string)")])
    return add_columns(table, StorageOptions(), request, built=BUILT, transaction_properties=STAMP)[0].version


def _drop_a_column(table: DoorTable) -> int | None:
    request = AlterTableDropColumnsRequest(id=APPENDED_TO, columns=["w"])
    return drop_columns(table, StorageOptions(), request, transaction_properties={**STAMP, "rask.operation": "drop_columns"})[0].version


def _update_the_first_row(table: DoorTable) -> int | None:
    request = UpdateTableRequest(id=APPENDED_TO, predicate="id = 0", updates=[["v", "7"]])
    return update_table(table, StorageOptions(), request, transaction_properties={**STAMP, "rask.operation": "update"})[0].version


def _delete_the_first_row(table: DoorTable) -> int | None:
    request = DeleteFromTableRequest(id=APPENDED_TO, predicate="id = 0")
    return delete_from_table(table, StorageOptions(), request, transaction_properties={**STAMP, "rask.operation": "delete"})[0].version


@pytest.mark.parametrize(
    ("change", "made", "kept_first_row"),
    [
        pytest.param(_add_a_null_column, lambda version: "n" in version.schema.names, True, id="a-null-column-added"),
        pytest.param(_drop_a_column, lambda version: "w" not in version.schema.names, True, id="a-column-dropped"),
        pytest.param(_update_the_first_row, lambda version: version.to_table(filter="id = 0").column("v").to_pylist() == [7], True, id="a-row-updated"),
        pytest.param(_delete_the_first_row, lambda version: version.count_rows(filter="id = 0") == 0, False, id="a-row-deleted"),
    ],
)
def test_a_commit_lands_while_insert_appends_in_a_tight_loop_and_every_append_lands(
    ns,  # noqa: ANN001
    tmp_path: Path,
    change: Callable[[DoorTable], int | None],
    made: Callable[[lance.LanceDataset], bool],
    kept_first_row: bool,
    catalog_pool: Database,
) -> None:
    """The appends take a version every few milliseconds, so without its ref's turn a change would lose every race.

    The 10 s bound catches a second fault: a change shown the versions committed since its plan spends Lance's own retries on
    them, about 30 s, even while it holds the turn. The namespace a change is planned through must therefore hide them.
    """
    seeded = pa.table({"id": pa.array([0], pa.int64()), "v": pa.array([0], pa.int64()), "w": pa.array([0], pa.int64())})
    registry = ControlRoot(control_root=str(tmp_path / "control"), storage_options={})
    create_table(
        ns,
        StorageOptions(),
        APPENDED_TO,
        table=seeded,
        root=str(tmp_path / "data"),
        mode="create",
        claims=judged(registry, catalog_pool),
        holder="$".join(APPENDED_TO),
    )
    stop = threading.Event()
    appended: list[int] = []
    failed: list[BaseException] = []

    def append() -> None:
        writer, row, columns = _resolved(ns, tmp_path, catalog_pool), 1, seeded.column_names
        while not stop.is_set():
            try:
                insert_into_table(
                    writer,
                    StorageOptions(),
                    InsertIntoTableRequest(id=APPENDED_TO, mode="append"),
                    data=encode_arrow_stream(_row(row, columns)),
                    max_bytes=1 << 20,
                    transaction_properties=STAMP,
                )
            except InvalidInputError as exc:
                # A row must have the table's columns, so once the change has landed the writer sends it with the new ones.
                sent, columns = columns, writer.open(StorageOptions()).schema.names
                if columns == sent:
                    failed.append(exc)
                    return
                continue
            except BaseException as exc:  # noqa: BLE001 — every append's outcome is half of the claim
                failed.append(exc)
                return
            appended.append(row)
            row += 1

    thread = threading.Thread(target=append, daemon=True)
    thread.start()
    deadline = time.monotonic() + 60
    while len(appended) < 3 and not failed:
        assert time.monotonic() < deadline, "the writer never got going"
        time.sleep(0.01)

    try:
        began = time.monotonic()
        version = change(_resolved(ns, tmp_path, catalog_pool))
        took = time.monotonic() - began
    finally:
        stop.set()
        thread.join(timeout=60)

    table = _resolved(ns, tmp_path, catalog_pool)
    ids = table.open(StorageOptions()).to_table(columns=["id"]).column("id").to_pylist()
    assert (failed, sorted(ids)) == ([], sorted([0, *appended] if kept_first_row else appended))
    assert version is not None and made(table.open(StorageOptions(), version=version))
    assert took < 10, f"the change landed after {took:.1f} s"


def test_a_column_named_concurrent_is_still_a_missing_column(table: DoorTable) -> None:
    """A conflict is recognised by the word `concurrent` in Lance's message, so the missing-column check has to run first, or
    this caller would be told to retry a request that can never succeed."""
    with pytest.raises(TableColumnNotFoundError) as caught:
        drop_columns(table, StorageOptions(), AlterTableDropColumnsRequest(id=TABLE_ID, columns=["concurrent"]), transaction_properties=STAMP)
    assert caught.value.code == 12, f"a column named 'concurrent' minted code {caught.value.code}, not 12"
