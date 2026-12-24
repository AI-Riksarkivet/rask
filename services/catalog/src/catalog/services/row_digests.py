"""Compares the rows of two sets of fragments without holding them.

A `Rewrite` must keep every row's values (`lance_docs/lance/format/table/transaction.md` § Rewrite), and a caller who may
only maintain a table can commit one, so a changed value must be caught here. Blobs are read as bytes, because
`compact_files` moves their descriptors.
"""

import hashlib
import secrets
from typing import Final

import lance
import numpy as np
import numpy.typing as npt
from pydantic import BaseModel, ConfigDict, InstanceOf

from catalog.core.scan_bounds import row_width, rows_a_batch
from catalog.core.value_bytes import encoded_rows


_DIGEST_SIZE: Final = 32
_LANES: Final = _DIGEST_SIZE // np.dtype(np.uint64).itemsize

#: Bounds Lance's scan read-ahead, whose default held nearly twice the memory with no gain in time.
_IO_BUFFER_BYTES: Final = 16 * 1024 * 1024

#: Rows one filter names. Lance reads the rows of such a filter alone, without scanning the column (pylance 15.0.0).
_ROWS_A_FILTER_NAMES: Final = 10_000


class Rows(BaseModel):
    """The live rows of some fragments, and what of them to compare."""

    model_config = ConfigDict(frozen=True)

    dataset: InstanceOf[lance.LanceDataset]
    fragment_ids: set[int]
    #: The columns by name, or an expression for each name. A stable row id is always compared too.
    columns: list[str] | dict[str, str]
    #: The stable row ids to read of those fragments. `None` reads every live row.
    only: InstanceOf[np.ndarray] | None = None


class Comparison(BaseModel):
    """Whether two sides hold the same rows equally often, and how many rows each holds."""

    model_config = ConfigDict(frozen=True)

    same: bool
    before: int
    after: int


class _Sum(BaseModel):
    model_config = ConfigDict(frozen=True)

    rows: int
    lanes: tuple[int, ...]


def compared(before: Rows, after: Rows) -> Comparison:
    """Compare the rows of two sides, whatever their order. Both name their columns in one order.

    Each side is a sum of one digest a row. The digests take a random key that is drawn here and never told, so a writer
    cannot choose other rows whose digests add up to the same sum. Without the key it could, and the sums would prove nothing.

    Raises:
        InvalidInputError: A column has an Arrow type the encoding does not cover.
    """
    key = secrets.token_bytes(_DIGEST_SIZE)
    one, other = _sum(before, key), _sum(after, key)
    return Comparison(same=one == other, before=one.rows, after=other.rows)


def _sum(rows: Rows, key: bytes) -> _Sum:
    """The number of rows and the sum of their digests, in lanes of 64 bits that wrap."""
    fragments = [fragment for fragment in rows.dataset.get_fragments() if fragment.fragment_id in rows.fragment_ids]
    stable = rows.dataset.has_stable_row_ids
    keyed = hashlib.blake2b(key=key, digest_size=_DIGEST_SIZE)
    count, lanes = 0, np.zeros(_LANES, np.uint64)
    width = row_width(rows.dataset, rows.columns)
    # Naming every live row in filters takes far longer than reading them all.
    every = rows.only is None or len(rows.only) == sum(fragment.count_rows() for fragment in fragments)
    for only in _filters(None if every else rows.only) if fragments else []:
        scanner = rows.dataset.scanner(
            columns=rows.columns,
            filter=only,
            with_row_id=stable,
            fragments=fragments,
            blob_handling="all_binary",
            batch_size=rows_a_batch(width.plain + width.blobs),
            batch_readahead=2,
            fragment_readahead=1,
            io_buffer_size=_IO_BUFFER_BYTES,
        )
        for batch in scanner.to_batches():
            compared_columns = [*(["_rowid"] if stable else []), *rows.columns]
            digests = bytearray()
            for row in encoded_rows([batch.column(name) for name in compared_columns], batch.num_rows).to_pylist():
                digest = keyed.copy()
                digest.update(row)
                digests += digest.digest()
            lanes += np.frombuffer(digests, np.uint64).reshape(-1, _LANES).sum(axis=0, dtype=np.uint64)
            count += batch.num_rows
    return _Sum(rows=count, lanes=tuple(lanes.tolist()))


def _filters(rows: npt.NDArray[np.uint64] | None) -> list[str | None]:
    if rows is None:
        return [None]
    parts = [rows[at : at + _ROWS_A_FILTER_NAMES] for at in range(0, len(rows), _ROWS_A_FILTER_NAMES)]
    return [f"_rowid IN ({', '.join(map(str, part.tolist()))})" for part in parts]
