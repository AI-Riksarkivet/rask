"""A pass that deletes old versions of a table leaves an `expire_versions` record in the audit trail.

It names the table as `table:<uuid>`, as the rest of the trail and the table's grants do.
"""

import logging

import pytest

from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed.audit import AUDIT_LOGGER, configure_audit
from maintenance.services.expiry import DatasetResult
from maintenance.services.table_pass import _record_dataset_outcome


_TABLE_UUID = "5f0c3b1e-9d2a-4c6b-8e7f-1a2b3c4d5e6f"
#: A pass that reclaimed five versions of one table.
_RECLAIMED = DatasetResult(
    uri="s3://lance-catalog/medallion/bronze",
    table_id="bronze$events",
    uuids=DatasetUuids(table_uuid=_TABLE_UUID),
    old_versions_removed=5,
    bytes_removed=7567,
    duration_seconds=4.25,
)


def _arm(caplog: pytest.LogCaptureFixture) -> None:
    """Turns the trail on as a service does.

    `caplog.at_level(..., logger=AUDIT_LOGGER)` would set the audit logger's level itself, and hide a trail that is off.
    """
    caplog.set_level(logging.INFO)
    configure_audit(enabled=True)


@pytest.mark.parametrize(
    ("result", "recorded"),
    [
        pytest.param(_RECLAIMED, [("expire_versions", f"table:{_TABLE_UUID}", "bronze$events")], id="a-pass-that-reclaimed-versions"),
        pytest.param(_RECLAIMED.model_copy(update={"old_versions_removed": 0}), [], id="a-converged-dataset"),
    ],
)
def test_a_pass_reaches_the_trail_by_its_tables_object_only_when_it_reclaimed_something(
    caplog: pytest.LogCaptureFixture, result: DatasetResult, recorded: list[tuple[str, str, str]]
) -> None:
    """Most passes find nothing to do, and a record of each would bury the others."""
    _arm(caplog)

    _record_dataset_outcome(result, subject="service-maintenance")

    trail = [r for r in caplog.records if r.name == AUDIT_LOGGER]
    assert [(getattr(r, "audit.action"), getattr(r, "audit.resource"), getattr(r, "audit.table", None)) for r in trail] == recorded
