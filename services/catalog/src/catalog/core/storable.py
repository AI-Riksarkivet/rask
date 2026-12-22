"""What the stores behind the catalog can hold of a request's text and integers.

Postgres keeps no NUL character in `text` or `jsonb`, and a lone surrogate has no UTF-8 form, which Postgres, Lance
and OpenFGA are all sent. A version, a sequence or a count is a signed 64-bit integer to Postgres and to pylance.
"""

from typing import Final


__all__ = ["MAX_INTEGER", "why_not_storable"]

#: The largest integer the stores hold; the smallest is `-MAX_INTEGER - 1`.
MAX_INTEGER: Final = 2**63 - 1


def why_not_storable(value: object) -> str | None:
    """Why the parsed JSON `value` holds what no store can keep, at any depth and in an object's keys, or `None`.

    It keeps a list of what is left and does not recurse, since a body may nest deeper than Python's call stack.
    """
    left = [value]
    while left:
        item = left.pop()
        if isinstance(item, str):
            if (why := _why_not_text(item)) is not None:
                return why
        elif isinstance(item, int):
            if not -MAX_INTEGER - 1 <= item <= MAX_INTEGER:
                return "it holds an integer past 64 bits"
        elif isinstance(item, list):
            left.extend(item)
        elif isinstance(item, dict):
            left.extend(item)
            left.extend(item.values())
    return None


def _why_not_text(text: str) -> str | None:
    if "\0" in text:
        return "it holds a NUL character"
    if text.isascii():
        return None
    try:
        text.encode()
    except UnicodeEncodeError:
        return "it holds a lone surrogate, which is no character"
    return None
