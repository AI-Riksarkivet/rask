"""Each dependency's latest answer, read by a background loop, so that `/readyz` answers from memory (ADR 0203).

Never read a dependency on the probe's own request: the read can outlast the kubelet's one second, or wait behind a burst
that holds every request thread, and every replica would then fail readiness together.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from enum import StrEnum
from functools import partial
from time import monotonic
from typing import Final

from pydantic import BaseModel, ConfigDict

from lakehouse.process.supervision import Supervisor
from lakehouse.schemas.health import Readiness, ReadinessStatus


log = logging.getLogger(__name__)

#: How often each dependency is read, and how long one read may take.
_INTERVAL_SECONDS: Final = 5.0
_BUDGET_SECONDS: Final = 5.0


class Verdict(StrEnum):
    """What a dependency's latest read showed, as `/readyz` names it in its components."""

    healthy = "healthy"
    unavailable = "unavailable"


class Dependency(BaseModel):
    """One thing a service reads to know it can serve: `read` raises unless it answers."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    name: str
    read: Callable[[], Awaitable[object]]
    #: Whether the service cannot serve without it. While a required one does not answer, `/readyz` answers 503; any other
    #: is only reported.
    required: bool
    #: Releases what `read` holds of its own, once the watch on it stops.
    close: Callable[[], Awaitable[None]] | None = None


class _Answer(BaseModel):
    """When a dependency last answered, and whether its latest read did (`None` before the first read)."""

    answered_at: float | None = None
    answering: bool | None = None


class HealthWatch:
    """The latest answer of each of `dependencies`, read every `interval` seconds within `budget` seconds each."""

    def __init__(
        self,
        dependencies: Sequence[Dependency],
        *,
        interval: float = _INTERVAL_SECONDS,
        budget: float = _BUDGET_SECONDS,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        names = [dependency.name for dependency in dependencies]
        if len(set(names)) != len(names):
            raise ValueError(f"each dependency is watched once, got {names}")
        self._dependencies = tuple(dependencies)
        self._interval = interval
        self._budget = budget
        self._clock = clock
        self._answers = {name: _Answer() for name in names}

    def watch(self, loops: Supervisor) -> None:
        """Read each dependency on a loop of its own until the process stops."""
        for dependency in self._dependencies:
            loops.keep(f"health-{dependency.name}", partial(self._watch_forever, dependency))

    async def check(self, dependency: Dependency) -> None:
        """Read `dependency` once, within the budget, and keep what it showed; a change is logged."""
        answer = self._answers[dependency.name]
        try:
            async with asyncio.timeout(self._budget):
                await dependency.read()
        except Exception as exc:  # whatever the read raised, the dependency did not answer
            if answer.answering is not False:
                log.warning("dependency_unavailable", extra={"dependency": dependency.name, "error": f"{type(exc).__name__}: {exc}"[:300]}, exc_info=exc)
            answer.answering = False
            return
        if answer.answering is not True:
            log.info("dependency_answering", extra={"dependency": dependency.name})
        answer.answering = True
        answer.answered_at = self._clock()

    def answering(self, name: str) -> bool:
        """Whether the dependency `name` answered its latest read, and did so within two rounds.

        The age counts because a blocked event loop makes no reads and would leave the last good answer standing.
        """
        answer = self._answers[name]
        if not answer.answering or answer.answered_at is None:
            return False
        return self._clock() - answer.answered_at <= 2 * (self._interval + self._budget)

    def readiness(self, facts: Mapping[str, str] | None = None) -> Readiness:
        """The readiness these verdicts give, with each dependency in `components` beside the service's own `facts`.

        `unhealthy` (503) while a required dependency does not answer, `degraded` (200) while only another does not.
        """
        components = {**(facts or {}), **{d.name: Verdict.healthy if self.answering(d.name) else Verdict.unavailable for d in self._dependencies}}
        down = [d for d in self._dependencies if not self.answering(d.name)]
        if any(d.required for d in down):
            return Readiness(status=ReadinessStatus.unhealthy, components=components)
        return Readiness(status=ReadinessStatus.degraded if down else ReadinessStatus.ready, components=components)

    async def _watch_forever(self, dependency: Dependency) -> None:
        try:
            while True:
                await self.check(dependency)
                await asyncio.sleep(self._interval)
        finally:
            if dependency.close is not None:
                await dependency.close()


__all__ = ["Dependency", "HealthWatch", "Verdict"]
