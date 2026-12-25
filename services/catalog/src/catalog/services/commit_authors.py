"""Records the author of an insert without an idempotency key, which Lance writes and commits in one call.

Lance mints the transaction's uuid inside that call and asks the catalog nothing before it commits, so the author can be
recorded only once the version has landed. A crash in between leaves the version without an author. The commit reconciler
counts such a version as unauthored and signs no announcement of it.
"""

import logging
from collections.abc import Callable

from lance import Transaction
from opentelemetry import metrics

from lakehouse.process.supervision import is_fault


log = logging.getLogger(__name__)

_unrecorded = metrics.get_meter("lance.catalog").create_counter(
    "catalog.commit_authors.unrecorded",
    unit="{commit}",
    description="Versions Lance committed itself whose author the catalog could not record once they landed. A lost "
    "announcement of one is counted as unauthored and is signed for nobody.",
)


def create_series() -> None:
    """Export the count at 0, or an alert on the rate would miss the first commit without an author."""
    _unrecorded.add(0)


def record_landed(record: Callable[[str, int], object], transaction: Transaction | None, *, version: int, table_location: str) -> None:
    """Record the author of `version`, which has landed.

    A failure is logged and counted, never raised: the write landed, and an error would make the caller send it again.

    Args:
        record: Takes the transaction's uuid and the version, and records the author.
        transaction: The version's transaction, or `None` when it could not be read.
        version: The version that landed.
        table_location: The table's location, for the log.
    """
    if transaction is None:
        _count_unrecorded(table_location, version, "the version names no readable transaction")
        return
    try:
        record(transaction.uuid, version)
    except BaseException as exc:  # a native panic is a `BaseException`
        if not is_fault(exc):
            raise
        _count_unrecorded(table_location, version, f"{type(exc).__name__}: {exc}")


def _count_unrecorded(table_location: str, version: int, reason: str) -> None:
    _unrecorded.add(1)
    log.error("commit_author_unrecorded", extra={"location": table_location, "version": version, "error": reason[:300]})
