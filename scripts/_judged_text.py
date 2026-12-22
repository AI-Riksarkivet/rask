"""How the lints that refuse a name read a file, so that no spelling hides the name from them.

A byte that is not UTF-8, an invisible character, a look-alike letter, a hyphen or a line wrap inside the name all still
match.
"""

import re
import unicodedata
from pathlib import Path


#: Cyrillic and Greek letters that look Latin. NFKC leaves them as they are.
LOOKALIKES = str.maketrans(
    "аАВеЕіІјЈКМНоОрРсСТуХхѕЅԁһӏαΑΒεΕηΗιΙκΚΜνΝοΟρΡτΤυΥχΧ",
    "aABeEiIjJKMHoOpPcCTyXxsSdhlaABeEnHiIkKMvNoOpPtTuYxX",
)
#: What may stand between two letters of a name: a hyphen, an underscore, a dot, or a line break and a comment marker.
JOINER = r"(?:[-_.]|-?[ \t]*\r?\n[ \t]*(?:#+|//+|/?\*+|--|;+)?[ \t]*)?"


def judged_text(path: Path) -> str | None:
    """The file's text folded to one spelling, or None when git lists it and it is not on disk."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    text = unicodedata.normalize("NFKC", raw.decode("utf-8", errors="replace"))
    return "".join(char for char in text if unicodedata.category(char) != "Cf").translate(LOOKALIKES)


def spelled(name: str) -> str:
    """A pattern for `name` with `JOINER` allowed between any two of its letters."""
    return JOINER.join(re.escape(char) for char in name if char.isalnum())


def line_hits(name: str, text: str, found: re.Pattern[str]) -> list[str]:
    """Each match in `text` as `<name>:<line>: <match>`."""
    return [f"{name}:{text.count(chr(10), 0, match.start()) + 1}: {match.group(0)!r}" for match in found.finditer(text)]
