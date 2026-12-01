"""Typed response schemas for the lineage API (Pydantic, snake_case)."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class EventRecord(BaseModel):
    """One ingested OpenLineage event, Marquez-style (summary + the full event with facets)."""

    seq: int
    event_type: str | None = None
    event_time: str | None = None
    job: str | None = None
    author: str | None = None
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    #: The uuids of the governed tables the event names and of their namespaces (ADR 0173 §10): a table's identity
    #: across a rename, which its name is not.
    table_uuids: list[str] = Field(default_factory=list)
    namespace_uuids: list[str] = Field(default_factory=list)
    event: dict[str, Any]


class DlqEvent(BaseModel):
    """One staged-but-not-yet-drained lineage event in the transactional outbox (#83 ops view).

    A file's presence in the outbox means "committed write, lineage not yet confirmed delivered" — the
    at-risk set the relay drains. ``parseable=False`` marks a poison object (the relay would drop it): its
    run_id is the filename, the rest is unknown. A catalog DDL change (a ``DatasetEvent``) names no run, so it
    lists under its staged key too, with its event time and dataset but no type, job or inputs.
    """

    run_id: str
    event_type: str | None = None
    event_time: str | None = None
    job: str | None = None
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    parseable: bool = True


class DlqBacklog(BaseModel):
    """The outbox saturation snapshot + the visible at-risk events (#83).

    ``depth`` / ``oldest_age_seconds`` are the RAW system-health signal (the same numbers the
    ``outbox.depth`` gauge alerts on); ``events`` is the governed subset the caller may see (≤ depth when
    per-dataset filtering drops events for datasets outside the caller's reach) of the ``limit`` staged events this
    page covered. ``next_cursor`` is the ``after`` that reads the page behind it, ``None`` once nothing is staged past
    this one: a page can show fewer events than ``limit``, or none, and still have one.
    """

    depth: int
    oldest_age_seconds: float
    events: list[DlqEvent]
    limit: int
    next_cursor: str | None = None


class ParkedDelivery(BaseModel):
    """An event a park kept, a bus delivery's or a staged outbox event's ([[LH-148]]): its row in ``refusals``, the CloudEvent as it arrived, and the feed
    row it would write (``None`` for a delivery no event parses out of)."""

    key: str
    run_id: str | None
    cloud_event: dict[str, Any]
    feed_key: str | None


class ParkedRuns(BaseModel):
    """The runs whose events a park keeps, from the bus lane and the outbox drain alike, each with how many, for the estate admin ([[LH-148]])."""

    runs: dict[str, int] = Field(default_factory=dict)


class DlqReplayResponse(BaseModel):
    """The result of re-ingesting one staged event (#83): recorded under its key, then dropped."""

    status: Literal["replayed", "recovered"]
    run_id: str
