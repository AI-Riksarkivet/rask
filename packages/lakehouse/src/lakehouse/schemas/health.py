"""The bodies of `/livez` and `/readyz`."""

from enum import StrEnum

from pydantic import BaseModel, Field


class LivenessStatus(StrEnum):
    """What `/livez` answers: `ok`, or `stalled` (503) once the process's own work no longer turns."""

    ok = "ok"
    stalled = "stalled"


class ReadinessStatus(StrEnum):
    """What `/readyz` answers.

    `ready` and `degraded` answer 200: a degraded service serves while a dependency it can do without does not answer. Every
    other status answers 503, `unhealthy` for a started service that lacks something it needs.
    """

    starting = "starting"
    ready = "ready"
    degraded = "degraded"
    unhealthy = "unhealthy"
    shutting_down = "shutting_down"


class Liveness(BaseModel):
    """The body of `/livez`."""

    status: LivenessStatus = LivenessStatus.ok


class Readiness(BaseModel):
    """The body of `/readyz`: the service's status, and what each component reports."""

    status: ReadinessStatus
    components: dict[str, str] = Field(default_factory=dict)


__all__ = [
    "Liveness",
    "LivenessStatus",
    "Readiness",
    "ReadinessStatus",
]
