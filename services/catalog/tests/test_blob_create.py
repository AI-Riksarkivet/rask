"""The catalog's create of a table with and without a blob column, in each create mode, and a rename that fails."""

from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any, cast

import lance
import pyarrow as pa
import pytest
from lance import blob_array, blob_field
from lance_namespace import (
    CreateNamespaceRequest,
    DeclareTableRequest,
    DescribeTableRequest,
    DropTableRequest,
    DropTableResponse,
    InvalidInputError,
    LanceNamespace,
    TableAlreadyExistsError,
    TableNotFoundError,
    connect,
)

from catalog.core import blobs
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table, held_and_resolved, judged
from tests.postgres_server import PostgresDatabase


def _declare_namespace(ns: LanceNamespace, name: str) -> None:
    """Create a child namespace: the `dir` backend refuses to read one it does not hold, as either end of a rename too."""
    ns.create_namespace(CreateNamespaceRequest(id=[name]))


def _blob_schema() -> pa.Schema:
    return pa.schema([pa.field("id", pa.int64()), blob_field("payload"), pa.field("src", pa.string())])


def _blob_table(payloads: list[bytes] | None = None) -> pa.Table:
    payloads = payloads or [b"img-1", b"video" * 1000]
    ids = list(range(len(payloads)))
    return pa.table(
        {"id": ids, "payload": blob_array(payloads), "src": ["cam"] * len(payloads)},
        schema=_blob_schema(),
    )


def _open(ns, segments: list[str]) -> lance.LanceDataset:
    described = ns.describe_table(DescribeTableRequest(id=segments, with_table_uri=True, load_detailed_metadata=True))
    return lance.dataset(described.table_uri or described.location)


def test_schema_has_blob_tells_a_blob_column_from_none() -> None:
    assert (blobs.schema_has_blob(_blob_schema()), blobs.schema_has_blob(pa.schema([pa.field("id", pa.int64())]))) == (True, False)


def test_create_table_writes_plain_schema_at_2_2_with_stable_row_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The version is asserted on what the door passes: pylance's own default is 2.2, so the table alone cannot tell.
    passed: list[Any] = []
    write = lance.write_dataset

    def _spy(*args: Any, **kwargs: Any) -> Any:
        passed.append(kwargs.get("data_storage_version"))
        return write(*args, **kwargs)

    monkeypatch.setattr(lance, "write_dataset", _spy)
    ns = connect("dir", {"root": str(tmp_path)})
    _declare_namespace(ns, "db")
    create_table(ns, StorageOptions(), ["db", "plain"], table=pa.table({"id": [1, 2, 3]}), root=str(tmp_path), mode="create")

    dataset = _open(ns, ["db", "plain"])
    assert passed == ["2.2"], f"the create door must pin the version, not inherit pylance's default: {passed}"
    assert dataset.data_storage_version == "2.2"
    assert dataset.has_stable_row_ids  # settable only at create
    assert dataset.count_rows() == 3


def test_overwrite_replaces_existing_blob_table(tmp_path: Path, catalog_pool: Database) -> None:
    ns = connect("dir", {"root": str(tmp_path / "data")})
    _declare_namespace(ns, "db")
    control = ControlRoot(control_root=str(tmp_path / "control"))
    create = partial(create_table, ns, StorageOptions(), ["db", "o1"], root=str(tmp_path / "data"), holder="db$o1")
    create(table=_blob_table([b"a", b"b", b"c"]), mode="create", claims=judged(control, catalog_pool))
    resp = create(
        table=_blob_table([b"z"]),
        mode="overwrite",
        overwriting=door_table(ns, control, ["db", "o1"], database=catalog_pool),
        transaction_properties={"rask.author": "alice", "rask.operation": "overwrite_table"},
    )

    dataset = _open(ns, ["db", "o1"])
    assert dataset.count_rows() == 1
    assert dataset.read_blobs("payload", indices=[0])[0][1] == b"z"
    assert resp.response.version is not None and resp.response.version > 1


def test_a_blob_overwrite_of_a_table_at_an_older_file_version_is_the_callers_mistake(tmp_path: Path, catalog_pool: Database) -> None:
    """A registered table may be at 2.1, which stores no blob column, and an overwrite keeps the table's file version.

    Files at another version would set a reader flag no operation removes.
    """
    ns = connect("dir", {"root": str(tmp_path / "data")})
    _declare_namespace(ns, "db")
    control = ControlRoot(control_root=str(tmp_path / "control"))
    create = partial(create_table, ns, StorageOptions(), ["db", "o1"], root=str(tmp_path / "data"), holder="db$o1")
    rows = pa.table({"id": pa.array([1], pa.int64())})
    location = create(table=rows, mode="create", claims=judged(control, catalog_pool)).response.location
    lance.write_dataset(rows, location, mode="overwrite", data_storage_version="2.1")
    overwrite = partial(
        create,
        mode="overwrite",
        overwriting=door_table(ns, control, ["db", "o1"], database=catalog_pool),
        transaction_properties={"rask.author": "alice", "rask.operation": "overwrite_table"},
    )

    with pytest.raises(InvalidInputError, match=r"needs data files at version 2\.2"):
        overwrite(table=_blob_table([b"z"]))
    overwrite(table=rows)

    assert _open(ns, ["db", "o1"]).data_storage_version == "2.1"


def test_exist_ok_keeps_existing_blob_table(tmp_path: Path) -> None:
    ns = connect("dir", {"root": str(tmp_path)})
    _declare_namespace(ns, "db")
    create_table(ns, StorageOptions(), ["db", "e1"], table=_blob_table([b"a", b"b"]), root=str(tmp_path), mode="create")
    second = create_table(ns, StorageOptions(), ["db", "e1"], table=_blob_table([b"z"]), root=str(tmp_path), mode="exist_ok")

    assert second.response.location
    dataset = _open(ns, ["db", "e1"])
    assert dataset.count_rows() == 2
    assert dataset.read_blobs("payload", indices=[0])[0][1] == b"a"


def test_exist_ok_on_declared_only_table_writes_instead_of_500(tmp_path: Path) -> None:
    # A declared table has no dataset to open, so ExistOk writes the first version into its location.
    ns = connect("dir", {"root": str(tmp_path)})
    _declare_namespace(ns, "db")
    ns.declare_table(DeclareTableRequest(id=["db", "d1"]))

    resp = create_table(ns, StorageOptions(), ["db", "d1"], table=_blob_table([b"first"]), root=str(tmp_path), mode="exist_ok")

    assert resp.response.location
    dataset = _open(ns, ["db", "d1"])
    assert dataset.data_storage_version == "2.2"
    assert dataset.count_rows() == 1
    assert dataset.read_blobs("payload", indices=[0])[0][1] == b"first"


class _DropRefused:
    """The real namespace, whose drop the store refuses."""

    def __init__(self, real: LanceNamespace) -> None:
        self._real = real

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 — every other operation is the real backend's
        return getattr(self._real, name)

    def drop_table(self, request: DropTableRequest) -> DropTableResponse:
        raise OSError("the store refused the delete")


def test_a_create_whose_write_and_rollback_both_fail_answers_the_write_and_logs_the_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The failed rollback leaves the name declared with no dataset behind it, which only the log tells."""

    def _refused_write(*_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401 — `lance.write_dataset`'s own signature
        raise RuntimeError("the store refused the write")

    monkeypatch.setattr(lance, "write_dataset", _refused_write)
    real = connect("dir", {"root": str(tmp_path)})
    _declare_namespace(real, "db")

    with caplog.at_level("ERROR", logger="catalog.services.tables.creation"), pytest.raises(RuntimeError, match="refused the write"):
        create_table(
            cast("LanceNamespace", _DropRefused(real)),
            StorageOptions(),
            ["db", "plain"],
            table=pa.table({"id": [1]}),
            root=str(tmp_path),
            mode="create",
        )

    logged = [(record.getMessage(), getattr(record, "error", None)) for record in caplog.records if record.name == "catalog.services.tables.creation"]
    assert logged == [("create_rollback_drop_failed", "the store refused the delete")]


# The rename tests use tables in a namespace: a table in the root namespace is stored at `<name>.lance`, where the
# location is the name, and renaming one is refused.


def test_rename_rejects_a_blank_name_and_keeps_the_source(tmp_path: Path, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    """A blank name would declare the identifier `['']` and retire the source."""
    from catalog.services.tables.rename import rename_table

    ns = connect("dir", {"root": str(tmp_path)})
    _declare_namespace(ns, "db")
    create_table(ns, StorageOptions(), ["db", "keep"], table=_blob_table([b"x"]), root=str(tmp_path), mode="create")

    for blank in ("", "   "):
        with pytest.raises(InvalidInputError):
            rename_table(
                ns,
                held_and_resolved(ns, catalog_pool, postgres_database.url, ["db", "keep"]),
                blank,
                new_namespace_id=None,
                so=StorageOptions(),
                database=catalog_pool,
                root=str(tmp_path),
            )
    assert _open(ns, ["db", "keep"]).read_blobs("payload", indices=[0])[0][1] == b"x"


def test_rename_onto_itself_is_rejected(tmp_path: Path, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    from catalog.services.tables.rename import rename_table

    ns = connect("dir", {"root": str(tmp_path)})
    _declare_namespace(ns, "db")
    create_table(ns, StorageOptions(), ["db", "same"], table=_blob_table([b"x"]), root=str(tmp_path), mode="create")

    with pytest.raises(InvalidInputError):
        rename_table(
            ns,
            held_and_resolved(ns, catalog_pool, postgres_database.url, ["db", "same"]),
            "same",
            new_namespace_id=None,
            so=StorageOptions(),
            database=catalog_pool,
            root=str(tmp_path),
        )
    assert _open(ns, ["db", "same"]).count_rows() == 1


def test_rename_treats_a_declared_only_destination_as_taken(tmp_path: Path, catalog_pool: Database, postgres_database: PostgresDatabase) -> None:
    """If a rename took over a declared name, two renames at once could both claim it and both retire their sources."""
    from catalog.services.tables.rename import rename_table

    ns = connect("dir", {"root": str(tmp_path)})
    _declare_namespace(ns, "media")
    create_table(ns, StorageOptions(), ["media", "src"], table=_blob_table([b"x"]), root=str(tmp_path), mode="create")
    ns.declare_table(DeclareTableRequest(id=["media", "stub"]))

    with pytest.raises(TableAlreadyExistsError):
        rename_table(
            ns,
            held_and_resolved(ns, catalog_pool, postgres_database.url, ["media", "src"]),
            "stub",
            new_namespace_id=None,
            so=StorageOptions(),
            database=catalog_pool,
            root=str(tmp_path),
        )
    assert _open(ns, ["media", "src"]).read_blobs("payload", indices=[0])[0][1] == b"x"


def test_a_failed_source_deregister_leaves_the_rename_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_pool: Database, postgres_database: PostgresDatabase
) -> None:
    """A rename owes its step on the table's row, retires the source, then registers the destination.

    A failure to retire the source clears the step: left owed, every later rename of the source would answer code 14
    until the catalog's timer settled it.
    """
    from lance_namespace import DeregisterTableRequest

    from catalog.services.tables import rename

    ns = connect("dir", {"root": str(tmp_path)})
    _declare_namespace(ns, "media")
    create_table(ns, StorageOptions(), ["media", "a"], table=_blob_table([b"x", b"y"]), root=str(tmp_path), mode="create")
    source = ns.describe_table(DescribeTableRequest(id=["media", "a"])).location

    def _fails(request: DeregisterTableRequest) -> None:
        raise OSError("rustfs 503")

    monkeypatch.setattr(ns, "deregister_table", _fails)
    with pytest.raises(OSError, match="rustfs 503"):
        rename.rename_table(
            ns,
            held_and_resolved(ns, catalog_pool, postgres_database.url, ["media", "a"]),
            "b",
            new_namespace_id=None,
            so=StorageOptions(),
            database=catalog_pool,
            root=str(tmp_path),
        )
    monkeypatch.undo()

    assert ns.describe_table(DescribeTableRequest(id=["media", "a"])).location == source
    with pytest.raises(Exception, match="(?i)not found|does not exist|no such"):
        ns.describe_table(DescribeTableRequest(id=["media", "b"]))
    assert _open(ns, ["media", "a"]).read_blobs("payload", indices=[0])[0][1] == b"x"
    assert (
        rename.rename_table(
            ns,
            held_and_resolved(ns, catalog_pool, postgres_database.url, ["media", "a"]),
            "c",
            new_namespace_id=None,
            so=StorageOptions(),
            database=catalog_pool,
            root=str(tmp_path),
        )[1]
        == source
    )


def test_a_destination_register_whose_answer_was_lost_leaves_one_name_on_the_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_pool: Database, postgres_database: PostgresDatabase
) -> None:
    """The register may have committed, so registering the source again could put two names on one location.

    The rename stays owed, for the catalog to finish on what `__manifest` shows.
    """
    from lance_namespace import RegisterTableRequest, RegisterTableResponse

    from catalog.services.tables import rename

    ns = connect("dir", {"root": str(tmp_path)})
    _declare_namespace(ns, "media")
    create_table(ns, StorageOptions(), ["media", "a"], table=_blob_table([b"x"]), root=str(tmp_path), mode="create")
    held = held_and_resolved(ns, catalog_pool, postgres_database.url, ["media", "a"])
    register = ns.register_table

    def _answer_lost(request: RegisterTableRequest) -> RegisterTableResponse:
        answer = register(request)
        if request.id == ["media", "b"]:
            raise OSError("the store's answer was lost")
        return answer

    monkeypatch.setattr(ns, "register_table", _answer_lost)
    with pytest.raises(OSError, match="answer was lost"):
        rename.rename_table(ns, held, "b", new_namespace_id=None, so=StorageOptions(), database=catalog_pool, root=str(tmp_path))
    monkeypatch.undo()

    named: list[str | None] = []
    for name in ("a", "b"):
        with suppress(TableNotFoundError):
            named.append(ns.describe_table(DescribeTableRequest(id=["media", name])).location)
    assert len(named) == 1, f"the location is named {len(named)} times: {named}"
