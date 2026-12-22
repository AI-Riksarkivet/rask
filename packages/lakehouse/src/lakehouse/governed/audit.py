"""The audit trail: one structured record per security-relevant action, on the `lance.audit` logger.

The fields each action's record carries are its model in `audit_records`. Records travel as logs, which can be lost, so each
is also counted as a metric to compare the store against.
"""

import logging
from collections.abc import Sequence
from contextvars import ContextVar
from typing import Final
from uuid import uuid7

from opentelemetry import metrics
from pydantic import ValidationError

from lakehouse.governed import fga_ids
from lakehouse.governed.audit_records import AUDIT_FORMAT, RECORDS, AuditAction, AuditOutcome
from lakehouse.process.correlation import NO_TRACE, current_trace_id


#: One fixed name, so the platform can route and keep the audit stream apart from the operational logs.
AUDIT_LOGGER = "lance.audit"
_log = logging.getLogger(AUDIT_LOGGER)
_operational = logging.getLogger(__name__)

#: A store that holds fewer records over a window than this counts for it has lost some.
_records = metrics.get_meter("lance.audit").create_counter(
    "audit.records",
    unit="{record}",
    description="Audit records this process emitted, by action and outcome: compare with the records the store holds.",
)

#: The door of a record made outside a request (a timer, a maintenance task), or before the request was routed.
NO_ROUTE: Final = "-"

#: The door the request being served came through.
_route: ContextVar[str] = ContextVar("audit_route", default=NO_ROUTE)


def serving_route(route: str) -> None:
    """Name `route` as the door on every record the rest of this request makes.

    Call it from the request's own task once it is routed, with the method and the route template
    (`POST /v1/table/{id}/drop`), never the path sent, which carries the caller's names.
    """
    _route.set(route)


def configure_audit(*, enabled: bool) -> None:
    """Turn the audit trail on or off, once per service at start-up.

    Without this call the logger follows the root's level, and `RASK_LOG_LEVEL` would decide whether records are kept.
    """
    _log.setLevel(logging.INFO if enabled else logging.CRITICAL + 1)


#: What a read record names as its columns when the read was not narrowed to named ones.
ALL_COLUMNS: Final = "all"


def about_table(name: str, uuid: str | None) -> dict[str, str]:
    """The fields that name a table in a record: `resource`, the object its grants are held by, and `table`, its name.

    With no uuid, `resource` is the label of its name.
    """
    return {"resource": fga_ids.table_object(uuid) if uuid else fga_ids.addressed_object("table", name), "table": name}


def audit_read(
    *,
    subject: str,
    resource: str,
    version: int | None = None,
    columns: Sequence[str] | None = None,
    **fields: object,
) -> None:
    """Record that a subject read data.

    Args:
        subject: The verified principal's key.
        resource: The object read, as `audit` takes it.
        version: The table version served.
        columns: The columns returned; `None` is recorded as `ALL_COLUMNS`.
        fields: More fields, as `audit` takes them.
    """
    audit(
        AuditAction.READ_DATA,
        AuditOutcome.SUCCESS,
        subject=subject,
        resource=resource,
        version=version,
        columns=",".join(columns) if columns else ALL_COLUMNS,
        **fields,
    )


def audit(
    action: AuditAction,
    outcome: AuditOutcome,
    *,
    subject: str | None = None,
    resource: str | None = None,
    **fields: object,
) -> None:
    """Emit one audit record, or nothing when the trail is off.

    Args:
        action: What was done.
        outcome: The verdict, or how the action ended.
        subject: The verified principal's key.
        resource: The object acted on, spelled as the object its grants are held by, so one query joins every act on it.
            For a judgement of a name that has no object yet, the name's label (`fga_ids.addressed_object`).
        fields: The fields of the action's model in `audit_records`, each recorded as `audit.<name>`; one that is `None` is
            left out. A field the model does not hold is recorded and logged as an error, which fails the test it happens in.
            One named like a field every record carries (`format`, `trace_id`, `route`) is dropped, so a record always says
            which door it came through.
    """
    if not _log.isEnabledFor(logging.INFO):
        return
    _records.add(1, {"action": action.value, "outcome": outcome.value})
    record: dict[str, object] = {
        **{f"audit.{key}": value for key, value in fields.items() if value is not None},
        "audit.format": AUDIT_FORMAT,
        "audit.id": str(uuid7()),
        "audit.action": action.value,
        "audit.outcome": outcome.value,
        "audit.trace_id": current_trace_id() or NO_TRACE,
        "audit.route": _route.get(),
        "audit.subject": subject or "",
        "audit.resource": resource or "",
    }
    _report_a_mismatch(action, record)
    _log.info("audit", extra=record)


def _report_a_mismatch(action: AuditAction, record: dict[str, object]) -> None:
    """Log an error naming each field of `record` that the action's model refuses, and never its value."""
    try:
        RECORDS[action].model_validate(record)
    except ValidationError as exc:
        mismatch = "; ".join(f"{error['loc'][0]}: {error['msg']}" for error in exc.errors(include_input=False, include_url=False))
        _operational.error("audit_record_off_schema", extra={"audit_action": action.value, "mismatch": mismatch})


__all__ = [
    "ALL_COLUMNS",
    "AUDIT_FORMAT",
    "AUDIT_LOGGER",
    "NO_ROUTE",
    "AuditAction",
    "AuditOutcome",
    "about_table",
    "audit",
    "audit_read",
    "configure_audit",
    "serving_route",
]
