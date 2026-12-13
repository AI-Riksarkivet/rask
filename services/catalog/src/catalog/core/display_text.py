"""Text a person writes that every reader renders: a label's value, its allowed values and its description, and the name
and email a principal's own token gave its profile.

Such text reaches the console and every event consumer as it was written, so a character that moves or hides what is
shown around it lets its writer spoof what a reader sees: a newline or an ANSI escape (a control character, Unicode
category Cc) and the bidirectional controls that reorder a line (U+202A to U+202E, U+2066 to U+2069, U+200E, U+200F and
U+061C, which are format characters, category Cf, and so not Cc). It is held to Unicode NFC as a name is (ADR 0173 §4):
two spellings of one text would otherwise compare unequal, and the catalog keeps what it was sent rather than
normalizing it.
"""

import unicodedata
from typing import Final


__all__ = ["BIDI_CONTROLS", "why_not_displayable"]

#: The bidirectional formatting characters: the embeddings and overrides (U+202A to U+202E), the isolates (U+2066 to
#: U+2069) and the marks (U+200E, U+200F, U+061C).
BIDI_CONTROLS: Final = frozenset({*map(chr, range(0x202A, 0x202F)), *map(chr, range(0x2066, 0x206A)), "\u200e", "\u200f", "\u061c"})


def why_not_displayable(text: str) -> str | None:
    """Why ``text`` cannot be shown as written, or ``None`` when it can."""
    if not unicodedata.is_normalized("NFC", text):
        return "it is not in Unicode NFC, and the catalog does not normalize it"
    if any(unicodedata.category(char) == "Cc" for char in text):
        return "it holds a control character"
    if any(char in BIDI_CONTROLS for char in text):
        return "it holds a bidirectional control character"
    return None
