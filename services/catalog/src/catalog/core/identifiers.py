"""Splitting a `$`-delimited object identifier into segments, and the rule a segment must meet to be a name.

The delimiter alone is the root namespace. To join segments again, use `lakehouse.governed.fga_ids.canonical_object_id`.
"""

import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Final
from uuid import uuid4

from lance_namespace import InvalidInputError

from catalog.core.display_text import why_not_displayable
from lakehouse.naming import CATALOG_DELIMITER, UUID_PROPERTY


#: The 8-4-4-4-12 hex spelling of a uuid, in either case.
_UUID_SPELLING: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def with_minted_uuid(properties: Mapping[str, str] | None) -> dict[str, str]:
    """A new namespace's `properties` with a fresh uuid, which replaces one the caller sent."""
    return {**(properties or {}), UUID_PROPERTY: str(uuid4())}


def is_spelled_as_a_uuid(segment: str) -> bool:
    """Whether a path segment is a uuid, which is how the catalog names the directory of a table it creates."""
    return _UUID_SPELLING.fullmatch(segment) is not None


#: The number of segments, the warehouse's included, at which a namespace is refused: the deepest one has one fewer.
#:
#: OpenFGA answers a metadata check on a namespace with 25 levels beneath it with an error (measured on 1.18.3 at its
#: default limit), and metadata reads then answer 503 for users of the whole warehouse. The table listing, the cascade's walk
#: and the create check must all compare with `>=`, or the tables of the deepest namespace would be listed by nothing and
#: left behind by a cascade.
MAX_NAMESPACE_DEPTH = 9


#: The most characters a name holds.
MAX_NAME_LENGTH: Final = 255

#: The most bytes of UTF-8 an identifier holds, its names joined by the delimiter. Two btree indexes key on it, and
#: Postgres refuses an index row above 2,704 bytes on its 8 kB page; the row adds up to 44 bytes to the name.
MAX_IDENTIFIER_BYTES: Final = 2048

#: The characters no name holds: the delimiter; `+`, which the catalog reads in a path as a space, because pylance's REST
#: client sends a space that way; and `/`, which a path segment cannot carry.
_HELD_BY_NO_NAME: Final = (CATALOG_DELIMITER, "+", "/")


def require_names(segments: Sequence[str]) -> None:
    """Refuse an identifier with a segment that is not a name.

    A name is Unicode NFC text of 1 to `MAX_NAME_LENGTH` characters. It holds no `$`, `+`, `/` or control character, and
    does not begin or end with whitespace. Names compare exactly, case included. One that is not in NFC is refused,
    because normalizing it would answer the client with a name it never sent. Any other character is allowed, since a name
    never reaches a storage key, a credential's policy or an OpenFGA object (ADR 0173).

    Raises:
        InvalidInputError: A segment is not a name, or the identifier is longer than `MAX_IDENTIFIER_BYTES`.
    """
    for segment in segments:
        if (why := _why_not_a_name(segment)) is not None:
            raise InvalidInputError(f"identifier segment {segment!r} is not a name: {why}")
    if (size := len(CATALOG_DELIMITER.join(segments).encode())) > MAX_IDENTIFIER_BYTES:
        raise InvalidInputError(
            f"an identifier holds at most {MAX_IDENTIFIER_BYTES} bytes of UTF-8, its names joined by {CATALOG_DELIMITER!r}, and this one holds {size}"
        )


def require_new_name(segments: Sequence[str]) -> None:
    """Refuse an identifier no object may be created under.

    Its last segment, the name being given, must also be displayable (`catalog.core.display_text`). Do not call this on a
    lookup, or an existing object with such a name could not be reached.

    Raises:
        InvalidInputError: A segment is not a name, or the last one cannot be displayed as written.
    """
    require_names(segments)
    if (why := why_not_displayable(segments[-1])) is not None:
        raise InvalidInputError(f"identifier segment {segments[-1]!r} is not a name: {why}")


def _why_not_a_name(segment: str) -> str | None:
    """Why `segment` is not a name, or `None` when it is one."""
    if not segment:
        return "a name holds at least one character"
    if len(segment) > MAX_NAME_LENGTH:
        return f"a name holds at most {MAX_NAME_LENGTH} characters, and this one holds {len(segment)}"
    if not unicodedata.is_normalized("NFC", segment):
        return "a name is in Unicode NFC, and the catalog does not normalize one"
    if held := [char for char in _HELD_BY_NO_NAME if char in segment]:
        return f"a name holds no {' or '.join(repr(char) for char in held)}"
    if any(unicodedata.category(char) == "Cc" for char in segment):
        return "a name holds no control character"
    if segment != segment.strip():
        return "a name neither begins nor ends with whitespace"
    return None


def parse_identifier(id_str: str) -> list[str]:
    """Split an identifier into its segments; an empty one, or the delimiter alone, is the root namespace, `[]`."""
    if not id_str or id_str == CATALOG_DELIMITER:
        return []
    return id_str.split(CATALOG_DELIMITER)


def warehouse_of(id_str: str) -> str:
    """The warehouse of an identifier, which is its first segment; empty for the root namespace."""
    return id_str.partition(CATALOG_DELIMITER)[0]


def rename_destination(source: Sequence[str], new_namespace_id: Sequence[str] | None, new_table_name: str) -> list[str]:
    """The identifier a rename gives table `source`, which stays in its namespace when `new_namespace_id` is absent."""
    return [*(new_namespace_id or source[:-1]), new_table_name]


def transaction_table(segments: list[str]) -> list[str]:
    """The table of a transaction id `<table id>$<transaction>`, where the last segment is a transaction uuid or a version.

    Raises:
        InvalidInputError: The id has fewer than two segments.
    """
    if len(segments) < 2:
        raise InvalidInputError(
            f"transaction id {CATALOG_DELIMITER.join(segments)!r} names no table: a transaction is <table id>{CATALOG_DELIMITER}<transaction>"
        )
    return segments[:-1]


def reconcile_body_id(path_segments: list[str], body_id: list[str] | None) -> list[str]:
    """The path's identifier, once the body's `id` is absent, empty or equal to it.

    The request was authorized on the path's identifier, so a different one in the body is never used.

    Raises:
        InvalidInputError: The two differ.
    """
    if body_id and body_id != path_segments:
        raise InvalidInputError(f"request body id {body_id!r} does not match the path identifier {path_segments!r}")
    return path_segments
