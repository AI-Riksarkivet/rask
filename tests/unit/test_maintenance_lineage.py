"""What the lineage event of a maintenance pass says about its table and its error."""

import asyncio
from typing import Any, cast

from lakehouse.events.lineage_events import DatasetUuids
from maintenance.core.lineage_emit import (
    UNRESOLVED,
    build_maintenance_fail_event,
    classify_retryable,
)
from maintenance.services.expiry import DatasetResult
from maintenance.services.table_pass import emit_pass_lineage


def _fail_event(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "table_id": "ns$table",
        "namespace": "ns",
        "job_namespace": "compaction",
        "run_id": "r-fail",
        "event_time": "2026-07-10T00:00:00Z",
        "error": "maintain: Commit conflict for version 42",
    }
    kwargs.update(overrides)
    return build_maintenance_fail_event(**kwargs)


def test_fail_event_caps_the_error_message() -> None:
    """An error of Lance may hold a whole Rust backtrace."""
    event = _fail_event(error="maintain: " + "x" * 5000)
    assert len(event["run"]["facets"]["errorMessage"]["message"]) == 1000


def test_fail_event_retryable_is_best_effort() -> None:
    """It is judged by the words of the message, since pylance 8.0.0 has no exception type for a conflict.

    A message that says neither is left without the field.
    """
    assert classify_retryable("maintain: Commit conflict for version 3") is True
    assert classify_retryable("maintain: retryable commit failure") is True
    assert classify_retryable("maintain: incompatible schema change") is False
    assert classify_retryable("maintain: NoSuchKey: data file gone") is None
    # These hold the word "retry" and mean the opposite.
    assert classify_retryable("maintain: operation is non-retryable") is False
    assert classify_retryable("maintain: commit failed: not retryable") is False
    assert classify_retryable("maintain: retries exhausted after 3 attempts") is False
    assert classify_retryable("maintain: retry limit exceeded") is False
    assert _fail_event(error="maintain: Commit conflict")["run"]["facets"]["errorMessage"]["retryable"] is True
    assert "retryable" not in _fail_event(error="maintain: NoSuchKey")["run"]["facets"]["errorMessage"]


class _RecordingEmitter:
    """Keeps the table and location of each pass it is told about, and the error of each that failed."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self.failed_calls: list[tuple[str, str | None, str]] = []

    async def emit_maintenance(self, *, table_id: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        self.calls.append((table_id, location))

    async def emit_maintenance_failed(self, *, table_id: str, error: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        self.failed_calls.append((table_id, location, error))


def _named(table: str, **kw: Any) -> DatasetResult:
    """The result of a pass over the table `table`."""
    return DatasetResult(uri=f"s3://b/{table}", table_id=table, **kw)


def test_a_pass_is_named_only_by_the_table_its_manifest_row_named(tmp_path: Any) -> None:
    """Somebody wrote another table's name into the metadata of their own table.

    The pass must not be recorded against that other table. One over files that belong to no table is not recorded at all.
    """
    import lance
    import pyarrow as pa

    from catalog.core.provenance_stamp import declare_dataset_id
    from maintenance.services.expiry import ExpiryPolicy, ExpiryTarget, expire_versions

    forged = "victim$payroll"
    named, unnamed = str(tmp_path / "0d9c6f3e-7b2a-4c1e-9f5d-2a8b3c4d5e6f"), str(tmp_path / "medallion" / "served")
    for uri in (named, unnamed):
        lance.write_dataset(declare_dataset_id(pa.table({"v": [1]}), forged), uri, mode="create")
        lance.write_dataset(pa.table({"v": [2]}), uri, mode="append")  # a second version, so the pass has one to delete
    policy = ExpiryPolicy(older_than=None, retain_versions=1)

    results = [
        expire_versions(ExpiryTarget(uri=named, storage_options={}, write_options={}, table_id="cleaned$plain"), policy),
        expire_versions(ExpiryTarget(uri=unnamed, storage_options={}, write_options={}), policy),
    ]
    assert [(r.error, r.old_versions_removed) for r in results] == [(None, 1), (None, 1)], results

    emitter = _RecordingEmitter()
    asyncio.run(emit_pass_lineage(cast(Any, emitter), results))
    assert emitter.calls == [("cleaned$plain", named)], "a pass was named by a stamp"
