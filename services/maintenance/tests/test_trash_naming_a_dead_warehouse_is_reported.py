"""A dropped table's trash record may outlive its warehouse. Then the table can be neither undropped nor purged.

So the drift report names every trash record whose bucket no warehouse claims.
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from lakehouse.records.trash import TrashRecord
from maintenance.services.reconcile import _orphaned_trash


def _record(canonical_id: str, location: str) -> TrashRecord:
    now = datetime.now(UTC)
    return TrashRecord(id=canonical_id, uuid=str(uuid4()), kind="table", location=location, dropped_at=now, deadline=now, read_at=now)


@pytest.mark.parametrize(
    ("records", "orphaned"),
    [
        pytest.param(
            [("ns$gone", "s3://dead-wh/abc_ns$gone"), ("ns$kept", "s3://live-wh/def_ns$kept")],
            [("ns$gone", "s3://dead-wh/abc_ns$gone")],
            id="only-the-unclaimed-bucket",
        ),
        # These name no bucket, so nothing can be said about a warehouse.
        pytest.param([("ns$odd", "/not/an/s3/uri"), ("ns$empty", "")], [], id="location-naming-no-bucket"),
    ],
)
def test_trash_in_an_unclaimed_bucket_is_reported(records: list[tuple[str, str]], orphaned: list[tuple[str, str]]) -> None:
    found = _orphaned_trash([_record(record_id, location) for record_id, location in records], claimed={"live-wh"})

    assert [(o.id, o.location) for o in found] == orphaned
