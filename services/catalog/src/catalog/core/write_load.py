"""What the bulk writes of one process hold in memory, and the refusal of one that would take them past their limits.

A write counts for the largest form of its rows so far: its body as sent, those rows unpacked, or cast to the table's types.
A compressed body unpacks to many times its size, so its length alone would let in far more than the process can hold.
"""

import threading
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Final, NoReturn

from lance_namespace import ThrottlingError
from opentelemetry import metrics


AT_CAPACITY: Final = (
    "the catalog is at its concurrent-write capacity; retry with backoff, or write large payloads directly to object storage with vended credentials"
)

_meter = metrics.get_meter("lance.catalog")
_writes_shed = _meter.create_counter(
    "catalog.writes.shed",
    unit="{request}",
    description="Bulk table write requests answered 429 because the writes in flight were at their limit in number or in the bytes their rows take.",
)
_writes_in_flight = _meter.create_up_down_counter(
    "catalog.writes.in_flight",
    unit="{request}",
    description="Bulk table write requests holding their rows now: at their limit in number or in the bytes their rows take, the next is shed.",
)


class WriteLoad:
    """The bulk writes in flight, at most `max_writes` of them and `max_bytes` for all; a `max_writes` of 0 sets no limit on their number."""

    def __init__(self, *, max_writes: int, max_bytes: int) -> None:
        self._max_writes = max_writes
        self._max_bytes = max_bytes
        self._writes = 0
        self._bytes = 0
        # Asked from the event loop, and from the threads that unpack and cast.
        self._lock = threading.Lock()
        # Exported at 0 from the start, or a rate would miss the first refusal.
        _writes_shed.add(0)
        _writes_in_flight.add(0)

    def admit(self, size: int) -> None:
        """Count one more write, of `size` bytes.

        Raises:
            ThrottlingError: The writes are at their limit in number, or would pass it in bytes.
        """
        with self._lock:
            if 0 < self._max_writes <= self._writes:
                self._shed()
            self._take(size, own=0)
            self._writes += 1
        _writes_in_flight.add(1)

    def grow(self, more: int, *, own: int) -> None:
        """Count `more` bytes for a write that counts for `own`.

        Raises:
            ThrottlingError: The writes together would pass their limit in bytes.
        """
        with self._lock:
            self._take(more, own=own)

    def give_back(self, size: int) -> None:
        """Count one write less, with the `size` bytes it counted for."""
        with self._lock:
            self._writes -= 1
            self._bytes -= size
        _writes_in_flight.add(-1)

    def _take(self, more: int, *, own: int) -> None:
        # A write alone is never refused here: no retry would help it, and the limit on one body judges it.
        if self._bytes > own and self._bytes + more > self._max_bytes:
            self._shed()
        self._bytes += more

    @staticmethod
    def _shed() -> NoReturn:
        _writes_shed.add(1)
        raise ThrottlingError(AT_CAPACITY)


class WriteHold:
    """What one write counts for in `load`, from `begin` until `end`. It is asked by one thread of the request at a time."""

    def __init__(self, load: WriteLoad) -> None:
        self._load = load
        self._size: int | None = None

    @property
    def begun(self) -> bool:
        """Whether the write counts."""
        return self._size is not None

    def begin(self, size: int) -> None:
        """Count the write for `size` bytes.

        Raises:
            ThrottlingError: The writes are at a limit.
        """
        self._load.admit(size)
        self._size = size

    def reach(self, size: int) -> None:
        """Count the write for `size` bytes, unless it counts for as many already.

        Raises:
            ThrottlingError: The writes together would pass their limit in bytes.
        """
        own = self._size or 0
        if size > own:
            self._load.grow(size - own, own=own)
            self._size = size

    def end(self) -> None:
        """Give back what the write counts for, once no thread works for it any more."""
        if self._size is not None:
            self._load.give_back(self._size)
            self._size = None


#: The running request's hold; `None` outside a bulk write.
_HOLD: Final[ContextVar[WriteHold | None]] = ContextVar("bulk_write_hold", default=None)


@contextmanager
def holding(hold: WriteHold) -> Generator[None]:
    """Make `hold` the running request's for the block, in the threads it starts too, and end it after."""
    token = _HOLD.set(hold)
    try:
        yield
    finally:
        _HOLD.reset(token)
        hold.end()


def rows_take(size: int) -> None:
    """Report that the running write's rows are about to take `size` bytes; outside a bulk write, do nothing.

    Raises:
        ThrottlingError: That would take the writes in flight past their limit, so the rows must not be unpacked or cast.
    """
    if (hold := _HOLD.get()) is not None:
        hold.reach(size)


__all__ = ["AT_CAPACITY", "WriteHold", "WriteLoad", "holding", "rows_take"]
