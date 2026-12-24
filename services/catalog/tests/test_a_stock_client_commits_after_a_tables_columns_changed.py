"""What a stock pylance client may commit to a table whose files were written under other columns than it has now.

The client writes its own manifest, so each refusal is shown with a commit forged to break that one rule.
"""

import contextlib
import shutil
import struct
import uuid
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import lance
import lance_namespace
import pyarrow as pa
import pytest
from lance import Index, LanceOperation
from lance.bitmap import Bitmap
from lance.fragment import DataFile, DeletionFile, FragmentMetadata, write_fragments
from stock_commits import TABLE as _TABLE
from stock_commits import Served
from stock_commits import answer_to_the_staged_commit as _answer_to_the_staged_commit
from stock_commits import carrying as _carrying
from stock_commits import detached as _detached
from stock_commits import opened as _opened
from stock_commits import staged_with as _staged_with
from stock_commits import varint_field as _varint_field
from stock_commits import with_message_fields as _with_message_fields

from catalog.core import manifest_bytes
from lakehouse.lancekit import manifest_wire


if TYPE_CHECKING:
    from lance.dataset import AlterColumn


_S = pa.struct([("a", pa.int64()), ("b", pa.string())])


def _rows_of(ids: list[int]) -> pa.Table:
    return pa.table({"id": ids, "x": [i * 10 for i in ids], "y": [i * 100 for i in ids], "s": pa.array([{"a": i, "b": str(i)} for i in ids], _S)})


def _created(served: Served, rows: pa.Table) -> lance_namespace.LanceNamespace:
    """The table with `rows` in fragments of two rows, field ids by position."""
    stock = served.stock()
    stock.create_namespace(lance_namespace.CreateNamespaceRequest(id=_TABLE[:2]))
    lance.write_dataset(
        rows, namespace_client=stock, table_id=_TABLE, mode="create", max_rows_per_file=2, data_storage_version="2.2", enable_stable_row_ids=True
    )
    return stock


def _commit(stock: lance_namespace.LanceNamespace, operation: LanceOperation.BaseOperation, *, dataset: lance.LanceDataset | None = None) -> None:
    dataset = dataset or _opened(stock)
    lance.LanceDataset.commit(
        dataset, operation, read_version=dataset.version, namespace_client=stock, table_id=_TABLE, namespace_client_managed_versioning=True
    )


def _write(dataset: lance.LanceDataset, rows: pa.Table) -> DataFile:
    """The data file a writer of `rows` leaves for its commit."""
    (written,) = write_fragments(rows, dataset)
    return written.files[0]


def _replacement(dataset: lance.LanceDataset, files: list[pa.Table], *, data_change: bool = True) -> LanceOperation.DataReplacement:
    """A replacement of the first fragments' columns, one table of `files` for each."""
    groups = [
        LanceOperation.DataReplacementGroup(fragment.fragment_id, _write(dataset, rows)) for fragment, rows in zip(dataset.get_fragments(), files, strict=False)
    ]
    return LanceOperation.DataReplacement(groups, data_change=data_change)


def _drop(stock: lance_namespace.LanceNamespace) -> None:
    _opened(stock).drop_columns(["x"])


def _drop_nested(stock: lance_namespace.LanceNamespace) -> None:
    _opened(stock).drop_columns(["s.a"])


def _alter(stock: lance_namespace.LanceNamespace, **alteration: object) -> None:
    _opened(stock).alter_columns(cast("Iterable[AlterColumn]", alteration))  # pylance's stub types one alteration as many


def _rename(stock: lance_namespace.LanceNamespace) -> None:
    _alter(stock, path="x", name="x2")


def _rename_nested(stock: lance_namespace.LanceNamespace) -> None:
    _alter(stock, path="s.a", name="a2")


def _retype(stock: lance_namespace.LanceNamespace) -> None:
    _alter(stock, path="x", data_type=pa.int32())


def _update_columns(stock: lance_namespace.LanceNamespace) -> None:
    """Two workers each rewrite one fragment's columns, and one commit carries both."""
    dataset = _opened(stock)
    updated, modified = [], []
    for fragment in dataset.get_fragments():
        row_ids = fragment.to_table(columns=["id"], with_row_id=True)["_rowid"]
        values = pa.table({"_rowid": row_ids, "x": pa.array([7] * len(row_ids)), "s": pa.array([{"a": 7, "b": "w"}] * len(row_ids), _S)})
        metadata, modified = fragment.update_columns(values)
        updated.append(metadata)
    _commit(stock, LanceOperation.Update(updated_fragments=updated, fields_modified=modified), dataset=dataset)


@pytest.mark.parametrize("change", [_drop, _drop_nested, _rename, _rename_nested, _retype, _update_columns], ids=lambda change: change.__name__.strip("_"))
def test_a_stock_client_fills_new_columns_after_a_column_changed(served: Served, change: Callable[[lance_namespace.LanceNamespace], None]) -> None:
    """Each way a client fills a column writes a new file into a fragment the table holds, beside files that name their
    columns as they were when they were written."""
    stock = _created(served, _rows_of([1, 2, 3, 4]))
    change(stock)
    changed = _opened(stock).to_table()

    _opened(stock).add_columns({"by_sql": "id * 2"})
    by_function = lance.batch_udf(output_schema=pa.schema([("by_function", pa.int64())]))(
        lambda batch: pa.record_batch({"by_function": pa.array([i * 3 for i in batch["id"].to_pylist()], pa.int64())})
    )
    _opened(stock).add_columns(by_function, read_columns=["id"])
    _opened(stock).merge(pa.table({"id": [1, 2, 3, 4], "merged": [4, 8, 12, 16]}), "id")
    _opened(stock).add_columns(pa.schema([pa.field("filled", pa.int64())]))
    _commit(stock, _replacement(_opened(stock), [pa.table({"filled": [5, 10]}), pa.table({"filled": [15, 20]})]))

    after = _opened(stock).to_table()
    assert after.select(changed.column_names).equals(changed)
    assert [after[name].to_pylist() for name in ("by_sql", "by_function", "merged", "filled")] == [
        [2, 4, 6, 8],
        [3, 6, 9, 12],
        [4, 8, 12, 16],
        [5, 10, 15, 20],
    ]


def _repack_after_a_drop(stock: lance_namespace.LanceNamespace) -> pa.Table:
    _opened(stock).add_columns({"z": "id * 2"})
    _opened(stock).drop_columns(["x"])
    before = _opened(stock).to_table()
    _opened(stock).optimize.compact_files(scope="repack_columns", max_data_files_per_fragment=1)
    assert [len(fragment.metadata.files) for fragment in _opened(stock).get_fragments()] == [1, 1]
    return before


def _restore_to_before_a_rename_and_a_compaction(stock: lance_namespace.LanceNamespace) -> pa.Table:
    _update_columns(stock)
    held = _opened(stock)
    _rename(stock)
    _opened(stock).optimize.compact_files()
    assert len(_opened(stock).get_fragments()) == 1
    held.restore()
    return held.to_table()


def _replace_one_leaf_of_a_struct(stock: lance_namespace.LanceNamespace) -> pa.Table:
    before = _opened(stock).to_table()
    leaf = pa.table({"s": pa.array([{"a": 8}, {"a": 9}])})
    _commit(stock, _replacement(_opened(stock), [leaf]))
    return before.set_column(3, "s", pa.array([{"a": 8, "b": "1"}, {"a": 9, "b": "2"}, {"a": 3, "b": "3"}, {"a": 4, "b": "4"}], _S))


def _append_some_children_in_another_order(stock: lance_namespace.LanceNamespace) -> pa.Table:
    """The items of the list lack `m`, and the struct names its children in another order than the table."""
    before = _opened(stock).to_table()
    lance.write_dataset(
        pa.table({"id": [5], "s": pa.array([{"b": "5", "a": 5}], pa.struct([_S.field("b"), _S.field("a")])), "l": pa.array([[{"n": 5}]])}),
        namespace_client=stock,
        table_id=_TABLE,
        mode="append",
    )
    added = pa.Table.from_pylist([{"id": 5, "x": None, "y": None, "s": {"a": 5, "b": "5"}, "l": [{"n": 5, "m": None}]}], schema=before.schema)
    return pa.concat_tables([before, added])


def _forbid_nulls_where_there_are_none(stock: lance_namespace.LanceNamespace) -> pa.Table:
    before = _opened(stock).to_table()
    _alter(stock, path="x", nullable=False)
    _alter(stock, path="s.a", nullable=False)
    return before


@pytest.mark.parametrize(
    "change",
    [
        _repack_after_a_drop,
        _restore_to_before_a_rename_and_a_compaction,
        _replace_one_leaf_of_a_struct,
        _append_some_children_in_another_order,
        _forbid_nulls_where_there_are_none,
    ],
    ids=lambda change: change.__name__.strip("_"),
)
def test_a_stock_client_commits_files_that_hold_columns_as_they_were_or_in_part(
    served: Served, change: Callable[[lance_namespace.LanceNamespace], pa.Table]
) -> None:
    rows = _rows_of([1, 2, 3, 4]).append_column("l", pa.array([[{"n": i, "m": i}] for i in (1, 2, 3, 4)]))
    stock = _created(served, rows)

    expected = change(stock)

    assert _opened(stock).to_table().to_pylist() == expected.to_pylist()


def _late_append(held: lance.LanceDataset) -> list[dict[str, int]]:
    lance.write_dataset(_rows_of([5]), held, mode="append")
    return [{"id": i, "y": i * 100} for i in (1, 2, 3, 4, 5)]


def _late_update(held: lance.LanceDataset) -> list[dict[str, int]]:
    held.update({"y": "0"}, where="id = 2")
    return [{"id": 1, "y": 100}, {"id": 2, "y": 0}, {"id": 3, "y": 300}, {"id": 4, "y": 400}]


def _late_merge(held: lance.LanceDataset) -> list[dict[str, int]]:
    held.merge_insert("id").when_matched_update_all().when_not_matched_insert_all().execute(_rows_of([2, 5]))
    return [{"id": i, "y": i * 100} for i in (1, 2, 3, 4, 5)]


@pytest.mark.parametrize("late", [_late_append, _late_update, _late_merge], ids=lambda late: late.__name__.strip("_"))
@pytest.mark.parametrize("change", [_drop, _drop_nested, _rename], ids=lambda change: change.__name__.strip("_"))
def test_a_write_lands_that_was_made_before_another_writer_changed_a_column(
    served: Served, change: Callable[[lance_namespace.LanceNamespace], None], late: Callable[[lance.LanceDataset], list[dict[str, int]]]
) -> None:
    """Its files name the columns as they were at the version it opened. An append records that version, and an update records
    the one it was rebased onto (pylance 15.0.0)."""
    stock = _created(served, _rows_of([1, 2, 3, 4]))
    held = _opened(stock)
    change(stock)
    columns = _opened(stock).schema

    expected = late(held)

    after = _opened(stock)
    assert after.schema == columns
    assert sorted(after.to_table(columns=["id", "y"]).to_pylist(), key=lambda row: row["id"]) == expected


def test_a_held_text_index_follows_its_rows_into_the_fragments_a_stock_client_moves_them_to(served: Served) -> None:
    """Lance widens such an index's bitmap in an update of another column and in a compaction (pylance 15.0.0)."""
    stock = _created(served, _rows_of([1, 2, 3, 4]))
    _opened(stock).create_scalar_index("s.b", "INVERTED", name="words")

    def covered() -> set[int]:
        (index,) = _opened(stock).describe_indices()
        return {fragment_id for segment in index.segments for fragment_id in segment.fragment_ids}

    def moved(write: Callable[[lance.LanceDataset], object]) -> None:
        before = covered()
        write(_opened(stock))
        assert covered() - before == {fragment.fragment_id for fragment in _opened(stock).get_fragments()} - before != set()
        assert _opened(stock).to_table(columns=["id"], full_text_query="1")["id"].to_pylist() == [1]

    moved(lambda dataset: dataset.update({"y": "0"}, where="id = 1"))
    moved(lambda dataset: dataset.optimize.compact_files())


def _json(values: list[str]) -> pa.ExtensionArray:
    return pa.ExtensionArray.from_storage(pa.json_(pa.string()), pa.array(values))


def _documents(ids: list[int]) -> pa.Table:
    """A JSON column, and JSON in a list and in a struct beside a blob."""
    docs = _json([f'{{"n":{i}}}' for i in ids])
    beside = pa.StructArray.from_arrays([lance.blob_array([b"%d" % i for i in ids]), docs], fields=[lance.blob_field("img"), pa.field("doc", docs.type)])
    listed = pa.ListArray.from_arrays(pa.array(range(len(ids) + 1), pa.int32()), docs)
    schema = pa.schema([pa.field("id", pa.int64()), pa.field("doc", docs.type), pa.field("docs", listed.type), pa.field("page", beside.type)])
    return pa.table([pa.array(ids), docs, listed, beside], schema=schema)


def test_a_stock_client_writes_updates_and_compacts_a_table_of_json_columns(served: Served) -> None:
    stock = _created(served, _documents([1, 2, 3]))

    lance.write_dataset(_documents([4]), namespace_client=stock, table_id=_TABLE, mode="append")
    _opened(stock).merge_insert("id").when_matched_update_all().when_not_matched_insert_all().execute(_documents([4, 5]))
    _opened(stock).update({"id": "30"}, where="id = 3")
    _opened(stock).optimize.compact_files()

    dataset = _opened(stock)
    assert len(dataset.get_fragments()) == 1
    held = dataset.to_table(columns=["id", "doc", "docs"]).sort_by("id")
    assert held["id"].to_pylist() == [1, 2, 4, 5, 30]
    assert held["doc"].to_pylist() == ['{"n":1}', '{"n":2}', '{"n":4}', '{"n":5}', '{"n":3}']
    assert held["docs"].to_pylist() == [[doc] for doc in held["doc"].to_pylist()]


def _vectors(ids: range) -> pa.Table:
    return pa.table({"id": list(ids), "vec": pa.array([[float(i), 0.0] for i in ids], pa.list_(pa.float32(), 2))})


def _merge_the_segments(stock: lance_namespace.LanceNamespace) -> None:
    def build(dataset: lance.LanceDataset) -> None:
        dataset.create_index("vec", "IVF_FLAT", num_partitions=1, name="ix")

    build(_opened(stock))
    _opened(stock).delete("id < 2")
    lance.write_dataset(_vectors(range(4, 6)), namespace_client=stock, table_id=_TABLE, mode="append")
    _opened(stock).optimize.optimize_indices(num_indices_to_merge=0)
    _opened(stock).optimize.optimize_indices(num_indices_to_merge=2)


def _build_beside_a_delete(stock: lance_namespace.LanceNamespace) -> None:
    before = _opened(stock)
    _opened(stock).delete("id < 2")
    before.create_scalar_index("id", "BTREE", name="ix")


def _restore_to_before_the_index_was_dropped(stock: lance_namespace.LanceNamespace) -> None:
    _opened(stock).create_scalar_index("id", "BTREE", name="ix")
    _opened(stock).delete("id < 2")
    held = _opened(stock)
    _opened(stock).drop_index("ix")
    held.restore()


@pytest.mark.parametrize(
    "index", [_merge_the_segments, _build_beside_a_delete, _restore_to_before_the_index_was_dropped], ids=lambda index: index.__name__.strip("_")
)
def test_a_stock_client_commits_an_index_over_a_fragment_that_was_deleted_whole(
    served: Served, index: Callable[[lance_namespace.LanceNamespace], None]
) -> None:
    """Lance leaves a deleted fragment in the segment's bitmap (`lance_docs/lance/format/index/index.md` § Handling deleted
    and invalidated rows)."""
    stock = _created(served, _vectors(range(4)))

    index(stock)

    (built,) = _opened(stock).describe_indices()
    (segment,) = built.segments
    held = {fragment.fragment_id for fragment in _opened(stock).get_fragments()}
    assert set(segment.fragment_ids) - held == {0}


type _Forgery = Callable[[lance_namespace.LanceNamespace], None]


def _with_files(fragment: FragmentMetadata, files: list[DataFile], *, physical_rows: int | None = None) -> FragmentMetadata:
    return FragmentMetadata(id=fragment.id, files=files, physical_rows=physical_rows or fragment.physical_rows, row_id_meta=fragment.row_id_meta)


def _with_held_file(**changed: Any) -> _Forgery:  # noqa: ANN401 — a `DataFile` attribute, of any type
    """An `Update` that adds no file and says other things of one the table holds. Lance keeps what it says."""

    def stage(stock: lance_namespace.LanceNamespace) -> None:
        held = _opened(stock).get_fragments()[0].metadata
        (data_file,) = held.files
        for name, value in changed.items():
            setattr(data_file, name, value)
        _commit(stock, LanceOperation.Update(updated_fragments=[_with_files(held, [data_file])]))

    return stage


def _two_held_ids_swapped_beside_a_sound_file(stock: lance_namespace.LanceNamespace) -> None:
    _opened(stock).add_columns(pa.schema([pa.field("z", pa.int64())]))
    dataset = _opened(stock)
    held = dataset.get_fragments()[0].metadata
    (data_file,) = held.files
    data_file.fields = [0, 2, 1, *data_file.fields[3:]]
    _commit(stock, LanceOperation.Update(updated_fragments=[_with_files(held, [data_file, _write(dataset, pa.table({"z": [1, 2]}))])]))


def _another_fragments_file(stock: lance_namespace.LanceNamespace) -> None:
    first, second = (fragment.metadata for fragment in _opened(stock).get_fragments())
    _commit(stock, LanceOperation.Update(updated_fragments=[_with_files(first, second.files)]))


def _more_rows_than_the_held_file_has(stock: lance_namespace.LanceNamespace) -> None:
    _opened(stock).add_columns(pa.schema([pa.field("z", pa.int64())]))
    dataset = _opened(stock)
    held = dataset.get_fragments()[0].metadata
    longer = _write(dataset, pa.table({"z": [1, 2, 3]}))
    _commit(stock, LanceOperation.Update(updated_fragments=[_with_files(held, [*held.files, longer], physical_rows=3)]))


def _staged_by_hand(stock: lance_namespace.LanceNamespace, operation: LanceOperation.BaseOperation, edit: Callable[[Path, bytes], bytes]) -> None:
    """The manifest `operation` writes, changed by `edit` and staged as the next version. pylance builds no such manifest."""
    dataset = _opened(stock)
    root = Path(dataset.uri.removeprefix("file://"))
    manifest = edit(root, _detached(root, operation, dataset.version))
    staged = root / f"_versions/{(1 << 64) - 1 - (dataset.version + 1)}.manifest-{uuid.uuid4()}"
    staged.write_bytes(manifest_bytes.with_manifest_version(manifest, dataset.version + 1))


def _a_restore_of_something_else(stock: lance_namespace.LanceNamespace) -> None:
    """The manifest of an `Update` that swaps two columns, under the transaction of a `Restore`."""
    held = _opened(stock).get_fragments()[0].metadata
    (data_file,) = held.files
    data_file.fields = [0, 2, 1, *data_file.fields[3:]]

    def as_a_restore(root: Path, manifest: bytes) -> bytes:
        restore = manifest_bytes.transaction_section(_detached(root, LanceOperation.Restore(1), 2))
        assert restore is not None
        return _carrying(manifest, restore)

    _staged_by_hand(stock, LanceOperation.Update(updated_fragments=[_with_files(held, [data_file])]), as_a_restore)


def _a_restore_with_another_size_of_a_file(stock: lance_namespace.LanceNamespace) -> None:
    size = _opened(stock).get_fragments()[0].metadata.files[0].file_size_bytes
    assert size is not None

    def as_the_wire_has_it(value: int) -> bytes:
        """`file_size_bytes` is field 6 of a `DataFile`."""
        return manifest_wire.encode_varint(6 << 3) + manifest_wire.encode_varint(value)

    _staged_by_hand(stock, LanceOperation.Restore(1), lambda _, manifest: manifest.replace(as_the_wire_has_it(size), as_the_wire_has_it(size + 1)))


#: `optional uint64 index_section` of a `Manifest`: the offset of the length-prefixed section that lists the indices.
_INDEX_SECTION = 6


def _a_restore_keeping_a_later_index(stock: lance_namespace.LanceNamespace) -> None:
    """The version restored has no index, and its rows may hold other values than the ones the index was built over."""
    _opened(stock).create_scalar_index("x", "BTREE", name="ix")
    version = _opened(stock).version

    def with_the_index(root: Path, manifest: bytes) -> bytes:
        current = (root / f"_versions/{(1 << 64) - 1 - version}.manifest").read_bytes()
        indices = manifest_bytes.index_section(current)
        assert indices is not None
        return _listing(manifest, indices)

    _staged_by_hand(stock, LanceOperation.Restore(1), with_the_index)


def _listing(manifest: bytes, indices: bytes) -> bytes:
    """`manifest` with `indices` as the section that lists its indices. A message's last value of a field is the one read."""
    (end,) = struct.unpack_from("<Q", manifest, len(manifest) - 16)
    section = struct.pack("<I", len(indices)) + indices
    message = manifest_bytes.manifest_message(manifest) + manifest_wire.encode_varint(_INDEX_SECTION << 3) + manifest_wire.encode_varint(end)
    return manifest[:end] + section + struct.pack("<I", len(message)) + message + struct.pack("<Q", end + len(section)) + manifest[-8:]


def _held_index(dataset: lance.LanceDataset) -> Index:
    """The table's one index, as the transaction that made it describes it."""
    for version in range(dataset.version, 0, -1):
        transaction = dataset.read_transaction(version)
        if transaction is not None and isinstance(transaction.operation, LanceOperation.CreateIndex):
            return transaction.operation.new_indices[0]
    raise AssertionError("the table has no index")


def _described_anew(column: str, **changed: Any) -> _Forgery:  # noqa: ANN401 — an `Index` attribute, of any type
    """The index on `column` removed and added in one commit, under one uuid, saying other things of itself."""

    def stage(stock: lance_namespace.LanceNamespace) -> None:
        _opened(stock).create_scalar_index(column, "BTREE", name="ix")
        lance.write_dataset(pa.table({"id": [5], "x": [50]}), namespace_client=stock, table_id=_TABLE, mode="append")
        held = _held_index(_opened(stock))
        fragments = Bitmap([fragment.fragment_id for fragment in _opened(stock).get_fragments()])
        anew = replace(held, **({"fragment_ids": fragments} | changed))
        _commit(stock, LanceOperation.CreateIndex(new_indices=[anew], removed_indices=[held]))

    return stage


def _claiming_an_updated_row(column: str, kind: Literal["BTREE", "INVERTED"], *, row: int) -> _Forgery:
    """An update of `row`, in every column but `id`, whose new fragment the index on `column` claims to cover. Rows 1 to 4 are
    in it, and row 5 is not."""

    def stage(stock: lance_namespace.LanceNamespace) -> None:
        _opened(stock).create_scalar_index(column, kind, name="ix")
        lance.write_dataset(_rows_of([5, 6]), namespace_client=stock, table_id=_TABLE, mode="append")
        changed = _rows_of([row]).set_column(3, "s", pa.array([{"a": 0, "b": "gone"}], _S))
        transaction, _ = _opened(stock).merge_insert("id").when_matched_update_all().execute_uncommitted(changed)

        def claimed(_: Path, manifest: bytes) -> bytes:
            section = manifest_bytes.index_section(manifest)
            new = manifest_bytes.varint_field(manifest_bytes.manifest_message(manifest), manifest_bytes.MAX_FRAGMENT_ID_FIELD)
            assert section is not None
            assert new is not None
            (entry,) = (value for _, value in manifest_wire.fields(section))
            assert isinstance(entry, bytes)
            held = next(value for number, value in manifest_wire.fields(entry) if number == _FRAGMENT_BITMAP)
            assert isinstance(held, bytes)
            wider = _bitmap([0, 1, new])
            entry = entry.replace(_message_field(_FRAGMENT_BITMAP, held), _message_field(_FRAGMENT_BITMAP, wider))
            return _listing(manifest, _message_field(1, entry))

        _staged_by_hand(stock, transaction.operation, claimed)

    return stage


def _a_held_index_with_another_size_of_a_file(stock: lance_namespace.LanceNamespace) -> None:
    _opened(stock).create_scalar_index("id", "BTREE", name="ix")
    file = (_held_index(_opened(stock)).files or [])[0]

    def as_the_wire_has_it(size: int) -> bytes:
        """The path is field 1 of an `IndexFile` and the size field 2."""
        return _message_field(1, file.path.encode()) + manifest_wire.encode_varint(2 << 3) + manifest_wire.encode_varint(size)

    # The last bit alone keeps the length of the number, which the messages around it state.
    told = as_the_wire_has_it(file.size_bytes ^ 1)
    _staged_by_hand(stock, _NOTHING, lambda _, manifest: manifest.replace(as_the_wire_has_it(file.size_bytes), told))


def _a_column_rewritten_under_its_index(column: Literal["x", "tags"], kind: Literal["BTREE", "LABEL_LIST"]) -> _Forgery:
    """An update in place that does not say which fields it modifies, so that Lance leaves the fragment in the index."""

    def stage(stock: lance_namespace.LanceNamespace) -> None:
        _opened(stock).add_columns({"tags": "make_array('a')"})
        _opened(stock).create_scalar_index(column, kind, name="ix")
        dataset = _opened(stock)
        fragment = dataset.get_fragments()[0]
        row_ids = fragment.to_table(columns=["id"], with_row_id=True)["_rowid"]
        anew = {"x": pa.array([7] * len(row_ids)), "tags": pa.array([["b"]] * len(row_ids))}
        metadata, _ = fragment.update_columns(pa.table({"_rowid": row_ids, column: anew[column]}))
        _commit(stock, LanceOperation.Update(updated_fragments=[metadata]), dataset=dataset)

    return stage


#: `bytes fragment_bitmap` of an `IndexMetadata`, measured on pylance 15.0.0.
_FRAGMENT_BITMAP = 5


def _message_field(number: int, value: bytes) -> bytes:
    return manifest_wire.encode_varint((number << 3) | 2) + manifest_wire.encode_varint(len(value)) + value


def _bitmap(ids: list[int]) -> bytes:
    """A portable Roaring bitmap of `ids`, all below 65,536: one array container at offset 16."""
    return struct.pack(f"<IIHHI{len(ids)}H", 12346, 1, 0, len(ids) - 1, 16, *ids)


def _row_ids_of_two_fragments_swapped(stock: lance_namespace.LanceNamespace) -> None:
    first, second = (fragment.metadata for fragment in _opened(stock).get_fragments())
    first.row_id_meta, second.row_id_meta = second.row_id_meta, first.row_id_meta
    _commit(stock, LanceOperation.Update(updated_fragments=[first, second]))


def _another_count_of_deleted_rows(stock: lance_namespace.LanceNamespace) -> None:
    lance.write_dataset(pa.table({"id": [5, 6, 7]}), namespace_client=stock, table_id=_TABLE, mode="append")
    _opened(stock).delete("id = 5")
    held = _opened(stock).get_fragments()[-1].metadata
    was = held.deletion_file
    assert was is not None
    held.deletion_file = DeletionFile(was.read_version, was.id, was.file_type, 2)
    _commit(stock, LanceOperation.Update(updated_fragments=[held]))


def _a_deletion_past_the_fragment(stock: lance_namespace.LanceNamespace) -> None:
    lance.write_dataset(pa.table({"id": [5, 6, 7]}), namespace_client=stock, table_id=_TABLE, mode="append")
    _opened(stock).delete("id = 5")
    held = _opened(stock).get_fragments()[-1].metadata
    was = held.deletion_file
    assert was is not None
    deletions = Path(_opened(stock).uri.removeprefix("file://")) / "_deletions"
    with pa.ipc.open_file(deletions / f"{held.id}-{was.read_version}-{was.id}.arrow") as reader:
        deleted = reader.read_all()
    wider = pa.table([pa.array([0, 4_000_000], deleted.schema.field(0).type)], schema=deleted.schema)
    with pa.ipc.new_file(deletions / f"{held.id}-{was.read_version}-777.arrow", deleted.schema) as writer:
        writer.write_table(wider)
    held.deletion_file = DeletionFile(was.read_version, 777, was.file_type, 2)
    _commit(stock, LanceOperation.Update(updated_fragments=[held]))


def _a_held_column_in_no_file(stock: lance_namespace.LanceNamespace) -> None:
    """The commit leaves out the file that holds it."""
    _opened(stock).add_columns({"z": "id * 2"})
    held = _opened(stock).get_fragments()[0].metadata
    _commit(stock, LanceOperation.Update(updated_fragments=[_with_files(held, held.files[:1])]))


def _held_rows_said_to_be_older(*metas: str) -> _Forgery:
    """An appended fragment under the row versions in `metas` of the table's first, so no reader finds its rows new."""

    def stage(stock: lance_namespace.LanceNamespace) -> None:
        lance.write_dataset(pa.table({"id": [5, 6]}), namespace_client=stock, table_id=_TABLE, mode="append")
        first, *_, last = (fragment.metadata for fragment in _opened(stock).get_fragments())
        for meta in metas:
            setattr(last, meta, getattr(first, meta))
        _commit(stock, LanceOperation.Update(updated_fragments=[last]))

    return stage


def _later_fragments_as_the_first(manifest: bytes, field: int, *, unchanged: int = 1) -> bytes:
    """`manifest` with the `field` of each fragment after the first `unchanged` as the first fragment has it."""
    held: list[bytes] = []

    def edited(number: int, value: int | bytes | None) -> bytes | None:
        if number != _FRAGMENTS or not isinstance(value, bytes):
            return None
        stated = next(part for at, part in manifest_wire.fields(value) if at == field)
        assert isinstance(stated, bytes)
        held.append(stated)
        if len(held) <= unchanged:
            return None
        return _message_field(number, value.replace(_message_field(field, stated), _message_field(field, held[0])))

    return _with_message_fields(manifest, edited)


def _a_new_row_said_to_be_older(stock: lance_namespace.LanceNamespace) -> None:
    """The manifest says it, since pylance states the versions of an appended fragment itself (15.0.0)."""
    appended = LanceOperation.Append(write_fragments(pa.table({"id": [5, 6]}), _opened(stock)))
    _staged_by_hand(stock, appended, lambda _, manifest: _later_fragments_as_the_first(manifest, _CREATED_AT))


def _an_overwrite_adding_ids_of_a_fragment_it_keeps(stock: lance_namespace.LanceNamespace) -> None:
    """The new rows say this commit created them, so nothing about them alone shows that they had an id before."""
    held = _opened(stock)

    def forged(root: Path, manifest: bytes) -> bytes:
        overwrite = manifest_bytes.transaction_section(_detached(root, LanceOperation.Overwrite(held.lance_schema, []), held.version))
        assert overwrite is not None
        return _later_fragments_as_the_first(_carrying(manifest, overwrite), _ROW_IDS, unchanged=len(held.get_fragments()))

    _staged_by_hand(stock, LanceOperation.Append(write_fragments(pa.table({"id": [5, 6]}), held)), forged)


#: `repeated DataFragment fragments` of a `Manifest`, and the inline row ids, last-updated versions and created versions of a
#: `DataFragment` (pylance 15.0.0).
_FRAGMENTS, _ROW_IDS, _LAST_UPDATED_AT, _CREATED_AT = 2, 5, 7, 9


def _garbled(field: int) -> _Forgery:
    """An append whose new fragment, the last one, holds bytes in `field` that do not decode."""

    def stage(stock: lance_namespace.LanceNamespace) -> None:
        held = len(_opened(stock).get_fragments())
        seen: list[bytes] = []

        def edited(number: int, value: int | bytes | None) -> bytes | None:
            if number != _FRAGMENTS or not isinstance(value, bytes):
                return None
            seen.append(value)
            if len(seen) <= held:
                return None
            was = next(part for at, part in manifest_wire.fields(value) if at == field)
            assert isinstance(was, bytes)
            return _message_field(number, value.replace(_message_field(field, was), _message_field(field, b"\xff\xff\xff")))

        appended = LanceOperation.Append(write_fragments(pa.table({"id": [5, 6]}), _opened(stock)))
        _staged_by_hand(stock, appended, lambda _, manifest: _with_message_fields(manifest, edited))

    return stage


def _another_row_deleted_in_place_of_the_one_that_was(stock: lance_namespace.LanceNamespace) -> None:
    """A copy of the table, where the other row was deleted, gives the deletion file. It deletes as many rows."""
    lance.write_dataset(pa.table({"id": [5, 6]}), namespace_client=stock, table_id=_TABLE, mode="append")
    root = Path(_opened(stock).uri.removeprefix("file://"))
    copy = shutil.copytree(root, root.with_name("copy"))
    lance.dataset(str(copy)).delete("id = 6")
    _opened(stock).delete("id = 5")
    shutil.copytree(copy / "_deletions", root / "_deletions", dirs_exist_ok=True)
    held = _opened(stock).get_fragments()[-1].metadata
    held.deletion_file = lance.dataset(str(copy)).get_fragments()[-1].metadata.deletion_file
    _commit(stock, LanceOperation.Update(updated_fragments=[held]))


def _an_updated_row_as_it_was_before(stock: lance_namespace.LanceNamespace) -> None:
    """An update left a deleted copy in one fragment and the live row, under the same id, in another. The two change places."""
    for ids in ([5, 6], [7, 8]):
        lance.write_dataset(pa.table({"id": ids}), namespace_client=stock, table_id=_TABLE, mode="append")
    _opened(stock).update({"x": "7"}, where="id = 5 or id = 7")
    root = Path(_opened(stock).uri.removeprefix("file://"))
    copy = shutil.copytree(root, root.with_name("copy"))
    lance.dataset(str(copy)).delete("id = 5")
    shutil.copytree(copy / "_deletions", root / "_deletions", dirs_exist_ok=True)
    before = _opened(stock).get_fragments()[-3].metadata
    before.deletion_file = None
    updated = lance.dataset(str(copy)).get_fragments()[-1].metadata
    _commit(stock, LanceOperation.Update(updated_fragments=[before, updated]))


def _a_dropped_id_as_another_type(stock: lance_namespace.LanceNamespace) -> None:
    """The held files still have a column under the id. `s.b` is the table's one string."""
    schema = _opened(stock).lance_schema
    _opened(stock).drop_columns(["s.b"])
    _with_columns(LanceOperation.Project(schema), lambda column: column.replace(b"string", b"double"))(stock)


def _not_nullable(name: bytes) -> _Forgery:
    """A `Field` message says it is nullable in field 6."""
    return _with_columns(_NOTHING, lambda column: column.replace(b"\x30\x01", b"") if b"\x12\x01" + name in column else column)


def _a_column_of_nulls_not_nullable(stock: lance_namespace.LanceNamespace) -> None:
    _opened(stock).add_columns(pa.schema([pa.field("z", pa.int64())]))
    _not_nullable(b"z")(stock)


def _an_index_of_garbage(stock: lance_namespace.LanceNamespace) -> None:
    """Its files are there at their sizes."""
    dataset = _opened(stock)
    index = dataset.create_index_uncommitted("id", index_type="BTREE", name="ix", fragment_ids=[0, 1])
    for path in (Path(dataset.uri.removeprefix("file://")) / "_indices" / index.uuid).iterdir():
        path.write_bytes(b"\x00" * path.stat().st_size)
    _commit(stock, LanceOperation.CreateIndex(new_indices=[index], removed_indices=[]))


def _with_columns(operation: LanceOperation.BaseOperation, edit: Callable[[bytes], bytes]) -> _Forgery:
    """`operation`'s manifest with each column of its schema, a `Field` message, changed by `edit`."""

    def edited(number: int, value: int | bytes | None) -> bytes | None:
        if number != 1 or not isinstance(value, bytes):
            return None
        column = edit(value)
        return manifest_wire.encode_varint((number << 3) | 2) + manifest_wire.encode_varint(len(column)) + column

    return lambda stock: _staged_by_hand(stock, operation, lambda _, manifest: _with_message_fields(manifest, edited))


#: A `Field` message's name, as the wire carries it.
_X, _Y = b"\x12\x01x", b"\x12\x01y"


def _x_as_int32(column: bytes) -> bytes:
    return column.replace(b"int64", b"int32") if _X in column else column


def _x_and_y_renamed_into_each_other(column: bytes) -> bytes:
    return column.replace(_X, _Y) if _X in column else column.replace(_Y, _X)


def _an_id_the_held_file_never_had(stock: lance_namespace.LanceNamespace) -> None:
    _opened(stock).add_columns(pa.schema([pa.field("z", pa.int64())]))
    _with_held_file(fields=[0, 10, 2, 4, 5, 8, 9])(stock)


def _file_of(rows: pa.Table, fields: list[int]) -> _Forgery:
    """An appended fragment of one file holding `rows`, declared under the table's field ids `fields`."""

    def stage(stock: lance_namespace.LanceNamespace) -> None:
        dataset = _opened(stock)
        name = f"{uuid.uuid4().hex}.lance"
        path = Path(dataset.uri.removeprefix("file://")) / "data" / name
        with lance.file.LanceFileWriter(str(path), rows.schema, version="2.2") as writer:
            writer.write_batch(rows)
        data_file = DataFile(name, fields, list(range(len(fields))), 2, 2, path.stat().st_size)
        _commit(stock, LanceOperation.Append([FragmentMetadata(id=0, files=[data_file], physical_rows=rows.num_rows)]))

    return stage


def _half_of_a_lists_items(stock: lance_namespace.LanceNamespace) -> None:
    """The other half stays in the held file, whose lists have other lengths."""
    _commit(stock, _replacement(_opened(stock), [pa.table({"l": pa.array([[{"n": 1}, {"n": 2}], []], pa.list_(pa.struct([("n", pa.int64())])))})]))


def _index_naming(fragment_id: int) -> _Forgery:
    """An index built as it should be, whose segment also claims `fragment_id`."""

    def stage(stock: lance_namespace.LanceNamespace) -> None:
        dataset = _opened(stock)
        index = dataset.create_index_uncommitted("id", index_type="BTREE", name="ix", fragment_ids=[0, 1])
        index.fragment_ids = Bitmap([0, 1, fragment_id])
        _commit(stock, LanceOperation.CreateIndex(new_indices=[index], removed_indices=[]))

    return stage


def _reserve_a_fragment_id(stock: lance_namespace.LanceNamespace) -> None:
    """Stage the `ReserveFragments` a compaction commits before its `Rewrite`, taken from a copy, since pylance makes none alone."""
    root = Path(_opened(stock).uri.removeprefix("file://"))
    copy = shutil.copytree(root, root.with_name("reserving"))
    lance.dataset(str(copy)).optimize.compact_files()
    reserved = (copy / f"_versions/{(1 << 64) - 1 - 2}.manifest").read_bytes()
    (root / f"_versions/{(1 << 64) - 1 - 2}.manifest-{uuid.uuid4()}").write_bytes(reserved)


def _a_file_under_ids_that_now_hold_other_types(stock: lance_namespace.LanceNamespace) -> None:
    """The overwrite gives the ids out again, by position, so the file's ids are those its columns had before it."""
    held = _opened(stock).to_table(columns=["id", "x", "y"])
    lance.write_dataset(held.add_column(1, "word", pa.array(["w"] * 4)), namespace_client=stock, table_id=_TABLE, mode="overwrite")
    _file_of(pa.table({"id": [5], "x": [50]}), [0, 1])(stock)


#: A commit that changes nothing.
_NOTHING = LanceOperation.Delete(updated_fragments=[], deleted_fragment_ids=[], predicate="false")


def _a_new_base(stock: lance_namespace.LanceNamespace) -> None:
    _opened(stock).add_bases([lance.DatasetBasePath("file:///elsewhere", "elsewhere")])


def _plain_bytes_for_json(stock: lance_namespace.LanceNamespace) -> None:
    _opened(stock).add_columns(pa.schema([pa.field("doc", pa.json_(pa.string()))]))
    _file_of(pa.table({"doc": pa.array([b"{}"], pa.large_binary())}), [10])(stock)


def _changed_values_said_to_be_unchanged(stock: lance_namespace.LanceNamespace) -> None:
    """The whole file is replaced, so its field ids stay as they were and its values alone differ."""
    dataset = _opened(stock)
    held = dataset.get_fragments()[0].to_table()
    changed = held.set_column(held.schema.get_field_index("x"), "x", pa.array([10, 21]))
    _commit(stock, _replacement(dataset, [changed], data_change=False))


@pytest.mark.parametrize(
    ("forge", "said"),
    [
        pytest.param(_with_held_file(fields=[0, 2, 1, 4, 5, 8, 9]), "field ids", id="two-ids-of-a-held-file-swapped"),
        pytest.param(_an_id_the_held_file_never_had, "field ids", id="an-id-the-held-file-never-had"),
        pytest.param(_with_held_file(column_indices=[0, 2, 1, 3, 4, 5, 6]), "column_indices", id="other-columns-of-a-held-file"),
        pytest.param(_with_held_file(base_id=1), "base", id="a-held-file-in-another-base"),
        pytest.param(_with_held_file(file_size_bytes=77), "file_size_bytes", id="another-size-of-a-held-file"),
        pytest.param(_two_held_ids_swapped_beside_a_sound_file, "field ids", id="two-ids-swapped-beside-a-sound-file"),
        pytest.param(_another_fragments_file, "another fragment", id="another-fragments-file"),
        pytest.param(_more_rows_than_the_held_file_has, "physical_rows", id="more-rows-than-a-held-file-has"),
        pytest.param(_with_columns(_NOTHING, _x_as_int32), "of type int64", id="another-type-for-a-held-column"),
        pytest.param(_a_dropped_id_as_another_type, "was dropped", id="a-dropped-id-as-another-type"),
        pytest.param(_a_column_of_nulls_not_nullable, "'z' not nullable", id="a-column-of-nulls-not-nullable"),
        pytest.param(_not_nullable(b"n"), "'l.item.n' not nullable", id="a-field-in-a-list-not-nullable"),
        pytest.param(_row_ids_of_two_fragments_swapped, "row ids", id="row-ids-of-two-fragments-swapped"),
        pytest.param(_another_count_of_deleted_rows, "deleted rows", id="another-count-of-deleted-rows"),
        pytest.param(_another_row_deleted_in_place_of_the_one_that_was, "come back", id="another-row-deleted-in-place-of-the-one-that-was"),
        pytest.param(_an_updated_row_as_it_was_before, "come back", id="an-updated-row-as-it-was-before"),
        pytest.param(_a_restore_of_something_else, "a Restore holds the fragments", id="a-restore-of-something-else"),
        pytest.param(_a_restore_with_another_size_of_a_file, "file_size_bytes", id="a-restore-with-another-size-of-a-file"),
        pytest.param(_a_restore_keeping_a_later_index, "a Restore holds the indices", id="a-restore-keeping-a-later-index"),
        pytest.param(
            _with_columns(LanceOperation.Rewrite(groups=[], rewritten_indices=[]), _x_and_y_renamed_into_each_other),
            "changes no column",
            id="a-rewrite-that-swaps-two-columns",
        ),
        pytest.param(_file_of(pa.table({"s": [{"a": 1, "c": 1}]}), [4, 5]), "'s'", id="a-child-the-table-lacks"),
        pytest.param(_file_of(pa.table({"s": [{"b": "1", "a": 1}]}), [4, 5]), "field ids", id="children-under-each-others-ids"),
        pytest.param(_half_of_a_lists_items, "l.item.m", id="half-of-a-lists-items"),
        pytest.param(_plain_bytes_for_json, "'doc'", id="plain-bytes-for-json"),
        pytest.param(_a_file_under_ids_that_now_hold_other_types, "field ids", id="a-file-under-ids-that-now-hold-other-types"),
        pytest.param(_with_held_file(fields=[0, -2, 2, 4, 5, 8, 9]), "[1]", id="a-held-column-taken-out-of-its-file"),
        pytest.param(_a_held_column_in_no_file, "[10]", id="a-held-column-whose-file-is-left-out"),
        pytest.param(_a_deletion_past_the_fragment, "past", id="a-deletion-past-the-fragment"),
        pytest.param(_held_rows_said_to_be_older("created_at_version_meta"), "created at", id="held-rows-created-earlier"),
        pytest.param(_held_rows_said_to_be_older("last_updated_at_version_meta"), "last updated at", id="held-rows-last-updated-earlier"),
        pytest.param(_a_new_row_said_to_be_older, "created at", id="new-rows-created-earlier"),
        pytest.param(_an_overwrite_adding_ids_of_a_fragment_it_keeps, "keeps fragment(s) [0, 1]", id="an-overwrite-adding-ids-of-a-fragment-it-keeps"),
        pytest.param(_garbled(_ROW_IDS), "cannot be read", id="row-ids-that-do-not-decode"),
        pytest.param(_garbled(_LAST_UPDATED_AT), "cannot be read", id="last-updated-versions-that-do-not-decode"),
        pytest.param(_garbled(_CREATED_AT), "cannot be read", id="created-versions-that-do-not-decode"),
        pytest.param(
            _staged_with(lambda _: _NOTHING, manifest_bytes.MAX_FRAGMENT_ID_FIELD, (1 << 32) - 1), "max_fragment_id rises", id="every-fragment-id-spent"
        ),
        pytest.param(_staged_with(lambda _: _NOTHING, manifest_bytes.NEXT_ROW_ID_FIELD, (1 << 64) - 1), "next_row_id rises", id="every-row-id-spent"),
        pytest.param(_described_anew("x"), "'ix'", id="a-held-index-over-a-fragment-it-was-not-built-on"),
        pytest.param(_described_anew("id", fields=[1], fragment_ids=Bitmap([0, 1])), "'ix'", id="a-held-index-on-another-column"),
        # An index on `id` would have the merge write in place, and no fragment would be new.
        pytest.param(_claiming_an_updated_row("x", "BTREE", row=1), "was not built over", id="a-held-index-that-finds-rows-by-address"),
        pytest.param(_a_held_index_with_another_size_of_a_file, "other files or sizes for index 'ix'", id="a-held-index-with-another-size-of-a-file"),
        pytest.param(_a_column_rewritten_under_its_index("x", "BTREE"), "which the index still covers", id="an-index-over-a-column-written-anew"),
        pytest.param(_a_column_rewritten_under_its_index("tags", "LABEL_LIST"), "which the index still covers", id="an-index-over-a-list-written-anew"),
        pytest.param(_claiming_an_updated_row("s.b", "INVERTED", row=5), "'ix'", id="a-held-index-over-a-row-it-never-covered"),
        pytest.param(_claiming_an_updated_row("s.b", "INVERTED", row=1), "'ix'", id="a-held-index-over-a-row-whose-value-changed"),
        pytest.param(_index_naming(2), "[2]", id="an-index-over-a-fragment-id-only-reserved"),
        pytest.param(_index_naming(99), "[99]", id="an-index-over-a-fragment-id-never-given-out"),
        pytest.param(_an_index_of_garbage, "does not open", id="an-index-of-garbage"),
        pytest.param(_changed_values_said_to_be_unchanged, "data_change", id="a-changed-value-said-to-be-unchanged"),
        pytest.param(_a_new_base, "a UpdateBases cannot be committed through CreateTableVersion; a table's bases are declared", id="a-new-base"),
    ],
)
def test_a_forged_commit_is_refused_by_the_rule_it_breaks(served: Served, forge: _Forgery, said: str) -> None:
    rows = _rows_of([1, 2, 3, 4])
    lists = pa.array([[{"n": i, "m": i}] for i in (1, 2, 3, 4)])
    stock = _created(served, rows.append_column("l", lists))
    _reserve_a_fragment_id(stock)
    assert _answer_to_the_staged_commit(served, "$".join(_TABLE), 2)[0] == 200

    # pylance reports a refused finalize as an OSError. A manifest staged by hand is only judged when it is asked for below.
    with contextlib.suppress(OSError):
        forge(stock)

    status, code, detail = _answer_to_the_staged_commit(served, "$".join(_TABLE), _opened(stock).version + 1)
    assert (status, code) == (400, 13), detail
    assert said in detail, detail
    assert str(served.root) not in detail
    assert _opened(stock).to_table(columns=["id", "x", "y"], filter="id < 5").equals(rows.select(["id", "x", "y"]))


def _a_restore_of_itself(elsewhere: Path) -> bytes:
    """A Restore's files are not opened, since the version it names was judged, and a new table has none to name."""
    return _detached(elsewhere, LanceOperation.Restore(1), 1)


def _first_manifest(elsewhere: Path) -> bytes:
    return (elsewhere / f"_versions/{(1 << 64) - 2}.manifest").read_bytes()


def _with_counter(field: int, stated: int) -> Callable[[Path], bytes]:
    """The first version with its id counter `field` at `stated`."""

    def forged(elsewhere: Path) -> bytes:
        return _with_message_fields(_first_manifest(elsewhere), lambda number, _: _varint_field(number, stated) if number == field else None)

    return forged


@pytest.mark.parametrize(
    ("forge", "said"),
    [
        pytest.param(_a_restore_of_itself, "names version 1, which the table does not have", id="a-restore"),
        pytest.param(_with_counter(manifest_bytes.MAX_FRAGMENT_ID_FIELD, (1 << 32) - 1), "max_fragment_id rises", id="every-fragment-id-spent"),
        pytest.param(lambda elsewhere: _later_fragments_as_the_first(_first_manifest(elsewhere), _ROW_IDS), "carry one stable row id", id="two-rows-on-one-id"),
        pytest.param(_with_counter(manifest_bytes.NEXT_ROW_ID_FIELD, 1), "at or past the version's next_row_id 1", id="a-row-id-past-the-counter"),
    ],
)
def test_a_forged_first_version_is_refused_by_the_rule_it_breaks(served: Served, tmp_path: Path, forge: Callable[[Path], bytes], said: str) -> None:
    stock = served.stock()
    stock.create_namespace(lance_namespace.CreateNamespaceRequest(id=_TABLE[:2]))
    root = Path(str(stock.declare_table(lance_namespace.DeclareTableRequest(id=_TABLE)).location).removeprefix("file://"))
    elsewhere = tmp_path / "elsewhere"
    lance.write_dataset(_rows_of([1, 2]), str(elsewhere), max_rows_per_file=1, data_storage_version="2.2", enable_stable_row_ids=True)
    staged = root / f"_versions/{(1 << 64) - 2}.manifest-{uuid.uuid4()}"
    staged.parent.mkdir(exist_ok=True)
    shutil.copytree(elsewhere / "data", root / "data", dirs_exist_ok=True)
    staged.write_bytes(manifest_bytes.with_manifest_version(forge(elsewhere), 1))

    status, code, detail = _answer_to_the_staged_commit(served, "$".join(_TABLE), 1, location=str(root))

    assert (status, code) == (400, 13), detail
    assert said in detail, detail
