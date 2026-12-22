"""The token a projected file holds, read each time it is sent.

The kubelet replaces the file before the token expires, so a copy kept by the process would go stale.
"""

from pathlib import Path


class EmptyTokenFileError(OSError):
    """The projected file is there and holds no token."""


def read_token_file(path: str | Path) -> str:
    """The token `path` holds now, without the whitespace around it.

    Raises:
        OSError: The file could not be read; `EmptyTokenFileError` when it holds nothing.
        UnicodeError: The file holds bytes that are no text.
    """
    token = Path(path).read_text(encoding="utf-8").strip()
    if not token:
        raise EmptyTokenFileError(f"the token file {path} is empty")
    return token


__all__ = [
    "EmptyTokenFileError",
    "read_token_file",
]
