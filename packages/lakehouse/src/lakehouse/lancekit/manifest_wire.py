"""A strict reader of the protobuf bytes of a Lance manifest, for the fields pylance does not expose.

A message that ends early is an error. Answering with what was read so far could give feature flags of 0, which every
check accepts.
"""

from typing import Final


__all__ = [
    "ManifestWireError",
    "encode_varint",
    "fields",
    "next_field",
    "read_varint",
    "varint_field",
]


class ManifestWireError(ValueError):
    """A protobuf message that does not parse."""


_VARINT: Final = 0
_LENGTH_DELIMITED: Final = 2

#: The widths of the fixed-width wire types. The remaining types are not in proto3.
_FIXED_WIDTHS: Final = frozendict({1: 8, 5: 4})

#: A varint carries at most 64 bits, in ten bytes of seven.
_MAX_VARINT_SHIFT: Final = 63


def read_varint(buffer: bytes, at: int) -> tuple[int, int]:
    """The varint at offset `at`, and the offset after it.

    Raises:
        ManifestWireError: `buffer` ends inside the varint, or the varint is over 64 bits.
    """
    value, shift = 0, 0
    while True:
        if at >= len(buffer):
            raise ManifestWireError("a Lance protobuf message ends inside a varint")
        byte = buffer[at]
        value |= (byte & 0x7F) << shift
        # The tenth byte can hold seven bits where only one is left, so the length alone does not bound the value.
        if shift > _MAX_VARINT_SHIFT or value >> 64:
            raise ManifestWireError("a varint of a Lance protobuf message runs past 64 bits")
        at += 1
        if not byte & 0x80:
            return value, at
        shift += 7


def encode_varint(value: int) -> bytes:
    """`value` as a protobuf varint.

    Raises:
        ValueError: `value` is negative.
    """
    if value < 0:
        raise ValueError(f"a varint this library writes holds no negative value, not {value}")
    out = bytearray()
    while True:
        low, value = value & 0x7F, value >> 7
        if not value:
            out.append(low)
            return out.take_bytes()
        out.append(low | 0x80)


def next_field(message: bytes, at: int) -> tuple[int, int | bytes | None, int]:
    """The field whose key is at offset `at`: its number, its value and the offset after it.

    The value is an int for a varint, bytes for a length-delimited field, and `None` for a fixed-width one.

    Raises:
        ManifestWireError: The field runs past the message, or its wire type is not in proto3.
    """
    key, at = read_varint(message, at)
    number, wire = key >> 3, key & 0x7
    if wire == _VARINT:
        value, at = read_varint(message, at)
        return number, value, at
    if wire == _LENGTH_DELIMITED:
        length, at = read_varint(message, at)
        return number, message[at : _within(message, at + length)], at + length
    if wire in _FIXED_WIDTHS:
        return number, None, _within(message, at + _FIXED_WIDTHS[wire])
    raise ManifestWireError(f"a Lance protobuf message carries wire type {wire}, which proto3 does not")


def _within(message: bytes, end: int) -> int:
    if end > len(message):
        raise ManifestWireError("a Lance protobuf message ends inside a field")
    return end


def fields(message: bytes) -> list[tuple[int, int | bytes]]:
    """The number and value of every top-level field, in order. Fixed-width fields are left out.

    Raises:
        ManifestWireError: `message` does not parse.
    """
    at = 0
    found: list[tuple[int, int | bytes]] = []
    while at < len(message):
        number, value, at = next_field(message, at)
        if value is not None:
            found.append((number, value))
    return found


def varint_field(message: bytes, number: int) -> int | None:
    """The value of the top-level varint field `number`, or `None` when it is absent, which proto3 writes for zero.

    Raises:
        ManifestWireError: `message` does not parse.
    """
    found = None
    for field, value in fields(message):
        if field == number and isinstance(value, int):
            found = value
    return found
