"""Comparing storage locations that may be spelled differently.

One table's location comes in several spellings: the catalog percent-encodes it, a listing gives the decoded directory,
and a manifest leaves out the scheme. Always compare with the functions here. A comparison of the raw strings can silently
never match, or can place a path inside a root that it leaves through `..`.
"""

from urllib.parse import unquote_to_bytes


__all__ = [
    "decoded_path",
    "decoded_segments",
    "key_uri",
    "location_in_store",
    "location_within",
    "names_a_location",
    "normalise",
    "store_of",
]


def normalise(uri: str) -> str:
    """`uri` without its scheme and without slashes at either end. It decodes nothing; see `decoded_path`."""
    without_scheme = uri.split("://", 1)[-1]
    return without_scheme.strip("/")


#: Segments that name no place of their own. pylance resolves `<own>/../<other>` to the other table.
_NON_LOCATION_SEGMENTS = frozenset({"", ".", ".."})

#: Divides a path in a `file://` URL, so `<own>/x\..\..\<other>` opens the other table (pylance 13.0.0).
_BACKSLASH = "\\"

#: Starts a URI's query. The store keeps a segment holding one under another name than it decodes to.
_QUERY_DELIMITER = "?"


def _decoded_once(segment: str) -> str | None:
    """`segment` percent-decoded once, or `None` when the bytes are not UTF-8, which pylance refuses."""
    try:
        return unquote_to_bytes(segment).decode("utf-8")
    except UnicodeDecodeError:
        return None


def decoded_segments(uri: str) -> list[str] | None:
    """The segments of the path as pylance opens them, or `None` when `uri` names no location (`names_a_location`)."""
    path = normalise(uri)
    if not path:
        return None
    segments: list[str] = []
    for spelled in path.split("/"):
        segment = _decoded_once(spelled)
        if segment is None or segment in _NON_LOCATION_SEGMENTS or _QUERY_DELIMITER in segment:
            return None
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in segment):
            return None
        if _BACKSLASH in segment or segment.count("/") > spelled.count("/"):
            return None
        segments.append(segment)
    return segments


def decoded_path(uri: str) -> str:
    """The path `uri` names as pylance opens it, the form to compare and key a location in.

    A spelling that names no location is only normalised, so check `names_a_location` before trusting it.
    """
    segments = decoded_segments(uri)
    return normalise(uri) if segments is None else "/".join(segments)


def names_a_location(uri: str) -> bool:
    """Whether `uri` names exactly one place.

    pylance percent-decodes each segment once, then resolves `.` and `..` and drops tabs and line breaks. So a location is
    refused when a decoded segment is empty, `.` or `..`, is not UTF-8, or holds a control character, a `?`, a backslash
    or a `/` that was encoded. That refuses `<own>/%2e%2e/<other>`, which opens another table. Any other escape is
    accepted, because the catalog percent-encodes table names.
    """
    return decoded_segments(uri) is not None


def location_within(outer: str, inner: str) -> bool:
    """Whether `inner` is `outer` or lies beneath it, compared by decoded segment and without regard to the store.

    `False` when either names no location.
    """
    there, here = decoded_segments(outer), decoded_segments(inner)
    return there is not None and here is not None and here[: len(there)] == there


def store_of(uri: str) -> str:
    """The store a location is in: its scheme in lower case, or `file` for a bare path.

    Lance opens a base by the base's own scheme, not the table's, so a bare path declared by a table on S3 is on the local
    disk.
    """
    scheme, separator, _rest = uri.partition("://")
    return scheme.lower() if separator else "file"


def key_uri(store: str, key: str) -> str:
    """The URI of the decoded path `key` in `store`, spelled so that `decoded_path` gives `key` back.

    A `%` in `key` is part of a name and is escaped. A local path becomes a `file://` URI, because pylance opens a bare path
    without decoding it.
    """
    return f"{store}://{'/' if store == 'file' else ''}{key.replace('%', '%25')}"


def location_in_store(outer: str, inner: str) -> bool:
    """`location_within`, and both in the same store."""
    return store_of(outer) == store_of(inner) and location_within(outer, inner)
