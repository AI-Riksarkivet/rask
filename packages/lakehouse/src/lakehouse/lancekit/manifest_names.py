"""The file names of manifests under `_versions/`.

- Committed, V1: `<version>.manifest`.
- Committed, V2: `<u64::MAX - version>.manifest` in 20 digits, so that a listing gives the latest version first
  (`lance_docs/lance/format/table/transaction.md`, Manifest Naming Schemes).
- Staged by a writer for the catalog to commit: `<either stem>.manifest-<uuid>`.
- Detached, the copy the catalog judges a commit on: `d<id>.manifest`.
"""

import re
from typing import Final


__all__ = [
    "U64_MAX",
    "committed_names",
    "committed_version",
    "detached_name",
    "is_detached",
    "staged_version",
]


U64_MAX: Final = (1 << 64) - 1

_V2_DIGITS: Final = 20
_DETACHED: Final = re.compile(r"d\d+\.manifest")
_STAGED: Final = re.compile(r"(?P<stem>\d+)\.manifest-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def committed_names(version: int) -> tuple[str, str]:
    """The names the committed manifest of `version` may have, V2 first."""
    return f"{U64_MAX - version:0{_V2_DIGITS}d}.manifest", f"{version}.manifest"


def _version_of(stem: str) -> int:
    return U64_MAX - int(stem) if len(stem) == _V2_DIGITS else int(stem)


def committed_version(path: str) -> int | None:
    """The version of a committed manifest, from its path; `None` for any other file, staged and detached ones included."""
    stem, dot, extension = path.rsplit("/", 1)[-1].partition(".")
    if dot != "." or extension != "manifest" or not stem.isdigit():
        return None
    return _version_of(stem)


def detached_name(manifest_id: int) -> str:
    """The file name of a detached manifest."""
    return f"d{manifest_id}.manifest"


def is_detached(path: str) -> bool:
    """Whether the path is a detached manifest's."""
    return _DETACHED.fullmatch(path.rsplit("/", 1)[-1]) is not None


def staged_version(path: str) -> int | None:
    """The version a writer staged a manifest for, from its path; `None` for any other file."""
    match = _STAGED.fullmatch(path.rsplit("/", 1)[-1])
    return _version_of(match["stem"]) if match is not None else None
