"""The `include_declared=false` filter of a table listing: only tables that hold a committed version.

The catalog judges each table's storage itself, because the `dir` backend's own filter misjudges a table registered at
a nested location.
"""

from collections.abc import Sequence

from fastapi.concurrency import run_in_threadpool

from catalog.api.dependencies import Resolver
from catalog.core import table_objects
from lakehouse.storage.options import StorageOptions


async def holds_a_version(resolver: Resolver, so: StorageOptions, segments: Sequence[str]) -> bool:
    """Whether the table of a name holds a committed version, which its storage tells.

    Args:
        resolver: The request's resolver.
        so: The options the table's storage is read with.
        segments: The segments of the table's name.
    """
    table = await resolver.table(list(segments))
    return table.location is not None and await run_in_threadpool(table_objects.holds_a_version, table.location, so)
