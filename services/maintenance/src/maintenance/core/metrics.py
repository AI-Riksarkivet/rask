"""The maintenance service's metrics, and the functions that record them.

An alert reads `rate()` or `increase()`, which see nothing when a series first appears at 1. So each `create_*_series`
adds 0 to every series an alert reads when the worker starts, and a `record_*` that takes a count is called with 0 too.
No label is a table's name or an error's text, which would grow a series per value.
"""

from typing import Literal, get_args

from opentelemetry import metrics

from lakehouse.events.signing import RefusalReason


#: Why the catalog refused a table's id: its vend door answered 403, or 404 naming the table or namespace absent.
type CatalogRefusal = Literal["vend_denied", "table_not_governed"]

_meter = metrics.get_meter("lance.maintenance")

_versions_removed = _meter.create_counter(
    "maintenance.versions.removed",
    unit="{version}",
    description="Superseded Lance versions a table's pass deleted.",
)
#: Counts superseded versions only; `maintenance.trash.bytes_reclaimed` counts what dropped tables held.
_bytes_reclaimed = _meter.create_counter(
    "maintenance.bytes.reclaimed",
    unit="By",
    description="Bytes freed by deleting superseded Lance versions in a table's pass.",
)
_refused = _meter.create_counter(
    "maintenance.datasets.refused",
    unit="{dataset}",
    description="Datasets the maintenance pass refused to touch, by the gate that refused (`refused_by`).",
)

#: Its own series because the refused count is high on a healthy estate, so an alert on it cannot see one table.
_tables_parked = _meter.create_counter(
    "maintenance.tables.parked",
    unit="{dataset}",
    description="Datasets a pass left untouched because the catalog refused their table id, by `refused_by`.",
)

_unrecorded_bases = _meter.create_counter(
    "maintenance.bases.unrecorded",
    unit="{base}",
    description="Base paths a table declares that neither the configuration nor the catalog's record allows, counted on each pass that sees them.",
)
#: The flag never clears, and pylance 11 and lancedb 0.34 cannot open a table that carries it.
_mixed_file_versions = _meter.create_counter(
    "maintenance.datasets.mixed_file_versions",
    unit="{dataset}",
    description="Datasets whose data files are at more than one Lance file version (reader flag 256), counted each time maintenance opens one.",
)
#: A writer's vended credential can overwrite a committed file in place, and no session policy refuses that.
_overwritten_files = _meter.create_counter(
    "maintenance.files.overwritten",
    unit="{file}",
    description="Committed files that differ from what the catalog recorded at their commit, counted on each pass that sees them.",
)
#: Only a compaction frees these bytes, and the compaction gate refuses such a table.
_base_fragments_holding_deleted_rows = _meter.create_counter(
    "maintenance.base_fragments.holding_deleted_rows",
    unit="{fragment}",
    description="Fragments keeping deleted rows' bytes in their table's data directory on a data base, counted each time maintenance expires their table.",
)


_failed = _meter.create_counter(
    "maintenance.datasets.failed",
    unit="{dataset}",
    description="Datasets the maintenance pass could not complete, by error class. A refusal is not a failure: see maintenance.datasets.refused.",
)


_trash_purged = _meter.create_counter(
    "maintenance.trash.purged",
    unit="{record}",
    description="Expired trash records whose bytes were deleted and whose grants were revoked.",
)
_trash_refused = _meter.create_counter(
    "maintenance.trash.purge_refused",
    unit="{record}",
    description="Expired trash records the purge refused: still registered, outside the maintained estate, at a control prefix, or a failed revoke.",
)
_trash_bytes = _meter.create_counter(
    "maintenance.trash.bytes_reclaimed",
    unit="By",
    description="Bytes freed by the expired-trash purge.",
)

_drift_items = _meter.create_gauge(
    "maintenance.drift.items",
    unit="{item}",
    description="Items the last drift report that checked the category found, by category. Every replica exports the same counts.",
)
_trash_planned = _meter.create_counter(
    "maintenance.trash.purge_planned",
    unit="{record}",
    description="Expired trash records a dry run would have purged. An upper bound: the catalog, a location that is no dataset and a "
    "failing delete can each still refuse one, and a dry run asks none of them.",
)

_KINDS = ("table", "namespace")


#: The denominator the alert `MaintenanceRefusalsRising` divides by.
_datasets_swept = _meter.create_counter(
    "maintenance.datasets.swept",
    unit="{dataset}",
    description="Datasets a table's pass reached, including those its policy skipped.",
)


type SignatureDoor = Literal["maintenance-arrival"]

_signature_refused = _meter.create_counter(
    "maintenance.signature.refused",
    unit="{event}",
    description="Events refused because no listed signer's published key verifies their signature, by door and reason. "
    "A refused event is acknowledged and nothing acts on it.",
)
_signature_would_refuse = _meter.create_counter(
    "maintenance.signature.would_refuse",
    unit="{event}",
    description="Events a door in observe mode acted on although enforcing would have refused them, or could not read the keys to decide, by door and reason.",
)


def create_signature_refused_series() -> None:
    """Create every door and reason series of the refused count at 0.

    Call it after `opentelemetry-instrument` has installed the MeterProvider: an add made before then is dropped
    (opentelemetry-sdk 1.44.0).
    """
    for door in get_args(SignatureDoor.__value__):
        for reason in get_args(RefusalReason.__value__):
            _signature_refused.add(0, {"lance.maintenance.door": door, "lance.maintenance.reason": reason})


def record_signature_refused(*, door: SignatureDoor, reason: str) -> None:
    """Count one event `door` refused."""
    _signature_refused.add(1, {"lance.maintenance.door": door, "lance.maintenance.reason": reason})


def record_signature_would_refuse(*, door: SignatureDoor, reason: str) -> None:
    """Count one event `door` acted on that enforcing would have refused."""
    _signature_would_refuse.add(1, {"lance.maintenance.door": door, "lance.maintenance.reason": reason})


def record_dataset_swept() -> None:
    """Count one dataset a pass reached."""
    _datasets_swept.add(1)


def record_trash_purge(
    *,
    purged_by_kind: dict[str, int],
    refused_by_kind: dict[str, int],
    bytes_reclaimed: int,
    planned_by_kind: dict[str, int] | None = None,
    dry_run: bool = False,
) -> None:
    """Record one run of the purge, zeros included, so a run that purged nothing differs from no run.

    Every point carries `dry_run`, since a preview counts its refusals as a real run does.
    """
    # A string: GreptimeDB v1.1.1 drops a boolean attribute, which would merge the two series.
    attributes = {"lance.maintenance.dry_run": "true" if dry_run else "false"}
    planned_by_kind = planned_by_kind or {}
    for kind in _KINDS:
        by_kind = {**attributes, "lance.maintenance.kind": kind}
        _trash_purged.add(purged_by_kind.get(kind, 0), by_kind)
        _trash_refused.add(refused_by_kind.get(kind, 0), by_kind)
        _trash_planned.add(planned_by_kind.get(kind, 0), by_kind)
    _trash_bytes.add(bytes_reclaimed, attributes)


def record_reclaimed(*, versions_removed: int, bytes_removed: int = 0) -> None:
    """Record what one pass expired, zeros included."""
    _versions_removed.add(versions_removed)
    _bytes_reclaimed.add(bytes_removed)


def record_refused(datasets: int, refused_by: str | None = None) -> None:
    """Record how many datasets a pass refused, by the gate that refused them (`DatasetResult.refused_by`).

    A pass that refused nothing names no gate, and its zero carries no label.
    """
    _refused.add(datasets, {"lance.maintenance.refused_by": refused_by} if refused_by else None)


_tasks_completed = _meter.create_counter(
    "maintenance.tasks.completed",
    unit="{task}",
    description="Maintenance tasks their worker ran to the end and acknowledged, by kind.",
)
_tasks_ended = _meter.create_counter(
    "maintenance.tasks.ended",
    unit="{task}",
    description="Maintenance tasks ended on their last delivery, by kind, or `unreadable` for a message no task parses.",
)
#: A replica ends itself only at twice the bound (`MAINTENANCE_MAX_PASS_SECONDS`); until then this count is the only sign.
_passes_overran = _meter.create_counter(
    "maintenance.passes.overran",
    unit="{task}",
    description="Maintenance tasks still running past their bound, by kind.",
)


_tasks_retried = _meter.create_counter(
    "maintenance.tasks.retried",
    unit="{task}",
    description="Maintenance tasks handed back for another delivery after their run failed, by kind.",
)
#: The SDK's default boundaries have none between 0 and 5, and would put every pass under 5 s in one bucket.
_task_duration = _meter.create_histogram(
    "maintenance.tasks.duration",
    unit="s",
    description="Seconds from the claim on a task's table to the task's acknowledgement, by kind, for tasks that completed.",
    explicit_bucket_boundaries_advisory=[0.1, 0.5, 1.0, 5.0, 15.0, 60.0, 300.0, 900.0, 1800.0, 3600.0],
)

#: The boundaries run up to the day a task is kept (the stream's max age in `chart/templates/nats-stream-job.yaml`).
_task_wait = _meter.create_histogram(
    "maintenance.tasks.wait",
    unit="s",
    description="Seconds from a task's queuing to its first delivery to a worker, by kind.",
    explicit_bucket_boundaries_advisory=[0.1, 0.5, 1.0, 5.0, 15.0, 60.0, 300.0, 900.0, 3600.0, 21600.0, 86400.0],
)
#: The only count that shows a worker dying with a task in hand.
_tasks_redelivered = _meter.create_counter(
    "maintenance.tasks.redelivered",
    unit="{delivery}",
    description="Deliveries of a maintenance task past its first, by kind, whatever brought it back.",
)

#: How the worker settled a store event: `held` a pass for its table; `ignored`, since it asks for none or one is held
#: already; `retried`; `unreadable`, as no store event; or `ended` on its last delivery.
type StoreEventOutcome = Literal["held", "ignored", "retried", "unreadable", "ended"]

_store_events_settled = _meter.create_counter(
    "maintenance.store_events.settled",
    unit="{event}",
    description="Store events the worker settled, by outcome: held, ignored, retried, unreadable, ended.",
)
#: How the worker settled a commit announcement: `held` or queued its task; `covered` by a task held already; `ignored`,
#: since it asks for none; `refused`, since no listed signer's key verifies it; `retried`; `unreadable`, as no event
#: envelope; or `ended` on its last delivery.
type ArrivalOutcome = Literal["held", "covered", "ignored", "refused", "retried", "unreadable", "ended"]

_arrivals_settled = _meter.create_counter(
    "maintenance.arrivals.settled",
    unit="{event}",
    description="Commit announcements the worker settled, by outcome: held, covered, ignored, refused, retried, unreadable, ended.",
)
#: A schedule refused every time is a table whose pass never comes.
_schedules_not_queued = _meter.create_counter(
    "maintenance.schedules.not_queued",
    unit="{schedule}",
    description="Fired schedules the work queue refused or did not answer, each given back to be moved again.",
)

#: These gauges export nothing until first set, and then their last value at every collection. So a process that runs no
#: sampler exports no false 0, and a read the bus did not answer leaves the last value standing.
_queue_messages = _meter.create_gauge(
    "maintenance.queue.messages",
    unit="{message}",
    description="Messages a maintenance stream holds, by stream, as the worker last sampled it.",
)
#: The exporter appends the unit, so the alert rules read `maintenance_queue_oldest_seconds`.
_queue_oldest = _meter.create_gauge(
    "maintenance.queue.oldest",
    unit="s",
    description="Age of the oldest message a work-queue stream holds (0 when it holds none), by stream, as the worker last sampled it.",
)
_queue_waiting = _meter.create_gauge(
    "maintenance.queue.waiting",
    unit="{message}",
    description="Messages a maintenance durable consumer has not yet delivered, by consumer, as the worker last sampled it.",
)
_queue_ack_pending = _meter.create_gauge(
    "maintenance.queue.ack_pending",
    unit="{message}",
    description="Deliveries a maintenance durable consumer awaits an acknowledgement for, by consumer, as the worker last sampled it.",
)
_queue_redelivered = _meter.create_gauge(
    "maintenance.queue.redelivered",
    unit="{message}",
    description="Messages a maintenance durable consumer has delivered more than once and not yet settled, by consumer, as the worker last sampled it.",
)
#: A stream or consumer the chart's stream Job never made shows here on every sample.
_queue_unsampled = _meter.create_counter(
    "maintenance.queue.unsampled",
    unit="{read}",
    description="Reads of a maintenance stream's or durable consumer's state the bus did not answer, by stream or consumer.",
)


type BucketEventsOutcome = Literal["configured", "without", "unknown"]

#: A counter, since any replica may run an audit and only their sum is what the audits found.
_store_event_buckets_checked = _meter.create_counter(
    "maintenance.store_event_buckets.checked",
    unit="{bucket}",
    description="Governed buckets the hourly audit asked the store about, by whether each sends its object writes as events: configured, without, unknown.",
)


def record_store_event_bucket_checked(*, outcome: BucketEventsOutcome) -> None:
    """Count one governed bucket the audit asked about."""
    _store_event_buckets_checked.add(1, {"lance.maintenance.outcome": outcome})


def create_task_series(kinds: tuple[str, ...]) -> None:
    """Create at 0, when the worker starts, every series its alerts read.

    Args:
        kinds: The task kinds, each a series of every task counter.
    """
    for kind in kinds:
        for counter in (_tasks_completed, _tasks_ended, _passes_overran, _tasks_retried, _tasks_redelivered):
            counter.add(0, {"lance.maintenance.kind": kind})
    _tasks_ended.add(0, {"lance.maintenance.kind": "unreadable"})
    for outcome in get_args(StoreEventOutcome.__value__):
        _store_events_settled.add(0, {"lance.maintenance.outcome": outcome})
    for outcome in get_args(ArrivalOutcome.__value__):
        _arrivals_settled.add(0, {"lance.maintenance.outcome": outcome})
    _schedules_not_queued.add(0)
    _datasets_swept.add(0)
    for outcome in get_args(BucketEventsOutcome.__value__):
        _store_event_buckets_checked.add(0, {"lance.maintenance.outcome": outcome})
    for refused_by in get_args(CatalogRefusal.__value__):
        _tables_parked.add(0, {"lance.maintenance.refused_by": refused_by})
    for kind in _KINDS:
        _trash_refused.add(0, {"lance.maintenance.dry_run": "false", "lance.maintenance.kind": kind})


def record_task_retried(*, kind: str) -> None:
    """Count a task handed back for another delivery after its run failed."""
    _tasks_retried.add(1, {"lance.maintenance.kind": kind})


def record_task_redelivered(*, kind: str) -> None:
    """Count a delivery of a task past its first."""
    _tasks_redelivered.add(1, {"lance.maintenance.kind": kind})


def record_task_wait(*, kind: str, seconds: float) -> None:
    """Record how long a task waited on the queue before its first delivery."""
    _task_wait.record(seconds, {"lance.maintenance.kind": kind})


def record_task_duration(*, kind: str, seconds: float) -> None:
    """Record how long a completed task held its claim, until its acknowledgement."""
    _task_duration.record(seconds, {"lance.maintenance.kind": kind})


def record_store_event_settled(*, outcome: StoreEventOutcome) -> None:
    """Count one store event the worker settled."""
    _store_events_settled.add(1, {"lance.maintenance.outcome": outcome})


def record_arrival_settled(*, outcome: ArrivalOutcome) -> None:
    """Count one commit announcement the worker settled."""
    _arrivals_settled.add(1, {"lance.maintenance.outcome": outcome})


def record_schedule_not_queued() -> None:
    """Count one fired schedule the queue did not take."""
    _schedules_not_queued.add(1)


def record_stream_unsampled(*, stream: str, reads: int) -> None:
    """Record how many reads of a stream's state went unanswered on one sample, zero included."""
    _queue_unsampled.add(reads, {"lance.maintenance.stream": stream})


def record_consumer_unsampled(*, consumer: str, reads: int) -> None:
    """Record how many reads of a consumer's state went unanswered on one sample, zero included."""
    _queue_unsampled.add(reads, {"lance.maintenance.consumer": consumer})


def record_stream_depth(*, stream: str, messages: int, oldest_seconds: float | None) -> None:
    """Set a stream's sampled depth, and its oldest message's age unless that is `None` (a stream whose age is not read)."""
    _queue_messages.set(messages, {"lance.maintenance.stream": stream})
    if oldest_seconds is not None:
        _queue_oldest.set(oldest_seconds, {"lance.maintenance.stream": stream})


def record_consumer_backlog(*, consumer: str, waiting: int, ack_pending: int, redelivered: int) -> None:
    """Set a durable consumer's sampled backlog."""
    _queue_waiting.set(waiting, {"lance.maintenance.consumer": consumer})
    _queue_ack_pending.set(ack_pending, {"lance.maintenance.consumer": consumer})
    _queue_redelivered.set(redelivered, {"lance.maintenance.consumer": consumer})


def record_task_completed(*, kind: str) -> None:
    """Count a task its worker ran to the end and acknowledged."""
    _tasks_completed.add(1, {"lance.maintenance.kind": kind})


def record_task_ended(*, kind: str) -> None:
    """Count a task its worker ended on its last delivery, or a message no task parses."""
    _tasks_ended.add(1, {"lance.maintenance.kind": kind})


def record_pass_overran(*, kind: str) -> None:
    """Count a task still running past its bound."""
    _passes_overran.add(1, {"lance.maintenance.kind": kind})


def record_table_parked(*, refused_by: CatalogRefusal) -> None:
    """Count a table a pass left untouched because the catalog refused its id."""
    _tables_parked.add(1, {"lance.maintenance.refused_by": refused_by})


def record_mixed_file_versions(datasets: int) -> None:
    """Record how many datasets hold data files at more than one file version, zero included."""
    _mixed_file_versions.add(datasets)


def record_overwritten_files(files: int) -> None:
    """Record how many committed files were found overwritten in place, zero included."""
    _overwritten_files.add(files)


def record_base_fragments_holding_deleted_rows(fragments: int) -> None:
    """Record how many fragments keep deleted rows' bytes in their table's data directory, zero included."""
    _base_fragments_holding_deleted_rows.add(fragments)


def record_unrecorded_bases(bases: int) -> None:
    """Record how many declared bases nothing allows, zero included."""
    _unrecorded_bases.add(bases)


def record_failed(errors_by_type: dict[str, int]) -> None:
    """Record the datasets a pass failed on, by error class name, never by message."""
    for error_type, count in errors_by_type.items():
        _failed.add(count, {"error.type": error_type})


def record_drift(counts: dict[str, int]) -> None:
    """Set the drift gauge to the last count of each category; leave out one never counted, since a 0 reads as clean."""
    for category, value in counts.items():
        _drift_items.set(value, {"lance.maintenance.category": category})


type OrphanCheckOutcome = Literal[
    "clean",
    "reclaimable",
    "stranded",
    "reclaimed",
    "excluded",
    "unnamed",
    "ungoverned",
    "trashed",
    "gone",
    "disabled",
    "incomplete",
]

_orphan_checks = _meter.create_counter(
    "maintenance.orphans.checks",
    unit="{check}",
    description="Table orphan checks, by outcome.",
)
#: Lance's own cleanup cannot list a file above the table's listing floor, so only an orphan check deletes it.
_stranded_files = _meter.create_counter(
    "maintenance.orphans.stranded",
    unit="{file}",
    description="Unreferenced files past their grace above a table's listing floor that its orphan check could not delete.",
)
_removed_files = _meter.create_counter(
    "maintenance.orphans.removed",
    unit="{file}",
    description="Unreferenced files above a table's listing floor that its orphan check deleted.",
)


def create_orphan_check_series() -> None:
    """Create at 0, when the worker starts, every outcome of the check count and the two file counts."""
    for outcome in get_args(OrphanCheckOutcome.__value__):
        _orphan_checks.add(0, {"lance.maintenance.outcome": outcome})
    _stranded_files.add(0)
    _removed_files.add(0)


def record_orphan_check(*, outcome: OrphanCheckOutcome, withheld: int) -> None:
    """Count one table's orphan check and the aged files it could not delete."""
    _orphan_checks.add(1, {"lance.maintenance.outcome": outcome})
    _stranded_files.add(withheld)


def record_orphans_removed(files: int) -> None:
    """Count the files one delete request removed, so a check that stops part-way still counts them."""
    _removed_files.add(files)
