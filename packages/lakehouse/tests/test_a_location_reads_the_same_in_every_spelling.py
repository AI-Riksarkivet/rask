"""Every spelling of one location decodes to one path, and a segment that names no place makes the location name none.

The catalog records a location percent-encoded and the store lists it decoded, and a manifest states it with a leading
slash where the caller holds the store's scheme, so a base-reference verdict compares :func:`decoded_path` only.
"""

from urllib.parse import quote

from hypothesis import given
from hypothesis import strategies as st

from lakehouse.lancekit.base_refs import decoded_path, decoded_segments


#: A segment a location can hold: printable text with no `/`, `\\`, `?` or `%`, and not `.` or `..`. `%` is left out so
#: the written spelling decodes to itself.
segment = st.text(
    st.characters(codec="utf-8", categories=["L", "N", "P", "S", "Zs"], exclude_characters="/\\?%"),
    min_size=1,
    max_size=12,
).filter(lambda text: text not in {".", ".."})
segments = st.lists(segment, min_size=1, max_size=5)
prefixes = st.sampled_from(["s3://", "/", "", "file:///"])


@given(segments, prefixes, prefixes)
def test_a_location_spelled_encoded_or_as_written_decodes_to_its_segments(path: list[str], encoded_at: str, written_at: str) -> None:
    encoded = encoded_at + "/".join(quote(part, safe="") for part in path)
    written = written_at + "/".join(path)

    assert decoded_path(encoded) == decoded_path(written) == "/".join(path)


@given(segments, st.sampled_from(["..", ".", "a\\b", "a%5Cb", "a?b", "a%3Fb", "a%2Fb", "%FF"]), st.data())
def test_a_segment_that_names_no_place_leaves_the_location_naming_none(path: list[str], nowhere: str, data: st.DataObject) -> None:
    at = data.draw(st.integers(min_value=0, max_value=len(path)))
    spelled = "s3://" + "/".join([*path[:at], nowhere, *path[at:]])

    assert decoded_segments(spelled) is None
