"""The manifest wire's varint codec reads back what it writes, and refuses a varint cut short or past 64 bits.

A Lance manifest's fields and the length inside Dex's subject are both read with :func:`read_varint` and written with
:func:`encode_varint`, so the two must agree on every value a uint64 holds.
"""

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from lakehouse.lancekit.manifest_wire import ManifestWireError, encode_varint, read_varint


uint64 = st.integers(min_value=0, max_value=2**64 - 1)


@given(uint64, st.binary(max_size=16))
def test_a_varint_reads_back_the_value_and_stops_where_it_ends(value: int, after: bytes) -> None:
    written = encode_varint(value)

    assert read_varint(written + after, 0) == (value, len(written))


@given(st.integers(min_value=2**64, max_value=2**80))
@example(2**64)  # ten bytes, as long as a uint64's longest varint
def test_a_varint_past_64_bits_is_refused(value: int) -> None:
    with pytest.raises(ManifestWireError, match="past 64 bits"):
        read_varint(encode_varint(value), 0)


@given(st.integers(min_value=2**7, max_value=2**64 - 1), st.data())
def test_a_varint_the_buffer_cuts_short_is_refused(value: int, data: st.DataObject) -> None:
    written = encode_varint(value)
    cut = data.draw(st.integers(min_value=0, max_value=len(written) - 1))

    with pytest.raises(ManifestWireError, match="ends inside a varint"):
        read_varint(written[:cut], 0)
