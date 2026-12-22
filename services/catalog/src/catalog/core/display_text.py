"""The rule for text one person writes and others are shown: names, labels, and a principal's name and email.

A control character, a bidirectional control or an invisible character lets its writer spoof what a reader sees. The text
must also be in Unicode NFC, or two spellings of one text would look alike and compare unequal.
"""

import unicodedata
from typing import Final


__all__ = ["why_not_displayable"]

#: Embeddings and overrides (U+202A to U+202E), isolates (U+2066 to U+2069) and marks (U+200E, U+200F, U+061C).
_BIDI_CONTROLS: Final = frozenset({*map(chr, range(0x202A, 0x202F)), *map(chr, range(0x2066, 0x206A)), "\u200e", "\u200f", "\u061c"})

#: Unicode's `Default_Ignorable_Code_Point`s, the line and paragraph separators and the interlinear annotation marks.
#: Allowed, because writing needs them: the zero-width joiner and non-joiner (U+200C, U+200D), which Persian and Indic text
#: use, and the variation selectors, which choose a glyph.
_INVISIBLE: Final = frozenset(
    chr(point)
    for points in (
        (0x00AD, 0x034F, 0x180E, 0x200B, 0x2028, 0x2029, 0x3164, 0xFEFF, 0xFFA0),
        range(0x115F, 0x1161),
        range(0x17B4, 0x17B6),
        range(0x2060, 0x2066),
        range(0x206A, 0x2070),
        range(0xFFF0, 0xFFFC),
        range(0x1BCA0, 0x1BCA4),
        range(0x1D173, 0x1D17B),
        range(0xE0000, 0xE0100),
        range(0xE01F0, 0xE1000),
    )
    for point in points
)


def why_not_displayable(text: str) -> str | None:
    """Why `text` cannot be shown as written, or `None` when it can."""
    if not unicodedata.is_normalized("NFC", text):
        return "it is not in Unicode NFC, and the catalog does not normalize it"
    if any(unicodedata.category(char) == "Cc" for char in text):
        return "it holds a control character"
    if any(char in _BIDI_CONTROLS for char in text):
        return "it holds a bidirectional control character"
    if any(char in _INVISIBLE for char in text):
        return "it holds an invisible character"
    return None
