"""Reads and edits the bytes of a Lance manifest file, for the fields pylance does not expose.

The field numbers are those of Lance's `protos/table.proto` and `protos/transaction.proto` (v13.0.0). A manifest that does
not parse is refused as the caller's input, since the bytes come from a client's staged commit.
"""

import secrets
import struct
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final
from uuid import UUID

from lance_namespace import InvalidInputError
from pydantic import BaseModel, ConfigDict

from lakehouse.lancekit import manifest_wire
from lakehouse.naming import is_canonical_uuid


if TYPE_CHECKING:
    from collections.abc import Generator


#: Lance's own detached commits have the top bit set too (`_versions/d<id>.manifest`).
_DETACHED_BIT: Final = 1 << 63


def detached_id() -> int:
    """A fresh detached version id, which is never one of the table's version numbers."""
    return _DETACHED_BIT | secrets.randbits(62)


#: A manifest file ends `<u64 offset of the Manifest message> <u16 major> <u16 minor> LANC`, and the message at that
#: offset is `<u32 length> <protobuf>`.
_MAGIC: Final = b"LANC"
_FOOTER: Final = struct.Struct("<QHH4s")
_LENGTH: Final = struct.Struct("<I")


#: `uint64 version` of `message Manifest`.
VERSION_FIELD: Final = 3

#: `optional uint64 index_section` of `message Manifest`: the file offset of the indices, stored as
#: `<u32 length><IndexSection>`.
INDEX_SECTION_FIELD: Final = 6

#: `string transaction_file` of `message Manifest`: the name of the version's file under `_transactions/`. The number is
#: measured on pylance 15.0.0; `lance_docs/` does not give it.
TRANSACTION_FILE_FIELD: Final = 12

#: `optional uint32 max_fragment_id` of `message Manifest`.
MAX_FRAGMENT_ID_FIELD: Final = 11

#: `uint64 next_row_id` of `message Manifest`: the first stable row id not yet assigned. No Lance operation lowers it.
NEXT_ROW_ID_FIELD: Final = 14

#: `optional uint64 transaction_section` of `message Manifest`: the file offset of the inline transaction, stored as
#: `<u32 length><Transaction>`. An offset of 0 is written, so only an absent field means there is none.
TRANSACTION_SECTION_FIELD: Final = 23

#: The older field for the same offset, which pylance 13 writes in place of field 23.
DEPRECATED_TRANSACTION_SECTION_FIELD: Final = 21

#: The operations of a `Transaction` pylance models no class for, by field number. `CompositeOperation` (116) is not one of
#: them: pylance 15.0.0 refuses to open its manifest, in an error that names it.
UNMODELLED_OPERATIONS: Final = frozendict({107: "ReserveFragments", 114: "UpdateBases"})

#: The field numbers of a transaction's operation; its other fields lie below.
_OPERATION_FIELDS: Final = range(100, 200)


@contextmanager
def _parsed() -> Generator[None]:
    """Refuse a message that does not parse as the caller's input.

    Raises:
        InvalidInputError: The message ends inside a field or holds an unknown wire type.
    """
    try:
        yield
    except manifest_wire.ManifestWireError as exc:
        raise InvalidInputError(f"the manifest does not parse: {exc}") from exc


def _with_version_field(message: bytes, version: int) -> bytes:
    """`message` with its version field set to `version` and every other field kept byte for byte.

    Raises:
        InvalidInputError: `message` does not parse.
    """
    out, at, written = bytearray(), 0, False
    while at < len(message):
        start = at
        with _parsed():
            number, value, at = manifest_wire.next_field(message, at)
        if number == VERSION_FIELD and isinstance(value, int):
            out += manifest_wire.encode_varint(VERSION_FIELD << 3) + manifest_wire.encode_varint(version)
            written = True
        else:
            out += message[start:at]
    if not written:
        out += manifest_wire.encode_varint(VERSION_FIELD << 3) + manifest_wire.encode_varint(version)
    return out.take_bytes()


def with_manifest_version(manifest: bytes, version: int) -> bytes:
    """The manifest file `manifest` with its version set to `version`.

    The sections before the Manifest message keep their bytes, because the message addresses them by absolute offset.

    Raises:
        InvalidInputError: `manifest` is not a Lance manifest.
    """
    if len(manifest) < _FOOTER.size or manifest[-4:] != _MAGIC:
        raise InvalidInputError("the staged manifest is not a Lance manifest (no LANC footer)")
    offset, major, minor, _ = _FOOTER.unpack(manifest[-_FOOTER.size :])
    body = _with_version_field(_length_prefixed(manifest, offset, section="Manifest message"), version)
    return manifest[:offset] + _LENGTH.pack(len(body)) + body + _FOOTER.pack(offset, major, minor, _MAGIC)


def _fields(message: bytes) -> list[tuple[int, int | bytes]]:
    """The top-level varint and length-delimited fields of `message`, in order.

    Raises:
        InvalidInputError: `message` does not parse.
    """
    with _parsed():
        return manifest_wire.fields(message)


def varint_field(message: bytes, number: int) -> int | None:
    """The value of top-level varint field `number`, or `None` when it is absent, which in proto3 may mean zero.

    Raises:
        InvalidInputError: `message` does not parse.
    """
    with _parsed():
        return manifest_wire.varint_field(message, number)


#: `google.protobuf.Timestamp timestamp` of `message Manifest`: when the version was committed.
TIMESTAMP_FIELD: Final = 7


def commit_time(message: bytes) -> datetime | None:
    """When the version of this `Manifest` message was committed, in UTC; `None` when it records no time."""
    stamp = next((value for field, value in _fields(message) if field == TIMESTAMP_FIELD and isinstance(value, bytes)), None)
    if stamp is None:
        return None
    parts = {field: value for field, value in _fields(stamp) if isinstance(value, int)}
    return datetime.fromtimestamp(parts.get(1, 0), tz=UTC) + timedelta(microseconds=parts.get(2, 0) // 1000)


def transaction_uuid(manifest: bytes) -> str:
    """The uuid of the transaction that made the version `manifest` describes.

    It is read from the name of the transaction's file, `{read_version}-{uuid}.txn`
    (`lance_docs/lance/format/table/layout.md`, Transaction Files).

    Raises:
        InvalidInputError: `manifest` is not a Lance manifest, or names no such file.
    """
    named = next((value for field, value in _fields(manifest_message(manifest)) if field == TRANSACTION_FILE_FIELD and isinstance(value, bytes)), b"")
    found = named.decode(errors="replace").removesuffix(".txn").partition("-")[2]
    if not is_canonical_uuid(found):
        raise InvalidInputError("the manifest names no transaction file")
    return found


def transaction_section(manifest: bytes) -> bytes | None:
    """The `Transaction` message `manifest` carries inline, or `None` when it carries none.

    Raises:
        InvalidInputError: `manifest` is not a Lance manifest, or the section lies outside it.
    """
    message = manifest_message(manifest)
    offset = varint_field(message, TRANSACTION_SECTION_FIELD)
    if offset is None:
        offset = varint_field(message, DEPRECATED_TRANSACTION_SECTION_FIELD)
    if offset is None:
        return None
    return _length_prefixed(manifest, offset, section="transaction section")


def index_section(manifest: bytes) -> bytes | None:
    """The section of `manifest` that lists the version's indices, or `None` when it has none.

    Raises:
        InvalidInputError: `manifest` is not a Lance manifest, or the section lies outside it.
    """
    offset = varint_field(manifest_message(manifest), INDEX_SECTION_FIELD)
    return None if offset is None else _length_prefixed(manifest, offset, section="index section")


class IndexEntry(BaseModel):
    """One index segment as an index section lists it."""

    model_config = ConfigDict(frozen=True)

    uuid: str
    name: str = ""
    #: The type of its details, `""` when an older Lance wrote none.
    type_url: str = ""
    #: 0 when the entry states none.
    index_version: int = 0
    #: `None` for a segment under the table's own `_indices/`.
    base_id: int | None = None
    #: Its files by name with their sizes. Empty when an older Lance wrote none.
    files: dict[str, int] = {}
    fragment_bitmap: bytes | None = None
    #: Every field but the version, the files and the bitmap, as the entry has it.
    rest: bytes


#: The fields of `message IndexMetadata`, and of the messages in it, measured on pylance 15.0.0.
_UUID_FIELD: Final = 1
_NAME_FIELD: Final = 3
_BITMAP_FIELD: Final = 5
_DETAILS_FIELD: Final = 6
_INDEX_VERSION_FIELD: Final = 7
_BASE_ID_FIELD: Final = 9
_FILES_FIELD: Final = 10
_COMPARED_APART: Final = frozenset({_BITMAP_FIELD, _INDEX_VERSION_FIELD, _FILES_FIELD})

#: What a `UUID` message opens with: its one field, of 16 bytes.
_UUID_VALUE: Final = b"\x0a\x10"


def index_entries(section: bytes) -> list[IndexEntry]:
    """The segments that an index section lists.

    Raises:
        InvalidInputError: The section does not parse, or a segment has no uuid or more than one.
    """
    return [_index_entry(entry) for number, entry in _fields(section) if number == 1 and isinstance(entry, bytes)]


def _index_entry(entry: bytes) -> IndexEntry:
    fields = _fields(entry)
    uuids = [value for number, value in fields if number == _UUID_FIELD]
    if len(uuids) != 1 or not isinstance(uuids[0], bytes) or len(uuids[0]) != 18 or not uuids[0].startswith(_UUID_VALUE):
        raise InvalidInputError("the manifest lists an index segment that does not have one uuid")
    bitmaps = [value for number, value in fields if number == _BITMAP_FIELD and isinstance(value, bytes)]
    details = [value for number, value in fields if number == _DETAILS_FIELD and isinstance(value, bytes)]
    files = [value for number, value in fields if number == _FILES_FIELD and isinstance(value, bytes)]
    return IndexEntry(
        uuid=str(UUID(bytes=uuids[0][len(_UUID_VALUE) :])),
        name=_text(entry, _NAME_FIELD),
        type_url=_text(details[-1], 1) if details else "",
        index_version=varint_field(entry, _INDEX_VERSION_FIELD) or 0,
        base_id=varint_field(entry, _BASE_ID_FIELD),
        files={_text(file, 1): varint_field(file, 2) or 0 for file in files},
        fragment_bitmap=bitmaps[-1] if bitmaps else None,
        rest=_without(entry, _COMPARED_APART),
    )


def _text(message: bytes, number: int) -> str:
    """The value of the top-level string field `number`, `""` when it is absent."""
    found = [value for field, value in _fields(message) if field == number and isinstance(value, bytes)]
    return found[-1].decode(errors="replace") if found else ""


def _without(message: bytes, numbers: frozenset[int]) -> bytes:
    """The bytes of every top-level field of `message` but those of `numbers`."""
    at, kept = 0, bytearray()
    while at < len(message):
        start = at
        with _parsed():
            number, _, at = manifest_wire.next_field(message, at)
        if number not in numbers:
            kept += message[start:at]
    return kept.take_bytes()


def operation_name(transaction: bytes) -> str | None:
    """The name of the operation in a `Transaction` message when pylance models no class for it, else `None`."""
    numbers = {field for field, _ in _fields(transaction) if field in _OPERATION_FIELDS}
    if len(numbers) != 1:
        return None
    (number,) = numbers
    return UNMODELLED_OPERATIONS.get(number)


def manifest_message(manifest: bytes) -> bytes:
    """The `Manifest` protobuf message in the manifest file `manifest`.

    Raises:
        InvalidInputError: `manifest` is not a Lance manifest, or its footer points outside it.
    """
    if len(manifest) < _FOOTER.size or manifest[-4:] != _MAGIC:
        raise InvalidInputError("not a Lance manifest (no LANC footer)")
    return _length_prefixed(manifest, _FOOTER.unpack(manifest[-_FOOTER.size :])[0], section="Manifest message")


def _length_prefixed(manifest: bytes, offset: int, *, section: str) -> bytes:
    """The bytes of the `<u32 length><bytes>` section at `offset`.

    Raises:
        InvalidInputError: The section begins or ends past the file's footer.
    """
    body_end = len(manifest) - _FOOTER.size
    if offset + _LENGTH.size > body_end:
        raise InvalidInputError(f"the manifest's {section} points outside the file")
    (length,) = _LENGTH.unpack_from(manifest, offset)
    start = offset + _LENGTH.size
    if start + length > body_end:
        raise InvalidInputError(f"the manifest's {section} runs past the file")
    return manifest[start : start + length]
