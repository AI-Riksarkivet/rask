"""The audit trail: one structured record per security-relevant action, on the `lance.audit` logger.

Compliance queries read the `audit.*` fields by name, so a renamed, retyped or dropped field needs a new `AUDIT_FORMAT`.
Records travel as logs, which can be lost, so each is also counted as a metric to compare the store against.
"""

import logging
from collections.abc import Sequence
from contextvars import ContextVar
from enum import StrEnum
from typing import Final

from opentelemetry import metrics

from lakehouse.governed import fga_ids
from lakehouse.process.correlation import NO_TRACE, current_trace_id


#: One fixed name, so the platform can route and keep the audit stream apart from the operational logs.
AUDIT_LOGGER = "lance.audit"
_log = logging.getLogger(AUDIT_LOGGER)

#: A store that holds fewer records over a window than this counts for it has lost some.
_records = metrics.get_meter("lance.audit").create_counter(
    "audit.records",
    unit="{record}",
    description="Audit records this process emitted, by action and outcome: compare with the records the store holds.",
)

#: The record's format, on every record as `audit.format`. A renamed, retyped or dropped field is a new major format, and
#: a field added to every record a new minor one.
AUDIT_FORMAT: Final = "2.1"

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


class AuditOutcome(StrEnum):
    """An authorization verdict, or how an action ended."""

    ALLOW = "allow"
    DENY = "deny"
    SUCCESS = "success"
    FAILURE = "failure"


class AuditAction(StrEnum):
    """Every action a lakehouse service records.

    A verdict on one object is `AUTHZ`, with the relation it decided in `audit.relation`. A listing that judges its own
    candidates records one `AUTHZ_LISTING` per page, with how many it judged and how many it served.
    """

    AUTHN = "authn"
    AUTHZ = "authz"
    AUTHZ_DECISION = "authz_decision"
    AUTHZ_LISTING = "authz_listing"
    READ_DATA = "read_data"
    VEND_CREDENTIALS = "vend_credentials"
    COMMIT_VERSION = "commit_version"
    COMMIT_VERSION_ANNOUNCED = "commit_version_announced"
    WRITE_JUDGE = "write_judge"
    EVENT_STREAM_OPENED = "event_stream_opened"
    LIST_PROJECTS = "list_projects"
    ACCESS_GRANT = "access_grant"
    ACCESS_REVOKE = "access_revoke"
    ACCESS_REVIEW = "access_review"
    ACCESS_SIMULATE = "access_simulate"
    ACCESS_SIMULATE_HYPOTHETICAL = "access_simulate_hypothetical"
    ACCESS_GRAPH = "access_graph"
    ACCESS_TUPLES_READ = "access_tuples_read"
    ACCESS_TUPLE_WRITE = "access_tuple_write"
    ACCESS_TUPLE_DELETE = "access_tuple_delete"
    ACCESS_LIST_OBJECTS = "access_list_objects"
    ACCESS_LIST_USERS = "access_list_users"
    ACCESS_EXPAND = "access_expand"
    MANAGED_ACCESS_SET = "managed_access_set"
    PROJECT_CREATE = "project_create"
    PROJECT_MEMBER_GRANT = "project_member_grant"
    PROJECT_MEMBER_REVOKE = "project_member_revoke"
    PRINCIPAL_DELETE = "principal_delete"
    PRINCIPAL_SEARCH = "principal_search"
    PRINCIPAL_NAMES = "principal_names"
    ROLE_CREATE = "role_create"
    ROLE_UPDATE = "role_update"
    ROLE_DELETE = "role_delete"
    ROLE_ASSIGN = "role_assign"
    ROLE_UNASSIGN = "role_unassign"
    ROLE_OWNER_ADD = "role_owner_add"
    ROLE_OWNER_REMOVE = "role_owner_remove"
    ERASURE_OBLIGATION_RECORDED = "erasure_obligation_recorded"
    ERASURE_REF_OBLIGED = "erasure_ref_obliged"
    ERASURE_HIDDEN_BRANCH_PURGED = "erasure_hidden_branch_purged"
    DEREGISTER_HIDDEN_BRANCH_PURGED = "deregister_hidden_branch_purged"
    ERASURE_OBLIGATION_VERIFIED = "erasure_obligation_verified"
    EXPIRE_VERSIONS = "expire_versions"
    CLONE_ENDING_FINISH = "clone_ending_finish"
    TRASH_RELEASE = "trash_release"
    TRASH_END = "trash_end"
    EVENTS_OWED_RETRY = "events_owed_retry"
    EVENTS_OWED_END = "events_owed_end"
    #: An earlier attempt's answer given again under its idempotency key: nothing ran.
    IDEMPOTENT_REPLAY = "idempotent_replay"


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
        **({"version": version} if version is not None else {}),
        columns=",".join(columns) if columns else ALL_COLUMNS,
        **fields,
    )


def audit(
    action: StrEnum,
    outcome: AuditOutcome,
    *,
    subject: str | None = None,
    resource: str | None = None,
    **fields: object,
) -> None:
    """Emit one audit record, or nothing when the trail is off.

    Args:
        action: A member of a closed vocabulary, `AuditAction` for a lakehouse service.
        outcome: The verdict, or how the action ended.
        subject: The verified principal's key.
        resource: The object acted on, spelled as the object its grants are held by, so one query joins every act on it.
            For a judgement of a name that has no object yet, the name's label (`fga_ids.addressed_object`).
        fields: More fields, each recorded as `audit.<name>`. Keep the values flat. One named like a field every record
            carries (`format`, `trace_id`, `route`) is dropped, so a record always says which door it came through.
    """
    if not _log.isEnabledFor(logging.INFO):
        return
    _records.add(1, {"action": action.value, "outcome": outcome.value})
    _log.info(
        "audit",
        extra={
            **{f"audit.{key}": value for key, value in fields.items()},
            "audit.format": AUDIT_FORMAT,
            "audit.action": action.value,
            "audit.outcome": outcome.value,
            "audit.trace_id": current_trace_id() or NO_TRACE,
            "audit.route": _route.get(),
            "audit.subject": subject or "",
            "audit.resource": resource or "",
        },
    )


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
