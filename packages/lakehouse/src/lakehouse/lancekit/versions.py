"""When a Lance version was committed, and which versions a cleanup may remove.

A reader holds a vended credential for the version that was current when it opened the table. So a version must be kept
until it has been replaced for as long as such a credential lives. Lance's own bounds do not give that: `older_than`
counts from the version's own commit, and `retain_versions` counts commits.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any, Final


__all__ = [
    "cleanup_candidates",
    "committed_at",
    "replaced",
]


#: Removes nothing. Lance numbers versions from 1 and refuses an empty `versions` (pylance 15.0.0).
_NO_VERSION: Final = 0


def committed_at(version: Mapping[str, object]) -> datetime:
    """The commit time of one entry of `LanceDataset.versions()`, in UTC.

    pylance gives the time without a zone, in the host's local time.

    Raises:
        TypeError: The entry's `timestamp` is not a datetime.
    """
    stamp = version.get("timestamp")
    if not isinstance(stamp, datetime):
        raise TypeError(f"Lance version {version.get('version')!r}: timestamp must be a datetime, got {type(stamp).__name__}: {stamp!r}")
    return stamp.astimezone(UTC)


def replaced(versions: Sequence[Mapping[str, Any]]) -> list[tuple[Mapping[str, Any], datetime]]:
    """Every version but the latest, oldest first, with the time the next one replaced it."""
    ordered = sorted(versions, key=lambda entry: int(entry["version"]))
    return [(entry, committed_at(successor)) for entry, successor in pairwise(ordered)]


def cleanup_candidates(versions: Sequence[Mapping[str, Any]], *, readable_for: timedelta, now: datetime) -> list[int]:
    """The versions that no vended credential can still read, for the `versions` argument of Lance's cleanup.

    Args:
        versions: The entries of `LanceDataset.versions()`.
        readable_for: How long a vended credential lives, or zero where none is vended.
        now: The time to judge at.
    """
    return [int(entry["version"]) for entry, at in replaced(versions) if at + readable_for <= now] or [_NO_VERSION]
