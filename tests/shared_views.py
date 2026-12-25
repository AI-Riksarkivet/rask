"""Rows that all name the same bytes. pyarrow's own builders write a value once per row, so the views are repeated by hand."""

import pyarrow as pa


#: The bytes of one view in Arrow's layout: its length, a prefix, and where its bytes lie.
_VIEW_BYTES = 16


def shared_views(text: str, rows: int) -> pa.Array:
    """`rows` string views of the one `text`, which is over 12 bytes: a shorter one is held in the view itself."""
    _, view, held = pa.array([text], pa.string_view()).buffers()
    return pa.Array.from_buffers(pa.string_view(), rows, [None, pa.py_buffer(view.to_pybytes()[:_VIEW_BYTES] * rows), held])
