"""An insert's Arrow rows are cast to the table's schema before the append.

A browser's Arrow library sends every number as float64, which an append to an int64 column would refuse.
"""

from typing import Any, ClassVar, cast
from unittest.mock import create_autospec

import lance
import pyarrow as pa
import pytest
from lance_namespace import InvalidInputError

from catalog.services.tables import writes
from lakehouse.arrow_ipc import encode_arrow_stream
from tests.door_tables import BODY_LIMIT


class _Table:
    """The door's table, answering only the schema the coercion aligns to."""

    segments: ClassVar[list[str]] = ["hunt", "t"]

    def __init__(self, schema: pa.Schema) -> None:
        self._schema = schema

    def open(self, so: Any, *, version: int | None = None, branch: str | None = None) -> lance.LanceDataset:  # noqa: ANN401 — the store options are not read
        """A dataset double whose schema is the table's."""
        handle = create_autospec(lance.LanceDataset, instance=True)
        handle.schema = self._schema
        return handle


def _coerce(table: _Table, data: bytes) -> pa.Table:
    out = writes.coerce_insert_arrow(cast(Any, table), cast(Any, {}), data, max_bytes=BODY_LIMIT)
    return pa.ipc.open_stream(out).read_all()


def test_reorders_columns_by_name() -> None:
    table = _Table(pa.schema([("id", pa.int64()), ("tag", pa.string())]))
    incoming = pa.table(
        {
            "tag": pa.array(["a"], pa.string()),
            "id": pa.array([1.0], pa.float64()),
        }
    )
    out = _coerce(table, encode_arrow_stream(incoming))
    assert out.schema.names == ["id", "tag"]
    assert out.column("id").to_pylist() == [1]


def test_non_integral_value_is_400_not_500() -> None:
    table = _Table(pa.schema([("id", pa.int64())]))
    incoming = pa.table({"id": pa.array([4.5], pa.float64())})
    with pytest.raises(InvalidInputError):
        _coerce(table, encode_arrow_stream(incoming))


def test_missing_column_is_400() -> None:
    table = _Table(pa.schema([("id", pa.int64()), ("score", pa.int64())]))
    incoming = pa.table({"id": pa.array([1], pa.int64())})
    with pytest.raises(InvalidInputError):
        _coerce(table, encode_arrow_stream(incoming))


def test_matching_names_with_differing_nullability_still_coerces() -> None:
    """Lance's append compares schemas, nullability included, so matching names and types are not enough to skip the cast."""
    table = _Table(pa.schema([pa.field("id", pa.int64(), nullable=False)]))
    data = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))  # incoming field is nullable=True
    out = writes.coerce_insert_arrow(cast(Any, table), cast(Any, {}), data, max_bytes=BODY_LIMIT)
    assert out is not data
    assert pa.ipc.open_stream(out).read_all().schema.field("id").nullable is False
