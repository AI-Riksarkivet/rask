"""Worker threads for blocking work that must not wait behind the requests.

Sync doors and `run_in_threadpool` share anyio's 40 threads. What a process needs to recover, such as a login or a key
refresh, runs on a `ThreadSet`, so that a burst of requests cannot hold it up. Work that callers drive takes another set.
"""

import asyncio
import contextvars
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Final


class ThreadSet:
    """A bounded set of worker threads, named `lakehouse-<name>_<n>` in a thread dump."""

    #: How many calls run at once, sized as asyncio sizes its default executor. A further call waits its turn.
    seats: Final = min(32, (os.process_cpu_count() or 1) + 4)

    def __init__(self, name: str) -> None:
        self._threads = ThreadPoolExecutor(max_workers=self.seats, thread_name_prefix=f"lakehouse-{name}")

    async def run[*Ts, R](self, call: Callable[[*Ts], R], *args: *Ts) -> R:
        """Run the blocking `call(*args)` on a thread of this set, under the caller's context variables.

        A cancelled caller stops waiting at once, but a call that has started keeps its seat until it returns. So give each
        call a timeout of its own.
        """
        context = contextvars.copy_context()

        def in_context() -> R:
            return context.run(call, *args)

        return await asyncio.get_running_loop().run_in_executor(self._threads, in_context)

    def close(self) -> None:
        """End the set: drop the calls still waiting, and return once every started one has; blocking."""
        self._threads.shutdown(wait=True, cancel_futures=True)


__all__ = ["ThreadSet"]
