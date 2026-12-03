"""The ``object_id`` the ``dir`` namespace keys a name's ``__manifest`` row by: the one place a lakehouse process spells or
reads one.

``lance_docs/ns_catalog/catalog/dir/index.md`` § Manifest Table Schema joins a name's segments with ``$``. pylance 15.0.0
first escapes each segment's ``%`` as ``%25`` and its ``$`` as ``%24`` (lance PR #10492), so a segment holding either
keeps its boundaries; the page does not say so. Measured on pylance 15.0.0 (2026-12-03): the table ``["w%x", "p%"]`` is
the row ``w%25x$p%25``, ``pct%25`` is ``pct%2525``, and every other character (``/``, a space, ``#``, non-ASCII) is kept as
written; the namespace's own listings and describes answer the plain names. A reader that compares a row's ``object_id``
with a catalog id therefore misses every name holding ``%``.
"""

import re
from collections.abc import Sequence
from typing import Final


__all__ = ["catalog_id", "manifest_object_id"]


#: What ``dir/index.md`` § Manifest Table Schema joins a row's segments with; a catalog id is joined with the same ``$``.
_JOIN: Final = "$"
_ESCAPES: Final = frozendict({"%": "%25", _JOIN: "%24"})
_ESCAPED: Final = re.compile("|".join(re.escape(escaped) for escaped in _ESCAPES.values()))
_UNESCAPED: Final = frozendict({escaped: plain for plain, escaped in _ESCAPES.items()})


def manifest_object_id(segments: Sequence[str]) -> str:
    """The ``object_id`` of the row the backend keeps for the name ``segments``."""
    return _JOIN.join("".join(_ESCAPES.get(char, char) for char in segment) for segment in segments)


def catalog_id(object_id: str) -> str:
    """The catalog's id (``a$b``) of the name the row ``object_id`` keys.

    A segment holding ``$`` has no catalog id, since the catalog's doors split a name on it; no door makes one.
    """
    return _JOIN.join(_ESCAPED.sub(lambda escaped: _UNESCAPED[escaped.group()], segment) for segment in object_id.split(_JOIN))
