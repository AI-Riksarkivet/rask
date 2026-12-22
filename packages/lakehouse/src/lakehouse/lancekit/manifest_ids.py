"""The `object_id` that names a table or namespace in a root's `__manifest` index.

It joins the name's segments with `$` (`lance_docs/ns_catalog/catalog/dir/index.md`, Manifest Table Schema). pylance 15.0.0
first escapes `%` as `%25` and `$` as `%24` in each segment, which that page does not say, so an `object_id` compared
directly with a catalog id misses every name that holds `%`.
"""

import re
from collections.abc import Sequence
from typing import Final


__all__ = ["catalog_id", "manifest_object_id"]


_JOIN: Final = "$"
_ESCAPES: Final = frozendict({"%": "%25", _JOIN: "%24"})
_ESCAPED: Final = re.compile("|".join(re.escape(escaped) for escaped in _ESCAPES.values()))
_UNESCAPED: Final = frozendict({escaped: plain for plain, escaped in _ESCAPES.items()})


def manifest_object_id(segments: Sequence[str]) -> str:
    """The `object_id` of the name `segments`."""
    return _JOIN.join("".join(_ESCAPES.get(char, char) for char in segment) for segment in segments)


def catalog_id(object_id: str) -> str:
    """The catalog's id (`a$b`) of an `object_id`. It is ambiguous for a segment that holds `$`, which no door creates."""
    return _JOIN.join(_ESCAPED.sub(lambda escaped: _UNESCAPED[escaped.group()], segment) for segment in object_id.split(_JOIN))
