"""A pass reports each dataset it worked on, as a COMPLETE or a FAIL run.

One report that cannot be sent takes neither the others nor the table's next pass with it.
"""

import asyncio

import pytest

from lakehouse.events.lineage_events import DatasetUuids
from maintenance.core.lineage_emit import UNRESOLVED
from maintenance.services.expiry import DatasetResult, FailedAt
from maintenance.services.table_pass import emit_pass_lineage


class _RecordingEmitter:
    """Records each report by its state, and raises on the table `raise_on` names."""

    def __init__(self, *, raise_on: str | None = None) -> None:
        self.raise_on = raise_on
        self.completed: list[str] = []
        self.failed: list[str] = []
        self.named: list[tuple[str | None, str | None]] = []

    async def _publish(self, table_id: str, sink: list[str], location: str | None, error: str | None) -> None:
        await asyncio.sleep(0)
        if self.raise_on is not None and self.raise_on == table_id:
            raise RuntimeError("mis-wired emitter")
        sink.append(table_id)
        self.named.append((location, error))

    async def emit_maintenance(self, *, table_id: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        await self._publish(table_id, self.completed, location, None)

    async def emit_maintenance_failed(self, *, table_id: str, error: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        await self._publish(table_id, self.failed, location, error)


def _material(n: int) -> list[DatasetResult]:
    """`n` datasets that each reclaimed something, which a COMPLETE run reports."""
    return [DatasetResult(uri=f"s3://b/{i:04d}_ns.tbl{i}", table_id=f"ns$tbl{i}", old_versions_removed=1) for i in range(n)]


@pytest.mark.parametrize(
    ("raise_on", "completed", "failed"),
    [
        pytest.param("ns$tbl1", ["ns$tbl0", "ns$tbl2"], ["ns$bad"], id="a-complete-publish"),
        pytest.param("ns$bad", ["ns$tbl0", "ns$tbl1", "ns$tbl2"], [], id="a-fail-publish"),
    ],
)
@pytest.mark.asyncio
async def test_a_raising_publish_on_either_lane_aborts_nothing(raise_on: str, completed: list[str], failed: list[str]) -> None:
    bad = DatasetResult(uri="s3://b/9999_ns.bad", table_id="ns$bad").fail(FailedAt.MAINTAIN, RuntimeError("boom"))
    first, *rest = _material(3)
    emitter = _RecordingEmitter(raise_on=raise_on)

    await emit_pass_lineage(emitter, [first, bad, *rest])

    assert (emitter.completed, emitter.failed) == (completed, failed)


@pytest.mark.parametrize(
    ("result", "lane"),
    [
        pytest.param(
            DatasetResult(uri="s3://b/0001_ns.t", table_id="ns$t", old_versions_removed=4).fail(FailedAt.AUTO_CLEANUP, OSError("denied")),
            "complete",
            id="a-failed-disarm-beside-a-reclaim",
        ),
        pytest.param(
            DatasetResult(uri="s3://b/0001_ns.t", table_id="ns$t").fail(FailedAt.AUTO_CLEANUP, OSError("denied")),
            None,
            id="a-failed-disarm-that-reclaimed-nothing",
        ),
        pytest.param(DatasetResult(uri="s3://b/0001_ns.t", table_id="ns$t", old_versions_removed=1), "complete", id="a-reclaim"),
        pytest.param(DatasetResult(uri="s3://b/0001_ns.t", table_id="ns$t"), None, id="a-pass-that-changed-nothing"),
        pytest.param(
            DatasetResult(uri="s3://b/0001_ns.t", table_id="ns$t").fail(FailedAt.MAINTAIN, RuntimeError("Commit conflict")), "fail", id="a-maintain-failure"
        ),
        pytest.param(
            DatasetResult(uri="s3://b/0001_ns.t", table_id="ns$t", old_versions_removed=2).fail(FailedAt.MAINTAIN, RuntimeError("cleanup blew up")),
            "fail",
            id="a-maintain-failure-after-partial-work",
        ),
        pytest.param(
            DatasetResult(uri="s3://b/0001_ns.t", table_id="ns$t", old_versions_removed=1).fail(FailedAt.OPEN, RuntimeError("not a dataset")),
            None,
            id="an-open-error",
        ),
        pytest.param(DatasetResult(uri="s3://b/0001_ns.t", table_id="ns$t").fail(FailedAt.REFS, RuntimeError("boom")), None, id="a-failure-before-maintenance"),
        pytest.param(DatasetResult(uri="s3://b/medallion", old_versions_removed=1), None, id="a-reclaim-no-table-id-names"),
        pytest.param(DatasetResult(uri="s3://b/medallion").fail(FailedAt.MAINTAIN, RuntimeError("nope")), None, id="a-maintain-failure-no-table-id-names"),
    ],
)
@pytest.mark.asyncio
async def test_the_lane_is_decided_by_the_work_done_unless_the_pass_failed(result: DatasetResult, lane: str | None) -> None:
    """A reader is told when a table changed and when its maintenance failed. A pass that changed nothing, one that failed
    before it began and a dataset the catalog does not name are not reported."""
    emitter = _RecordingEmitter()
    await emit_pass_lineage(emitter, [result])

    reached = "complete" if emitter.completed else "fail" if emitter.failed else None
    assert reached == lane, (emitter.completed, emitter.failed)
    if lane is not None:
        assert emitter.named == [(result.uri, result.error if lane == "fail" else None)], "an event names its table's location, and a FAIL its error"
