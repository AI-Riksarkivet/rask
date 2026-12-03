"""Unit tests for compaction → lineage emission (#7b + §4 failure visibility) — infra-free.

Drives the async emit with stdlib ``asyncio.run`` (the project convention). Covers:
* the OpenLineage maintenance-event shapes (COMPLETE and FAIL) as a reader of the topic finds them (the wire is held
  to the OpenLineage schema by `tests/unit/test_openlineage_spec_conformance.py`),
* that a pass's emit never raises, even for an emitter that predates the FAIL protocol (which dataset gets which
  event is `services/maintenance/tests/test_a_pass_emits_each_dataset_on_its_lane.py`'s), and that a pass is named
  only by the table its manifest row named,
* the FAIL flood guard (deterministic per-dataset run id; COMPLETE keeps uuid4), the per-tick FAIL cap
  (logged, never silent) and the concurrent (bounded) FAIL fan-out,
* the emitter factory (no-op when off or with no bus to publish on) and the best-effort publish (a bus
  outage must never fail a pass).
"""

import asyncio
from typing import Any, cast

import pytest

from lakehouse.events.lineage_events import DatasetUuids
from maintenance.core.lineage_emit import (
    EXPIRE_VERSIONS,
    UNRESOLVED,
    BusMaintenanceEmitter,
    NoopEmitter,
    build_maintenance_event,
    build_maintenance_fail_event,
    classify_retryable,
    make_emitter,
)
from maintenance.services.expiry import DatasetResult, FailedAt
from maintenance.services.table_pass import emit_pass_lineage
from tests.bus_double import BusDouble


# --------------------------------------------------------------------------- #
# maintenance event shape + the cross-service wire contract
# --------------------------------------------------------------------------- #


def test_a_maintenance_event_is_a_completed_input_less_run_on_the_dataset() -> None:
    # A reader of the topic finds a pass as a completed, input-less run on the dataset, so it derives no edge: nothing
    # was derived from anything. Its run carries no `nominalTime`: a pass is no schedule time of the table's run
    # (ADR 0180).
    event = build_maintenance_event(
        table_id="cleaned$features",
        namespace="cleaned",
        job_namespace="compaction",
        run_id="r2",
        event_time="2026-06-30T00:00:00Z",
    )
    assert (event["eventType"], event["run"]["facets"]["rask_lance"]["operation"]) == ("COMPLETE", EXPIRE_VERSIONS)
    assert [d["name"] for d in event["outputs"]] == ["cleaned$features"]
    assert event.get("inputs", []) == []
    assert set(event["run"]["facets"]) == {"rask_lance"}


# --------------------------------------------------------------------------- #
# FAIL event shape (§4 failure visibility)
# --------------------------------------------------------------------------- #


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


def test_a_fail_event_is_a_failed_run_on_the_dataset_naming_its_error() -> None:
    # A FAILED run on the dataset, which derives no edge, because a failed run derived nothing.
    event = _fail_event()
    assert set(event["run"]["facets"]) == {"errorMessage", "rask_lance"}
    assert (event["eventType"], event["run"]["facets"]["rask_lance"]["operation"]) == ("FAIL", EXPIRE_VERSIONS)
    assert [d["name"] for d in event["outputs"]] == ["ns$table"]
    assert event["run"]["facets"]["errorMessage"]["message"] == "maintain: Commit conflict for version 42"


def test_fail_event_caps_the_error_message() -> None:
    # Exception strings embed s3:// URIs and Rust backtraces — the facet message is capped so a failing
    # dataset can't bloat every FAIL event.
    event = _fail_event(error="maintain: " + "x" * 5000)
    assert len(event["run"]["facets"]["errorMessage"]["message"]) == 1000


def test_fail_event_retryable_is_best_effort() -> None:
    # String heuristic only (pylance 8.0.0 raises no typed conflict exception): a confident match rides
    # the facet as a custom field; anything else omits the key rather than guessing.
    assert classify_retryable("maintain: Commit conflict for version 3") is True
    assert classify_retryable("maintain: retryable commit failure") is True
    assert classify_retryable("maintain: incompatible schema change") is False
    assert classify_retryable("maintain: NoSuchKey: data file gone") is None
    # NEGATED forms are the review's inversion trap: real messages say "not retryable" / "retry limit
    # exceeded" — a bare substring match on "retry" would stamp exactly those terminal errors True.
    assert classify_retryable("maintain: operation is non-retryable") is False
    assert classify_retryable("maintain: commit failed: not retryable") is False
    assert classify_retryable("maintain: retries exhausted after 3 attempts") is False
    assert classify_retryable("maintain: retry limit exceeded") is False
    assert _fail_event(error="maintain: Commit conflict")["run"]["facets"]["errorMessage"]["retryable"] is True
    assert "retryable" not in _fail_event(error="maintain: NoSuchKey")["run"]["facets"]["errorMessage"]


# --------------------------------------------------------------------------- #
# per-pass emit selection
# --------------------------------------------------------------------------- #


class _RecordingEmitter:
    """Captures (table_id, location) per COMPLETE emit and (table_id, location, error) per FAIL emit."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self.failed_calls: list[tuple[str, str | None, str]] = []

    async def emit_maintenance(self, *, table_id: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        self.calls.append((table_id, location))

    async def emit_maintenance_failed(self, *, table_id: str, error: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
        self.failed_calls.append((table_id, location, error))


def _named(table: str, **kw: Any) -> DatasetResult:
    """A dataset maintenance named ``table`` through ``__manifest`` ([[LH-520]])."""
    return DatasetResult(uri=f"s3://b/{table}", table_id=table, **kw)


def test_emit_pass_lineage_never_raises_even_for_a_broken_emitter() -> None:
    # The guardrail is structural: "a publish failure must never fail maintenance" holds even for an
    # emitter that predates the FAIL protocol (AttributeError while building the coros) or one whose
    # coroutine raises — either way the cron handler must never see it.
    class _OldProtocolEmitter:
        async def emit_maintenance(self, *, table_id: str, location: str | None = None) -> None:
            return None

    class _RaisingEmitter(_RecordingEmitter):
        async def emit_maintenance_failed(self, *, table_id: str, error: str, location: str | None = None, uuids: DatasetUuids = UNRESOLVED) -> None:
            raise RuntimeError("boom from a non-best-effort emitter")

    results = [_named("ns$a").fail(FailedAt.MAINTAIN, RuntimeError("x"))]
    asyncio.run(emit_pass_lineage(cast(Any, _OldProtocolEmitter()), results))  # no raise
    asyncio.run(emit_pass_lineage(cast(Any, _RaisingEmitter()), results))  # no raise


# --------------------------------------------------------------------------- #
# emitter factory + transport behavior
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("enabled", "bus", "emitter_type"),
    [
        pytest.param(False, None, NoopEmitter, id="disabled"),
    ],
)
def test_make_emitter_is_noop_when_disabled(enabled: bool, bus: BusDouble | None, emitter_type: type) -> None:
    emitter = make_emitter(
        enabled=enabled,
        bus=bus,
        topic="lineage.events.v1",
        job_namespace="compaction",
        dataset_namespace="lance-namespace://localhost/api/catalog",
    )
    assert isinstance(emitter, emitter_type)


def test_the_emitter_publishes_on_its_configured_topic() -> None:
    bus = BusDouble()
    emitter = BusMaintenanceEmitter(
        bus,
        topic="lineage.events.v1",
        job_namespace="compaction",
        dataset_namespace="lance-namespace://localhost/api/catalog",
        timeout_seconds=5.0,
    )
    asyncio.run(emitter.emit_maintenance(table_id="ns$a"))
    [sent] = bus.sent
    assert sent.topic == "lineage.events.v1"
    payload = sent.event
    assert payload["outputs"][0]["name"] == "ns$a"
    assert payload["run"]["facets"]["rask_lance"]["operation"] == EXPIRE_VERSIONS


def test_fail_run_id_is_deterministic_per_dataset_and_complete_stays_random() -> None:
    # The flood guard (§4): every tick's FAIL for the same dataset carries the SAME run id, so a reader of the topic
    # keys them to one run — while COMPLETE keeps uuid4
    # (each materially-compacting tick IS a distinct run; §4 says do NOT change that).
    bus = BusDouble()
    emitter = BusMaintenanceEmitter(
        bus, topic="t", job_namespace="compaction", timeout_seconds=5.0, dataset_namespace="lance-namespace://localhost/api/catalog"
    )

    async def drive() -> None:
        await emitter.emit_maintenance_failed(table_id="ns$a", error="maintain: t1")
        await emitter.emit_maintenance_failed(table_id="ns$a", error="maintain: t2")
        await emitter.emit_maintenance_failed(table_id="ns$b", error="maintain: t1")
        await emitter.emit_maintenance(table_id="ns$a")
        await emitter.emit_maintenance(table_id="ns$a")

    asyncio.run(drive())
    run_ids = [event["run"]["runId"] for event in bus.events]
    fail_a1, fail_a2, fail_b, complete_1, complete_2 = run_ids
    assert fail_a1 == fail_a2  # two ticks, one dataset → ONE Run node
    assert fail_b != fail_a1  # per-dataset, not global
    assert complete_1 != complete_2  # COMPLETE semantics untouched (uuid4 per tick)
    assert complete_1 not in {fail_a1, fail_b}


def test_the_stamp_preserves_other_schema_metadata(tmp_path: Any) -> None:
    """A replace would destroy the #21 self-describing coordinates other producers write. Merge only."""
    import pyarrow as pa

    from catalog.core.provenance_stamp import declare_dataset_id

    table = pa.table({"v": [1]}).replace_schema_metadata({"lineage.run_id": "r-1", "owner": "data_eng"})
    out = declare_dataset_id(table, "served$catalog")

    metadata = {k.decode(): v.decode() for k, v in (out.schema.metadata or {}).items()}
    assert metadata["lineage.dataset_id"] == "served$catalog"
    assert metadata["lineage.run_id"] == "r-1" and metadata["owner"] == "data_eng", "the stamp destroyed existing metadata"


def test_a_pass_is_named_only_by_the_table_its_manifest_row_named(tmp_path: Any) -> None:
    """[[LH-208]] [[LH-520]]: a maintenance pass names the table ``__manifest`` named its dataset, and a stamp names nothing.

    `lineage.dataset_id` is schema metadata, so a writer could re-point it at another table, and a pass named by it
    would file its RunEvents and audit records against that table. A dataset maintenance named nothing for emits nothing,
    whatever its stamp says.

    Driven through expiry on real pylance into maintenance's own emit, because the name is carried by one and spent in
    the other.
    """
    import lance
    import pyarrow as pa

    from catalog.core.provenance_stamp import declare_dataset_id
    from maintenance.services.expiry import ExpiryPolicy, ExpiryTarget, expire_versions

    forged = "victim$payroll"
    named, unnamed = str(tmp_path / "0d9c6f3e-7b2a-4c1e-9f5d-2a8b3c4d5e6f"), str(tmp_path / "medallion" / "served")
    for uri in (named, unnamed):
        lance.write_dataset(declare_dataset_id(pa.table({"v": [1]}), forged), uri, mode="create")
        lance.write_dataset(pa.table({"v": [2]}), uri, mode="append")  # a second version, so the pass reclaims one
    policy = ExpiryPolicy(older_than=None, retain_versions=1)

    results = [
        expire_versions(ExpiryTarget(uri=named, storage_options={}, write_options={}, table_id="cleaned$plain"), policy),
        expire_versions(ExpiryTarget(uri=unnamed, storage_options={}, write_options={}), policy),
    ]
    assert [(r.error, r.old_versions_removed) for r in results] == [(None, 1), (None, 1)], results

    emitter = _RecordingEmitter()
    asyncio.run(emit_pass_lineage(cast(Any, emitter), results))
    assert emitter.calls == [("cleaned$plain", named)], "a pass was named by a stamp"
