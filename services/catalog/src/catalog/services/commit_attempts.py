"""Counts how each attempt to make a table's next version ended, by who wrote it and by its operation.

An attempt the catalog refused, or that failed, is not counted here: `problems.answered` counts it by its error.
"""

from collections.abc import Iterable
from enum import StrEnum
from typing import Final

from opentelemetry import metrics

from catalog.core import lineage_emit


__all__ = ["OTHER", "Ending", "WrittenBy", "create_series", "record"]


class WrittenBy(StrEnum):
    """Who wrote the attempt's data."""

    #: One of the catalog's own write doors.
    CATALOG = "catalog"
    #: A client's own Lance, which commits through `version/create`.
    CLIENT = "client"


class Ending(StrEnum):
    """How an attempt ended."""

    LANDED = "landed"
    #: Another writer took the version.
    LOST = "lost"
    #: The last attempt of one of the catalog's own commits lost too, and its caller was told to send the write again.
    GAVE_UP = "gave_up"


#: Stands for an operation of a client's that the catalog has no name for, because the client chooses that text.
OTHER: Final = "other"

#: Every operation a write door of the catalog commits a version for.
_CATALOG_OPERATIONS: Final = (
    lineage_emit.CREATE_TABLE,
    lineage_emit.OVERWRITE_TABLE,
    lineage_emit.INSERT,
    lineage_emit.MERGE_INSERT,
    lineage_emit.UPDATE,
    lineage_emit.DELETE,
    lineage_emit.RESTORE_TABLE,
    lineage_emit.ADD_COLUMNS,
    lineage_emit.ALTER_COLUMNS,
    lineage_emit.DROP_COLUMNS,
    lineage_emit.UPDATE_FIELD_METADATA,
    lineage_emit.UPDATE_SCHEMA_METADATA,
    lineage_emit.DROP_INDEX,
)

_attempts = metrics.get_meter("lance.catalog").create_counter(
    "catalog.commit.attempts",
    unit="{attempt}",
    description="Attempts to make a table's next version, by who wrote the data, by operation and by how the attempt ended.",
)


def create_series(client_operations: Iterable[str]) -> None:
    """Export every count at 0, or an alert on a rate would miss the first commit that gave up.

    Args:
        client_operations: The names `version/create` announces a client's later versions under.
    """
    for operation in _CATALOG_OPERATIONS:
        for ending in Ending:
            _attempts.add(0, _attributes(WrittenBy.CATALOG, operation, ending))
    for operation in {lineage_emit.CREATE_TABLE, OTHER, *client_operations}:
        for ending in (Ending.LANDED, Ending.LOST):
            _attempts.add(0, _attributes(WrittenBy.CLIENT, operation, ending))


def record(writer: WrittenBy, operation: str, ending: Ending) -> None:
    """Count one attempt. `operation` is one of the catalog's own names, or `OTHER`."""
    _attempts.add(1, _attributes(writer, operation, ending))


def _attributes(writer: WrittenBy, operation: str, ending: Ending) -> dict[str, str]:
    return {"lance.catalog.writer": writer.value, "lance.catalog.operation": operation, "lance.catalog.outcome": ending.value}
