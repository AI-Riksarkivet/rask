"""Turning off Lance's own version cleanup, which runs inside a commit and ignores legal holds.

Lance deletes old versions during a commit when the manifest that commit produces carries `lance.auto_cleanup.*` keys
(`lance_docs/lance/guide/read_and_write.md`, Automatic cleanup). A writer cannot opt out per call from Python (pylance
12.0.0), so call `disarm` on a ref before committing on it. Restoring an old version brings that version's keys back.
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import lance


__all__ = [
    "AUTO_CLEANUP_PREFIX",
    "armed_keys",
    "disarm",
]


#: The prefix of every config key the cleanup reads. pylance's `disable_auto_cleanup` leaves `.retain_versions` behind
#: (12.0.0), so it is not enough.
AUTO_CLEANUP_PREFIX = "lance.auto_cleanup."


def armed_keys(keys: Iterable[str]) -> list[str]:
    """The `lance.auto_cleanup.*` keys among `keys`, sorted."""
    return sorted(key for key in keys if key.startswith(AUTO_CLEANUP_PREFIX))


def disarm(dataset: lance.LanceDataset) -> list[str]:
    """Delete every `lance.auto_cleanup.*` key from the ref `dataset` is on, and return the keys deleted.

    It commits a version when there is a key to delete, and `dataset` then stands at that version.
    """
    armed = armed_keys(dataset.config())
    # `delete_config_keys` commits a version even when there is nothing to delete.
    if armed:
        dataset.delete_config_keys(armed)
    return armed
