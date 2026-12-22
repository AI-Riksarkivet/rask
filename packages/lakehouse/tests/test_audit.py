"""The compliance audit trail: the record of a decision, the count of records, and the switch that turns the trail off."""

import contextvars
import logging
from collections.abc import Callable
from uuid import UUID

import pytest

from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction, AuditOutcome, audit, configure_audit, serving_route
from lakehouse.process.correlation import continuing


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[tuple[dict[str, object], int]]]:
    """Reads the trail's own count of what it emitted: each series' attributes and its value."""
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint

    from lakehouse.governed import audit as trail

    reader = InMemoryMetricReader()
    monkeypatch.setattr(trail, "_records", MeterProvider(metric_readers=[reader]).get_meter("lance.audit").create_counter("audit.records"))

    def read() -> list[tuple[dict[str, object], int]]:
        data = reader.get_metrics_data()
        scopes = [scope for resource in (data.resource_metrics if data is not None else []) for scope in resource.scope_metrics]
        points = [point for scope in scopes for metric in scope.metrics for point in metric.data.data_points]
        return [({**(point.attributes or {})}, int(point.value)) for point in points if isinstance(point, NumberDataPoint)]

    return read


#: Every field a compliance query may name. A field renamed, retyped or dropped here needs a new major `audit.format`, and
#: a field added to every record a new minor one.
_GOLDEN_2_2 = {
    "audit.format": "2.2",
    "audit.action": "authz",
    "audit.outcome": "allow",
    "audit.trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    "audit.route": "POST /v1/table/{id}/drop",
    "audit.subject": "alice",
    "audit.resource": "table:db$t",
    "audit.relation": "can_write_data",
}


def test_audit_emits_the_golden_record_of_its_format(
    caplog: pytest.LogCaptureFixture, counted: Callable[[], list[tuple[dict[str, object], int]]], off_schema_audit_records: list[str]
) -> None:
    """The log path can lose a record, so each is also counted on the metric path: a store holding fewer has lost some.

    A field a caller names like one of the envelope's does not replace it. A record that does not fit its action's schema is
    emitted all the same, and reported.
    """

    def a_request_to_the_drop_door() -> None:
        serving_route("POST /v1/table/{id}/drop")
        with continuing("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"):
            taken = {"format": "9", "trace_id": "another", "route": "drop", "id": "mine"}
            audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, subject="alice", resource="table:db$t", relation="can_write_data", **taken)

    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        configure_audit(enabled=True)
        # Run in a context of its own, as each request is, so the route it names does not leak into the next test.
        contextvars.copy_context().run(a_request_to_the_drop_door)
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, subject="alice", resource="table:db$t", relation="can_write_data")
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, subject="alice", resource="table:db$t", relation="can_write_data", colour="blue")

    captured = [{k: v for k, v in r.__dict__.items() if k.startswith("audit.")} for r in caplog.records if r.name == AUDIT_LOGGER]
    assert len({UUID(record.pop("audit.id")) for record in captured}) == 3
    outside_a_request = {**_GOLDEN_2_2, "audit.trace_id": "-", "audit.route": "-"}
    assert captured == [_GOLDEN_2_2, outside_a_request, {**outside_a_request, "audit.colour": "blue"}]
    assert counted() == [({"action": "authz", "outcome": "allow"}, 3)]
    assert off_schema_audit_records == ["authz: audit.colour: Extra inputs are not permitted"]
    off_schema_audit_records.clear()


def test_configure_audit_disabled_drops_every_event(caplog: pytest.LogCaptureFixture, counted: Callable[[], list[tuple[dict[str, object], int]]]) -> None:
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        configure_audit(enabled=False)
        audit(AuditAction.AUTHZ, AuditOutcome.DENY, subject="bob", resource="table:x", relation="can_read_data")
        audit(AuditAction.AUTHN, AuditOutcome.SUCCESS, subject="alice")
    assert [record for record in caplog.records if record.name == AUDIT_LOGGER] == []
    assert counted() == []
