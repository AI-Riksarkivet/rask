"""The purge tries a refused trash record again after those with fewer attempts.

An operator who thinks the queue is stuck reads the number of attempts in the log line.
"""

from maintenance.services.purge import RefusedRecord, refusal_log_entry


def test_a_recorded_refusal_reports_its_attempt_count() -> None:
    entry = refusal_log_entry(RefusedRecord(kind="table", id="ns$t", reason="outside the maintained estate", attempts=3))

    assert entry == {"id": "table:ns$t", "reason": "outside the maintained estate", "attempts": 3}
