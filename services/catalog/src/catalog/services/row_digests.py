"""A digest of each live row's values, to check that a `Rewrite` changes none.

A `Rewrite` must keep every row's values (`lance_docs/lance/format/table/transaction.md` § Rewrite), and a caller who may
only maintain a table can commit one, so a changed value must be caught here. Rows are matched by stable row id. Blobs are
read as bytes, because `compact_files` moves their descriptors.
"""

import hashlib
from collections.abc import Iterable
from typing import Final

import lance
import numpy as np
from pydantic import BaseModel, ConfigDict, InstanceOf

from catalog.core.value_bytes import encoded_rows


_DIGEST_SIZE: Final = 32
_DIGEST: Final = np.dtype(f"S{_DIGEST_SIZE}")

#: Rows a scan batch holds. Each batch keeps this many rows' blobs in memory.
_BATCH_ROWS: Final = 256

#: Bounds Lance's scan read-ahead, whose default held nearly twice the memory with no gain in time.
_IO_BUFFER_BYTES: Final = 16 * 1024 * 1024


class RowDigests(BaseModel):
    """The stable row id and the digest of each live row of some fragments, ordered by row id."""

    model_config = ConfigDict(frozen=True)

    row_ids: InstanceOf[np.ndarray]
    digests: InstanceOf[np.ndarray]


def of_fragments(dataset: lance.LanceDataset, fragment_ids: Iterable[int], columns: list[str]) -> RowDigests:
    """The digests of the live rows of the fragments `fragment_ids`. Two results compare only for the same `columns` order.

    Raises:
        InvalidInputError: A column has an Arrow type the encoding does not cover.
    """
    wanted = set(fragment_ids)
    fragments = [fragment for fragment in dataset.get_fragments() if fragment.fragment_id in wanted]
    row_ids, digests = bytearray(), bytearray()
    if fragments:
        scanner = dataset.scanner(
            columns=columns,
            with_row_id=True,
            fragments=fragments,
            blob_handling="all_binary",
            batch_size=_BATCH_ROWS,
            batch_readahead=2,
            fragment_readahead=1,
            io_buffer_size=_IO_BUFFER_BYTES,
        )
        for batch in scanner.to_batches():
            # A view would keep the whole batch in memory, its blobs included.
            row_ids += batch.column("_rowid").to_numpy(zero_copy_only=False).astype(np.uint64).tobytes()
            rows = encoded_rows([batch.column(name) for name in columns], batch.num_rows)
            digests += b"".join(hashlib.blake2b(row, digest_size=_DIGEST_SIZE).digest() for row in rows.to_pylist())
    ids, values = np.frombuffer(row_ids, np.uint64), np.frombuffer(digests, _DIGEST)
    order = np.argsort(ids, kind="stable")
    return RowDigests(row_ids=ids[order], digests=values[order])
