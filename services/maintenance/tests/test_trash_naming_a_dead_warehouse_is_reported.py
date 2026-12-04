"""Trash pointing at a bucket no warehouse claims is REPORTED, not silent.

[[LH-102]]. A trash record names the location of a dropped table so it can be undropped inside the
retention window. Deleting its warehouse removes the registry entry that made that location
maintainable — so the record outlives it, promising a recovery the estate cannot perform and holding
a purge slot it can never use.

Measured live 2026-09-20: a full non-destructive census of the expired queue read
`due=877 would_purge=8 refused=869`, every one of the 869 refused `outside the maintained estate`,
across 45 deleted warehouses. None of it appeared in the drift report — the reconcile had nine
categories and trash was in none of them, so the only surface that knew was a purge refusal nobody
reads.

REPORTED, NEVER GATING, and that is not timidity. The gate's job is to prove the storage state is
understood BEFORE the purge spends its delete permission; gating on this would deadlock, because the
purge is the thing that cannot reclaim these and no amount of waiting changes that. It joins
`NON_GATING_CATEGORIES` beside the other two that are counted, named, and excluded from `total`.

Keyed on the BUCKET rather than the warehouse id, because the two are separate fields on a warehouse
record — keying on the id would report a record as orphaned while it is perfectly reachable.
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
        pytest.param([("ns$gone", "s3://dead-wh/abc_ns$gone")], [("ns$gone", "s3://dead-wh/abc_ns$gone")], id="unclaimed-bucket"),
        # Malformed is not orphaned, and a report whose value is that it does not guess must not guess.
        pytest.param([("ns$odd", "/not/an/s3/uri"), ("ns$empty", "")], [], id="location-naming-no-bucket"),
    ],
)
def test_trash_in_an_unclaimed_bucket_is_reported(records: list[tuple[str, str]], orphaned: list[tuple[str, str]]) -> None:
    found = _orphaned_trash([_record(record_id, location) for record_id, location in records], claimed={"live-wh"})

    assert [(o.id, o.location) for o in found] == orphaned
