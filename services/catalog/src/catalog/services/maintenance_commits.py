"""The commit maintenance asks the catalog for, made under the catalog's own credential ([[LH-575]]).

Maintenance's vend puts nothing of a table (``catalog.core.vending``), so the one commit its passes need is the
catalog's, at a maintainer door the router judges like any other: the disarm of a ref's commit-path cleanup, the
backstop for a table no door commits on. It acts on the table its door resolved (:class:`table_claims.DoorTable`).

A DISARM IS THE CATALOG'S OWN SHAPE. Every door's commit disarms its ref first, and a disarm removes
``lance.auto_cleanup.*`` keys and nothing else, so the commit reconciler counts no author for one
(:mod:`catalog.services.commit_reconcile`); the door's authorization is what records who asked.

Every function is BLOCKING IO; callers threadpool it.
"""

import logging

from catalog.services import table_claims
from lakehouse.lancekit import auto_cleanup
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


def disarm(table: table_claims.DoorTable, so: StorageOptions, *, branch: str | None) -> tuple[int, list[str]]:
    """Remove every ``lance.auto_cleanup.*`` key from the ref ``branch`` (``None`` = main) names; return the ref's version
    after, and the keys removed. Commits nothing when no key is present (:func:`auto_cleanup.disarm`).

    Raises:
        TableChangedError: The table changed since the door's resolution.
    """
    dataset = table.open(so, branch=branch)
    removed = auto_cleanup.disarm(dataset)
    if removed:
        log.warning("auto_cleanup_disarmed", extra={"table": table.segments, "branch": branch, "keys": removed, "version": dataset.version})
    return int(dataset.version), removed
