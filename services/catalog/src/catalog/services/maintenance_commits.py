"""The commit the catalog makes for maintenance, whose own store credential cannot write to a table.

It must remove `lance.auto_cleanup.*` keys and nothing else: the commit reconciler recognises it by that, and expects no
author for it.
"""

import logging

from catalog.services import table_claims
from lakehouse.lancekit import auto_cleanup
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


def disarm(table: table_claims.DoorTable, so: StorageOptions, *, branch: str | None) -> tuple[int, list[str]]:
    """Remove every `lance.auto_cleanup.*` key from a branch, or from main when `branch` is `None`. Blocking.

    Commits nothing when there is no such key.

    Returns:
        The version afterwards, and the keys removed.

    Raises:
        TableChangedError: The table changed since the door's resolution.
    """
    dataset = table.open(so, branch=branch)
    removed = auto_cleanup.disarm(dataset)
    if removed:
        log.warning("auto_cleanup_disarmed", extra={"table": table.segments, "branch": branch, "keys": removed, "version": dataset.version})
    return int(dataset.version), removed
