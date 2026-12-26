"""The CloudEvents 1.0 envelope each lakehouse event rides the bus in, in structured JSON mode.

Every attribute but the trace is read off the event, so they are the same whoever publishes it. The trace is the one the
envelope is derived in. The stream drops a message whose id it has seen inside its duplicate window and still
acknowledges it, so two events must never share an `id`. `data` is the event exactly as its producer signed it. Readers
hold the contract in `docs/COMMIT-EVENTS.md`.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from lakehouse.events.control_events import CatalogControlEvent, control_signer_role
from lakehouse.events.lineage_events import dataset_uuids, event_identity
from lakehouse.events.openlineage import TERMINAL_STATES
from lakehouse.process.correlation import current_trace_context, extracted, is_traceparent, is_tracestate


if TYPE_CHECKING:
    from opentelemetry.context import Context


#: The content type of a structured-mode CloudEvent: the whole envelope is the message body.
STRUCTURED_CONTENT_TYPE: Final = "application/cloudevents+json"
#: The W3C Trace Context fields an envelope carries as attributes of the same names.
TRACE_ATTRIBUTES: Final = ("traceparent", "tracestate")

_SPEC_VERSION: Final = "1.0"
_DATA_CONTENT_TYPE: Final = "application/json"

#: The `source` of an event that names no OpenLineage `producer`, since CloudEvents requires one.
_LINEAGE_SOURCE: Final = "rask/lineage"
_LINEAGE_DATASET_TYPE: Final = "rask.lineage.dataset.v1"
#: The state in a dataset change's id. Followers key the change by it (`docs/COMMIT-EVENTS.md` § A dataset change).
_DATASET_STATE: Final = "COMPLETE"
#: OpenLineage's own state for a run event that declares no other transition.
_UNDECLARED_STATE: Final = "OTHER"


class CloudEvent(BaseModel):
    """One event in its envelope.

    Attributes:
        id: The event's identity on the bus, the same for every copy of it and for no other event.
        source: Who produced the event.
        type: What kind of event it is, versioned.
        subject: The one object the event is about, where it is about exactly one.
        time: When what the event tells happened.
        dataschema: The schema `data` follows, where the event names one.
        data: The event as its producer signed it.
        traceparent: The trace of the request the event was made for, which a relay's publish continues.
        tracestate: The vendor state of that trace.
    """

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    type: str = Field(min_length=1)
    subject: str | None = Field(default=None, min_length=1)
    time: AwareDatetime | None = None
    dataschema: str | None = Field(default=None, min_length=1)
    data: dict[str, Any]
    traceparent: str | None = None
    tracestate: str | None = None

    @field_validator("traceparent")
    @classmethod
    def _a_traceparent(cls, value: str | None) -> str | None:
        """Refuse a value outside W3C's grammar."""
        if value is not None and not is_traceparent(value):
            raise ValueError("traceparent is not a W3C traceparent")
        return value

    @field_validator("tracestate")
    @classmethod
    def _a_tracestate(cls, value: str | None) -> str | None:
        """Refuse a value outside W3C's grammar."""
        if value is not None and not is_tracestate(value):
            raise ValueError("tracestate is not a W3C tracestate")
        return value

    def as_wire(self) -> dict[str, Any]:
        """The JSON object the bus carries, with the attributes that are unset left out.

        `data` is passed through undumped: pydantic's JSON mode rewrites a non-finite number to null, and the signature
        covers the original.
        """
        attributes = self.model_dump(mode="json", exclude={"data"}, exclude_none=True)
        return {"specversion": _SPEC_VERSION, "datacontenttype": _DATA_CONTENT_TYPE, **attributes, "data": self.data}


def trace_context(envelope: Mapping[str, object]) -> Context:
    """The trace context `envelope` was published under; empty for an envelope that carries none."""
    return extracted({field: value for field in TRACE_ATTRIBUTES if isinstance(value := envelope.get(field), str)})


def lineage_envelope(event: Mapping[str, Any]) -> CloudEvent:
    """The envelope of one OpenLineage event, a run's or a dataset change's, as its producer signed it, in the caller's trace.

    The `subject` is the governed table the event writes, when it writes exactly one.
    """
    trace = current_trace_context()
    return CloudEvent(
        id=_lineage_id(event),
        source=_text(event.get("producer")) or _LINEAGE_SOURCE,
        type=_lineage_type(event),
        subject=_written_table(event),
        time=_instant(event.get("eventTime")),
        dataschema=_text(event.get("schemaURL")),
        data=dict(event),
        traceparent=trace.get("traceparent"),
        tracestate=trace.get("tracestate"),
    )


def control_envelope(event: Mapping[str, Any]) -> CloudEvent:
    """The envelope of one control event, given with the signature its emitter attached, in the caller's trace.

    Raises:
        pydantic.ValidationError: `event` is no control event, or its `event_id` is empty.
    """
    parsed = CatalogControlEvent.model_validate(event)
    trace = current_trace_context()
    return CloudEvent(
        id=parsed.event_id,
        source=f"rask/{control_signer_role(parsed.action)}",
        type=f"rask.catalog.control.{parsed.action}.v1",
        subject=parsed.object_id or None,
        time=_in_utc(parsed.occurred_at),
        data=dict(event),
        traceparent=trace.get("traceparent"),
        tracestate=trace.get("tracestate"),
    )


def _is_dataset_change(event: Mapping[str, Any]) -> bool:
    """Whether `event` is an OpenLineage `DatasetEvent`, which names a dataset and no run."""
    return "dataset" in event and "run" not in event


def _run_state(event: Mapping[str, Any]) -> str:
    return str(event.get("eventType") or _UNDECLARED_STATE)


def _lineage_id(event: Mapping[str, Any]) -> str:
    # A run's events share its run id, so the state is part of the id.
    identity = event_identity(event)
    if _is_dataset_change(event):
        return f"{identity}@{_DATASET_STATE}"
    state = _run_state(event)
    if state in TERMINAL_STATES:
        return f"{identity}@{state}"
    # A run can report a state that ends nothing more than once, and each report is its own event.
    return f"{identity}@{state}@{event.get('eventTime') or ''}"


def _lineage_type(event: Mapping[str, Any]) -> str:
    if _is_dataset_change(event):
        return _LINEAGE_DATASET_TYPE
    return f"rask.lineage.run.{_run_state(event).lower()}.v1"


def _written_table(event: Mapping[str, Any]) -> str | None:
    """The table `event` writes as `table:<uuid>`; `None` unless it writes exactly one that carries a uuid."""
    datasets = [event.get("dataset")] if _is_dataset_change(event) else event.get("outputs")
    if not isinstance(datasets, list) or len(datasets) != 1:
        return None
    uuid = dataset_uuids(datasets[0]).table_uuid
    return f"table:{uuid}" if uuid else None


def _instant(event_time: object) -> datetime | None:
    """The instant an OpenLineage `eventTime` names; `None` when it does not parse or has no offset."""
    try:
        parsed = datetime.fromisoformat(str(event_time))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _in_utc(occurred_at: datetime) -> datetime:
    """`occurred_at` with an offset: a time written without one is UTC."""
    return occurred_at if occurred_at.tzinfo is not None else occurred_at.replace(tzinfo=UTC)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


__all__ = [
    "STRUCTURED_CONTENT_TYPE",
    "TRACE_ATTRIBUTES",
    "CloudEvent",
    "control_envelope",
    "lineage_envelope",
    "trace_context",
]
