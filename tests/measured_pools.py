"""A pyarrow memory pool that measures what one call allocates.

Every pool is kept for the life of the process: an app or Lance cache can hold a buffer past its test, and freeing a
buffer after its pool is gone segfaults the test process. Ruff refuses `pyarrow.proxy_memory_pool` elsewhere in the tests.
"""

from collections.abc import Generator
from contextlib import contextmanager

import pyarrow as pa


_POOLS: list[pa.MemoryPool] = []


@contextmanager
def measured_pool() -> Generator[pa.MemoryPool]:
    """Make a fresh pool pyarrow's default during the block."""
    pool = pa.proxy_memory_pool(pa.default_memory_pool())  # noqa: TID251 — the one sanctioned site, which keeps every pool
    _POOLS.append(pool)
    previous = pa.default_memory_pool()
    pa.set_memory_pool(pool)
    try:
        yield pool
    finally:
        pa.set_memory_pool(previous)
