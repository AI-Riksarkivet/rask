"""A memory pool of a test's own, to measure what one call allocates, held for the process.

A buffer allocated from a proxy pool can outlive the test that made it (an app or Lance cache keeps it), and freed
after its pool it dereferences freed memory, which measured as a segfault of the test process
(docs/agents/lessons.md, "A measured pool must outlive its buffers"). So every pool is kept here for the life of the
process, and this is the one place a test makes one: ruff refuses `pyarrow.proxy_memory_pool` elsewhere in the tests
(`TID251`, `tests/ruff.toml`).
"""

from collections.abc import Generator
from contextlib import contextmanager

import pyarrow as pa


_POOLS: list[pa.MemoryPool] = []


@contextmanager
def measured_pool() -> Generator[pa.MemoryPool]:
    """Make a fresh proxy pool the default for the block, and give the default back after it; the pool stays alive."""
    pool = pa.proxy_memory_pool(pa.default_memory_pool())  # noqa: TID251 — the one sanctioned site, which keeps every pool
    _POOLS.append(pool)
    previous = pa.default_memory_pool()
    pa.set_memory_pool(pool)
    try:
        yield pool
    finally:
        pa.set_memory_pool(previous)
