"""Gauges of the thread pool that requests' blocking calls run on.

The pool is bounded, so once every thread is held each further call waits for one, and latency rises with no error anywhere.
Calls on a `lakehouse.process.own_threads.ThreadSet` are not counted.
"""

from anyio import CapacityLimiter, to_thread
from opentelemetry import metrics


class ThreadPoolGauges:
    """The gauges, on `meter`, of the pool that `follow` was last given."""

    def __init__(self, meter: metrics.Meter) -> None:
        self._meter = meter
        self._followed: CapacityLimiter | None = None

    def follow(self, limiter: CapacityLimiter) -> None:
        """Report `limiter` from now on. The gauges are made on the first call."""
        first = self._followed is None
        self._followed = limiter
        if first:
            self._create()

    def _create(self) -> None:
        self._meter.create_observable_gauge(
            "threadpool.busy",
            callbacks=[self._busy],
            unit="{thread}",
            description="Threads of the request thread pool running a blocking call now.",
        )
        self._meter.create_observable_gauge(
            "threadpool.limit",
            callbacks=[self._limit],
            unit="{thread}",
            description="The most threads the request thread pool runs at once.",
        )
        self._meter.create_observable_gauge(
            "threadpool.waiting",
            callbacks=[self._waiting],
            unit="{call}",
            description="Blocking calls waiting for a thread of the request thread pool: above 0, every thread is held and requests queue.",
        )

    def _busy(self, _options: metrics.CallbackOptions) -> list[metrics.Observation]:
        return [metrics.Observation(self._followed.borrowed_tokens)] if self._followed is not None else []

    def _limit(self, _options: metrics.CallbackOptions) -> list[metrics.Observation]:
        return [metrics.Observation(self._followed.total_tokens)] if self._followed is not None else []

    def _waiting(self, _options: metrics.CallbackOptions) -> list[metrics.Observation]:
        return [metrics.Observation(self._followed.statistics().tasks_waiting)] if self._followed is not None else []


_gauges = ThreadPoolGauges(metrics.get_meter("lance.app"))


def watch(limit: int | None = None) -> None:
    """Report the calling event loop's thread pool from now on, bounded at `limit` threads, or anyio's 40 when unset.

    Call it inside the loop, when the app starts.
    """
    limiter = to_thread.current_default_thread_limiter()
    if limit is not None:
        limiter.total_tokens = limit
    _gauges.follow(limiter)


__all__ = ["ThreadPoolGauges", "watch"]
