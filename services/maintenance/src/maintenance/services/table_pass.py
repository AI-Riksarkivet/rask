"""One table's maintenance pass: expire the versions of the table and its branches, then say when it next needs one.

It compacts and indexes nothing (ADR 0162); it records which tables need it. It blocks on the store and on Lance, so it
runs in a thread, and it reads only what belongs to the one table, so its cost does not grow with the estate.
"""

import logging
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from time import perf_counter
from typing import Final, Literal, get_args

import lance
from lance_namespace import LanceNamespaceError
from opentelemetry import trace
from opentelemetry.trace import StatusCode
from pydantic import BaseModel, ConfigDict, Field, SkipValidation

from lakehouse.database import Database
from lakehouse.governed.audit import AuditAction, AuditOutcome, about_table, audit
from lakehouse.lancekit import auto_cleanup, base_refs
from lakehouse.lancekit.base_refs import decoded_path, key_uri, store_of
from lakehouse.lancekit.branch_layout import BRANCH_CONTAINER
from lakehouse.lancekit.features import flags_from_open_error, manifest_base_path_refs, manifest_feature_flags, mixes_data_file_versions
from lakehouse.lancekit.lance_session import affordable_cache_bytes, open_dataset
from lakehouse.process.supervision import is_fault
from lakehouse.records import base_registry, data_directories, maintenance_policies, warehouse_records
from lakehouse.records.history_holds import TableHistory
from lakehouse.records.maintenance_due import delete_due
from lakehouse.records.maintenance_outcomes import RAISED_STEP, READINGS_UNREAD, DeclinedBy, PassFailure, PassRemoval, record_outcome
from lakehouse.records.table_rows import TableRow
from lakehouse.storage import objectfs
from lakehouse.storage.options import StorageOptions, on_s3
from lakehouse.storage.uri import split_s3_uri
from lakehouse.table_paths import store_place
from maintenance.core.config import MaintenanceCatalogDoor, MaintenanceSettings, MaintenanceStore, get_settings, shared_lance_session
from maintenance.core.lineage_emit import MaintenanceEmitter
from maintenance.core.metrics import (
    CatalogRefusal,
    record_base_fragments_holding_deleted_rows,
    record_dataset_swept,
    record_failed,
    record_mixed_file_versions,
    record_overwritten_files,
    record_reclaimed,
    record_refused,
    record_table_parked,
    record_unrecorded_bases,
)
from maintenance.services import base_reclaim, committed_files, credentials
from maintenance.services.due import refresh_due, table_ids_of
from maintenance.services.expiry import (
    HISTORY_FENCED,
    POLICY_CHANGED,
    DatasetOpener,
    DatasetResult,
    ExpiryPolicy,
    ExpiryTarget,
    FailedAt,
    Gate,
    count_reclaimable,
    expire_versions,
    lost_staged_manifests,
    released_at,
)
from maintenance.services.naming import PolicyOwners, TableIds, policy_owners, read_uuids, row_at
from maintenance.services.plan import DatasetPlan, PlanContext, cadence_skip, last_maintained, resolve_plan


log = logging.getLogger(__name__)

tracer = trace.get_tracer(__name__)

#: The soonest a pass schedules the next one, so a table that stays due is not passed over and over.
_SOONEST: Final = timedelta(seconds=60)


class TableTask(BaseModel):
    """The table one pass is for: its uuid, and the location it was at when the task was queued."""

    model_config = ConfigDict(frozen=True)

    uuid: str
    location: str


class PassOutcome(BaseModel):
    """What one table's pass did, and when the table next needs one."""

    #: One result per dataset: the table, then each branch.
    results: list[DatasetResult] = Field(default_factory=list)
    #: `None` when nothing is to be scheduled, because the table is gone or trashed.
    next_due: datetime | None = None
    #: Why no pass ran: the table is no longer at the task's location, or is in the trash.
    ended: Literal["gone", "trashed"] | None = None


class PassReadings(BaseModel):
    """What a pass reads once, before it touches a dataset."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    table_ids: TableIds
    context: PlanContext
    database: SkipValidation[Database]
    #: The table the pass is of.
    table: str | None = None
    #: The uuids the policy in `context` was read under. `None` when they could not be read, and each dataset is then
    #: refused. They are not read again later, since the pass would then name the table without having read its policy.
    owners: PolicyOwners | None = None
    vends: credentials.PassVends = Field(default_factory=credentials.PassVends)


class NamedDataset(BaseModel):
    """The table a dataset belongs to, as `__manifest` names it, and the uuids its policy is kept under."""

    table: str
    owners: PolicyOwners


class WriteProbe(BaseModel):
    """What reading a dataset says before a credential is asked for: whether the pass could write anything to it."""

    may_write: bool
    #: Whether the ref carries a `lance.auto_cleanup.*` key, or could not be read.
    armed: bool = False
    data_storage_version: str | None = None
    mixed_data_file_versions: bool = False
    #: How many versions the policy would remove; `None` when not counted.
    reclaimable_versions: int | None = None


def emit_zero_baselines() -> None:
    """Create every per-dataset series at 0 when the worker starts, since an alert on a missing series reads "no data"."""
    record_reclaimed(versions_removed=0)
    for refused_by in (*get_args(Gate.__value__), *get_args(CatalogRefusal.__value__)):
        record_refused(0, refused_by)
    record_base_fragments_holding_deleted_rows(0)
    record_mixed_file_versions(0)
    record_overwritten_files(0)
    record_unrecorded_bases(0)


def _probe_before_vending(
    uri: str, options: StorageOptions, *, policy: ExpiryPolicy, directories: list[base_registry.RecordedBase], now: datetime, opened: DatasetOpener
) -> WriteProbe:
    """Whether a pass on this dataset could write anything, asked so a credential is vended only for one that could.

    The store keeps an identity record for every vend and removes none; one store could no longer restart at 107,485 of
    them (measured). A dataset that cannot be read answers yes, since a spare credential costs less than a missed pass.
    A table whose policy keeps its whole history answers no, even with Lance's own cleanup armed: that runs only in a
    commit, and the catalog disarms it before each commit it makes.
    """
    try:
        ds = opened()
        armed = policy.cleanup_enabled and bool(auto_cleanup.armed_keys(ds.config()))
        counted = count_reclaimable(ds, policy, ds.versions(), now=now) if policy.cleanup_enabled else None
        reclaimable = counted is not None and counted >= policy.min_reclaimable
        stranded = policy.cleanup_enabled and bool(directories) and bool(base_reclaim.unreferenced(ds, directories, options, now=now))
        lost = policy.cleanup_enabled and bool(lost_staged_manifests(uri, options, version=ds.version).past())
        return WriteProbe(
            may_write=armed or reclaimable or stranded or lost,
            armed=armed,
            data_storage_version=ds.data_storage_version,
            mixed_data_file_versions=mixes_data_file_versions(manifest_feature_flags(ds)[0]),
            reclaimable_versions=counted,
        )
    except Exception as exc:
        log.warning("maintenance_write_probe_unreadable", extra={"uri": uri, "error": f"{type(exc).__name__}: {exc}"}, exc_info=exc)
        return WriteProbe(may_write=True, armed=True, mixed_data_file_versions=mixes_data_file_versions(flags_from_open_error(exc) or 0))


def _on_governed_elsewhere(result: DatasetResult, exc: Exception, _table_id: str | None) -> None:
    result.refuse(str(exc), gate="governed_elsewhere")


def _on_unauthenticated(result: DatasetResult, exc: Exception, _table_id: str | None) -> None:
    result.refuse(str(exc), gate="unauthenticated")


def _on_vending_not_direct(result: DatasetResult, exc: Exception, _table_id: str | None) -> None:
    result.refuse(str(exc), gate="vending_not_direct")


def _on_vend_denied(result: DatasetResult, exc: Exception, table_id: str | None) -> None:
    result.park(str(exc), gate="vend_denied", table_id=table_id)


def _on_table_not_governed(result: DatasetResult, exc: Exception, table_id: str | None) -> None:
    result.park(str(exc), gate="table_not_governed", table_id=table_id)


def _on_vend_undecided(result: DatasetResult, exc: Exception, _table_id: str | None) -> None:
    result.fail(FailedAt.MAINTAIN, exc)


#: The log event and the recording of each answer that is no credential. Every one stops the dataset; only an undecided
#: door is a failure.
_VEND_ANSWERS: Final[frozendict[type[Exception], tuple[str, Callable[[DatasetResult, Exception, str | None], None]]]] = frozendict(
    {
        credentials.GovernedElsewhere: ("maintenance_governed_elsewhere", _on_governed_elsewhere),
        credentials.MaintenanceUnauthenticated: ("maintenance_unauthenticated", _on_unauthenticated),
        credentials.VendingNotDirect: ("maintenance_vending_not_direct", _on_vending_not_direct),
        credentials.MaintenanceDenied: ("maintenance_vend_denied", _on_vend_denied),
        credentials.TableNotGoverned: ("maintenance_table_not_governed", _on_table_not_governed),
        credentials.VendUndecided: ("maintenance_vend_undecided", _on_vend_undecided),
    }
)


#: Every answer that is no credential, for one `except`.
VEND_STOPS: Final = tuple(_VEND_ANSWERS)

#: The refusals a rename or a drop during the pass can cause, so the table is tried again after `retry_seconds`.
_ASKED_AGAIN: Final[frozenset[CatalogRefusal]] = frozenset({"vend_denied", "table_not_governed"})


def _record_vend_answer(result: DatasetResult, exc: Exception, *, table_id: str | None) -> None:
    """Log the answer that stopped a write, and record it on `result` unless that already holds a refusal or an error."""
    event, record = _VEND_ANSWERS[type(exc)]
    log.warning(event, extra={"uri": result.uri, "table_id": table_id, "reason": str(exc)})
    if result.refused is None and result.error is None:
        record(result, exc, table_id)


class DisarmOutcome(BaseModel):
    """The failure `_disarm` met, if any, kept until the pass has a result to put it on."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    failure: Exception | None = None

    def onto(self, result: DatasetResult) -> DatasetResult:
        if self.failure is not None and result.error is None:
            result.fail(FailedAt.AUTO_CLEANUP, self.failure)
        return result


def _branch_of(uri: str, table: str, *, readings: PassReadings) -> str | None:
    """The branch the dataset at `uri` is; `None` for the table's main."""
    location = readings.table_ids.location_of(table)
    path = base_refs.normalise(uri)
    prefix = f"{location}/{BRANCH_CONTAINER}/"
    return path.removeprefix(prefix) if location is not None and path.startswith(prefix) else None


def _disarm(uri: str, table: str, *, readings: PassReadings, settings: MaintenanceCatalogDoor) -> DisarmOutcome:
    """Have the catalog remove every `lance.auto_cleanup.*` key from the dataset, so that no commit deletes its versions.

    The catalog does so before each commit of its own; this covers a table nothing commits on. A failure is returned,
    not raised: the dataset stays armed, its result says so, and the next pass tries again.
    """
    try:
        answered = credentials.disarm_cleanup(table, settings, branch=_branch_of(uri, table, readings=readings))
    except VEND_STOPS as exc:
        log.warning("auto_cleanup_disarm_failed", extra={"uri": uri, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return DisarmOutcome(failure=exc)
    if answered.disarmed:
        log.warning("auto_cleanup_disarmed", extra={"uri": uri, "keys": answered.disarmed, "version": answered.version})
    return DisarmOutcome()


def _stopped_by_vend(probe: WriteProbe, target: ExpiryTarget, exc: Exception) -> DatasetResult:
    """The result of a dataset that got no credential, with the manifest facts the probe read."""
    stopped = DatasetResult(uri=target.uri, data_storage_version=probe.data_storage_version, mixed_data_file_versions=probe.mixed_data_file_versions)
    _record_vend_answer(stopped, exc, table_id=target.table_id)
    return stopped


def _data_directories(uri: str, *, uuid: str, readings: PassReadings, opened: DatasetOpener) -> list[base_registry.RecordedBase]:
    """The data directories outside its root that the table `uuid` holds; none for a branch, whose files are its table's.

    Only a directory that the manifest declares and both the table's base record and its row name is answered. The
    manifest alone is not trusted: a writer can put another table's directory in it, and the pass deletes files there. A
    directory the manifest does not declare, such as that of a create another one overtook, is outside the pass's
    credential and goes with the table. A record that cannot be read answers none, so this pass deletes only versions.
    """
    if readings.table_ids.of(uri) is None:
        return []
    try:
        declared = manifest_base_path_refs(opened())
    except Exception as exc:  # noqa: BLE001 — the expiry's open reports the failure as its own
        log.debug("maintenance_data_directories_unopened", extra={"uri": uri, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return []
    if not any(not ref.is_dataset_root and not base_refs.location_in_store(uri, ref.path) for ref in declared):
        return []
    try:
        named = data_directories.recorded_directories(base_registry.read_base_record(readings.database, uri))
        recorded = [directory for directory in named if any(base_reclaim.declared_in(directory, ref.path) for ref in declared)]
        held = [directory for directory in recorded if data_directories.claimed_by(readings.database, directory, uuid)]
    except LanceNamespaceError as exc:
        log.warning("maintenance_base_record_unreadable", extra={"uri": uri, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return []
    if unheld := [directory.path for directory in recorded if directory not in held]:
        log.warning("maintenance_data_directory_not_held", extra={"uri": uri, "uuid": uuid, "directories": unheld})
    return held


def _expiry_policy(plan: DatasetPlan, *, settings: MaintenanceSettings) -> ExpiryPolicy:
    """`plan`'s expiry policy, with the bounds this deployment's settings add."""
    return plan.expiry_policy(
        min_reclaimable=settings.min_versions_to_expire,
        readable_for=timedelta(seconds=settings.vended_credential_seconds),
    )


def _governing_policy(database: Database, owners: PolicyOwners, location: str) -> maintenance_policies.PolicyRecord | None:
    """The policy that governs the table at `location`; `None` for the defaults.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    read = partial(maintenance_policies.governing_policy, table_uuid=owners.table_uuid, namespace_uuids=owners.namespace_uuids, location=location)
    return database.read_blocking(read)


def _policy_now(uri: str, named: NamedDataset, *, readings: PassReadings, settings: MaintenanceSettings) -> ExpiryPolicy:
    """The dataset's expiry policy as the catalog's database holds it now."""
    context = readings.context.model_copy(update={"policy": _governing_policy(readings.database, named.owners, uri)})
    return _expiry_policy(resolve_plan(context), settings=settings)


def _expire(uri: str, named: NamedDataset, plan: DatasetPlan, *, readings: PassReadings, settings: MaintenanceSettings, opened: DatasetOpener) -> DatasetResult:
    """Expire one dataset: read under maintenance's own session, and delete only under the credential of its table.

    A branch is expired under its table's credential and holds its table's history.
    """
    table = named.table
    options = settings.storage_options()
    policy = _expiry_policy(plan, settings=settings)
    directories = _data_directories(uri, uuid=named.owners.table_uuid, readings=readings, opened=opened)
    now = readings.context.now
    probe = _probe_before_vending(uri, options, policy=policy, directories=directories, now=now, opened=opened)
    target = ExpiryTarget(uri=uri, storage_options=options, table_id=table, data_directories=directories, now=now)
    if not probe.may_write:
        # The expiry reads the handle the probe counted on, so the count still holds.
        return expire_versions(target.model_copy(update={"reclaimable_versions": probe.reclaimable_versions}), policy, opener=opened)
    try:
        vended = readings.vends.write_options_for(uri, settings, table_id=table)
    except VEND_STOPS as exc:
        return _stopped_by_vend(probe, target, exc)
    disarm = _disarm(uri, table, readings=readings, settings=settings) if probe.armed else DisarmOutcome()
    history = TableHistory(database=readings.database, table_uuid=named.owners.table_uuid)
    held = {
        "write_options": vended,
        "history": history,
        "table_uuid": named.owners.table_uuid,
        "database": readings.database,
        "policy_now": partial(_policy_now, uri, named, readings=readings, settings=settings),
    }
    return disarm.onto(expire_versions(target.model_copy(update=held), policy))


def _expire_in_span(
    uri: str, named: NamedDataset, plan: DatasetPlan, *, readings: PassReadings, settings: MaintenanceSettings, opened: DatasetOpener
) -> DatasetResult:
    """Run `_expire` in a span of its own, timed, with a failure and a refusal both on the span."""
    with tracer.start_as_current_span("maintenance.expire_versions") as span:
        span.set_attribute("lance.maintenance.dataset_uri", uri)
        started = perf_counter()
        result = _expire(uri, named, plan, readings=readings, settings=settings, opened=opened)
        if _lane_of(result) is not None:
            result.uuids = read_uuids(readings.table_ids, named.table, database=readings.database)
        result.duration_seconds = round(perf_counter() - started, 3)
        span.set_attribute("lance.maintenance.duration_seconds", result.duration_seconds)
        if result.refused is not None:
            span.set_attribute("lance.maintenance.refused", result.refused)
        if result.error is not None:
            # The message may name a file of the table, so with it no two tables would share a status. The outcome's log line has it.
            failure = result.error_type or "Unknown"
            span.set_status(StatusCode.ERROR, failure)
            span.set_attribute("error.type", failure)
        return result


def name_dataset(uri: str, *, readings: PassReadings, settings: MaintenanceCatalogDoor) -> NamedDataset | DatasetResult:
    """The table `uri` belongs to with its policy owners, or the refusal of a dataset maintenance cannot identify."""
    table = readings.table_ids.table_of(uri)
    if table is None:
        return _unnamed(uri, settings=settings)
    if table != readings.table:
        return _unidentified(uri, table, settings=settings)
    if readings.owners is None:
        return _unidentified(uri, table, settings=settings)
    return NamedDataset(table=table, owners=readings.owners)


def _plan_for(uri: str, named: NamedDataset, *, readings: PassReadings) -> DatasetPlan:
    """The dataset's plan, skipped when its policy's interval has not passed."""
    plan = resolve_plan(readings.context)
    if plan.policy is not None and (
        skipped := cadence_skip(plan.policy, database=readings.database, table_uuid=named.owners.table_uuid, uri=uri, now=readings.context.now)
    ):
        plan.skipped = skipped
    return plan


def maintain_dataset(uri: str, *, readings: PassReadings, settings: MaintenanceSettings) -> DatasetResult:
    """One dataset's pass: expiry, then for a table's main its due record, its committed files and its undeclared bases.

    The dataset is opened anew after the expiry, for the readers that must see it as the expiry left it.
    """
    record_dataset_swept()
    named = name_dataset(uri, readings=readings, settings=settings)
    if isinstance(named, DatasetResult):
        return named
    plan = _plan_for(uri, named, readings=readings)
    if plan.skipped is not None:
        return _skipped(uri, plan, named, readings=readings, settings=settings)
    result = _expire_in_span(uri, named, plan, readings=readings, settings=settings, opened=DatasetOpener(uri, settings.storage_options()))
    if result.trashed is not None:
        # Dropped while the pass ran: treated as a table that was in the trash when its pass started.
        _forget_due(readings.database, named.owners.table_uuid)
        result.due = "clear"
        _record_dataset_metrics(result)
        _record_dataset_outcome(result, subject=settings.catalog_service_identity)
        return result
    if readings.table_ids.of(uri) is not None:
        after = DatasetOpener(uri, settings.storage_options())
        question = plan.due_question(table=named.table, uuid=named.owners.table_uuid, location=uri)
        result.due = refresh_due(question, settings, database=readings.database, now=readings.context.now, opened=after)
        _check_committed_files(result, named, settings=settings, opened=after, database=readings.database)
        _report_unrecorded_bases(uri, settings=settings, database=readings.database, opened=after)
    else:
        result.due = "unnamed"
    _finish(result, named=named, plan=plan, readings=readings, settings=settings)
    return result


def _check_committed_files(result: DatasetResult, named: NamedDataset, *, settings: MaintenanceSettings, opened: DatasetOpener, database: Database) -> None:
    """Name on `result` each file a commit added that was overwritten since, and forget the records no version needs.

    A branch's files are recorded under its table, so this is asked for the table only.
    """
    try:
        found = committed_files.check(result.uri, named.owners.table_uuid, open_table=opened, data_options=settings.storage_options(), database=database)
    except (OSError, LanceNamespaceError) as exc:
        log.warning("committed_files_unchecked", extra={"uri": result.uri, "table_id": result.table_id, "error": f"{type(exc).__name__}: {exc}"[:300]})
        if result.error is None:
            result.fail(FailedAt.COMMITTED_FILES, exc)
        return
    result.overwritten_files = found.overwritten
    if found.reclaimed:
        _forget_reclaimed(result, table=named.table, table_uuid=named.owners.table_uuid, reclaimed=found.reclaimed, database=database)


def _report_unrecorded_bases(uri: str, *, settings: MaintenanceStore, database: Database, opened: DatasetOpener) -> None:
    """Count and log each base path in the table's manifest that the catalog never allowed.

    The catalog refuses to serve such a table, and this is where an operator learns why. A manifest or record that cannot
    be read reports nothing.
    """
    try:
        declared = manifest_base_path_refs(opened())
        judged = base_registry.judge_bases(
            uri, declared, configured=settings.external_blob_base_list, load_record=partial(base_registry.read_base_record, database, uri)
        )
    except (OSError, ValueError, LanceNamespaceError) as exc:
        log.warning("maintenance_bases_unjudged", extra={"uri": uri, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return
    unrecorded = [decoded_path(judgement.ref.path) for judgement in judged if judgement.standing is base_registry.BaseStanding.UNRECORDED]
    record_unrecorded_bases(len(unrecorded))
    if unrecorded:
        log.warning("maintenance_unrecorded_base", extra={"referrer": uri, "bases": unrecorded})


def _forget_reclaimed(result: DatasetResult, *, table: str, table_uuid: str, reclaimed: list[str], database: Database) -> None:
    """Delete the records of commits no version needs any more; one the database does not delete waits for a later pass."""
    try:
        committed_files.forget(database, table_uuid=table_uuid, reclaimed=reclaimed)
    except LanceNamespaceError as exc:
        log.warning("committed_files_not_forgotten", extra={"uri": result.uri, "table_id": table, "error": f"{type(exc).__name__}: {exc}"[:300]})


def _unnamed(uri: str, *, settings: MaintenanceCatalogDoor) -> DatasetResult:
    """Refuse a dataset no `__manifest` row names, since there is no table to be vended a credential for."""
    refused = DatasetResult(uri=uri, due="unnamed").refuse(
        f"no __manifest row names the dataset at {uri}, so maintenance neither expires nor vends it", gate="unnamed"
    )
    _record_dataset_metrics(refused)
    _record_dataset_outcome(refused, subject=settings.catalog_service_identity)
    return refused


def _unidentified(uri: str, table: str, *, settings: MaintenanceCatalogDoor) -> DatasetResult:
    """Refuse a table whose uuid, or a namespace's above it, cannot be read: the policy kept under it may be a legal hold."""
    refused = DatasetResult(uri=uri, due="failed").refuse(
        f"the uuid of table {table} or of a namespace above it cannot be read, so its maintenance policy cannot be found", gate="unidentified"
    )
    _record_dataset_metrics(refused)
    _record_dataset_outcome(refused, subject=settings.catalog_service_identity)
    return refused


def _skipped(uri: str, plan: DatasetPlan, named: NamedDataset, *, readings: PassReadings, settings: MaintenanceSettings) -> DatasetResult:
    """A pass whose policy interval has not passed: nothing expires, but its due record and committed files are still read."""
    skipped = DatasetResult(uri=uri, skipped=plan.skipped)
    if readings.table_ids.of(uri) is not None:
        opened = DatasetOpener(uri, settings.storage_options())
        question = plan.due_question(table=named.table, uuid=named.owners.table_uuid, location=uri)
        skipped.due = refresh_due(question, settings, database=readings.database, now=readings.context.now, opened=opened)
        _check_committed_files(skipped, named, settings=settings, opened=opened, database=readings.database)
    record_overwritten_files(len(skipped.overwritten_files))
    _record_dataset_outcome(skipped, subject=settings.catalog_service_identity)
    return skipped


def _finish(result: DatasetResult, *, named: NamedDataset, plan: DatasetPlan, readings: PassReadings, settings: MaintenanceSettings) -> None:
    _stamp_cadence(result, table_uuid=named.owners.table_uuid, plan=plan, database=readings.database, now=readings.context.now)
    _record_dataset_metrics(result)
    _record_dataset_outcome(result, subject=settings.catalog_service_identity)


def _stamp_cadence(result: DatasetResult, *, table_uuid: str, plan: DatasetPlan, database: Database, now: datetime) -> None:
    """Record when this dataset was last maintained, for a policy with an interval.

    Not after a refusal, or the next passes would report a skip in place of the refusal that still stands.
    """
    policy = plan.policy
    if policy is None or result.error is not None or result.refused is not None or result.skipped is not None:
        return
    if policy.settings.compact_interval_hours is None:
        return
    try:
        database.write_blocking(partial(maintenance_policies.stamp, record=policy, table_uuid=table_uuid, uri=result.uri, at=now))
    except Exception as exc:  # noqa: BLE001 — a lost stamp re-paces one dataset; it must not fail the pass
        log.warning("compaction_policy_stamp_failed", extra={"policy": policy.id, "uri": result.uri, "error": str(exc)})


def _record_dataset_metrics(result: DatasetResult) -> None:
    """Count what the pass did, labelled by error class and gate: a message or a URI would be a new series each time."""
    record_reclaimed(versions_removed=result.old_versions_removed, bytes_removed=result.bytes_removed + result.base_bytes_removed)
    record_base_fragments_holding_deleted_rows(result.base_fragments_holding_deleted_rows)
    record_refused(1 if result.refused else 0, result.refused_by)
    _record_parked(result)
    record_mixed_file_versions(1 if result.mixed_data_file_versions else 0)
    record_overwritten_files(len(result.overwritten_files))
    if result.error is not None:
        record_failed({result.error_type or "Unknown": 1})


def _record_parked(result: DatasetResult) -> None:
    """Count a table the catalog refused by its id; the alert `MaintenanceTableParked` pages on this counter."""
    if result.refused_table_id is None:
        return
    match result.refused_by:
        case "vend_denied" | "table_not_governed" as gate:
            record_table_parked(refused_by=gate)
        case _:
            return


def _record_dataset_outcome(result: DatasetResult, *, subject: str) -> None:
    """Log one line per dataset per pass, also when the pass did nothing, and audit what it deleted."""
    log.info(
        "maintenance_dataset_outcome",
        extra={
            "dataset": result.uri,
            "table_id": result.table_id,
            "old_versions_removed": result.old_versions_removed,
            "bytes_removed": result.bytes_removed,
            "staged_manifests_removed": result.staged_manifests_removed,
            "base_files_removed": result.base_files_removed,
            "base_bytes_removed": result.base_bytes_removed,
            "base_fragments_holding_deleted_rows": result.base_fragments_holding_deleted_rows,
            "due": result.due,
            "refused": result.refused,
            "skipped": result.skipped,
            "trashed": result.trashed,
            "error": result.error,
            "error_type": result.error_type,
            "data_storage_version": result.data_storage_version,
            "mixed_data_file_versions": result.mixed_data_file_versions,
            "overwritten_files": result.overwritten_files,
        },
    )
    audit_material_work(result, subject=subject)


def _did_material_work(result: DatasetResult) -> bool:
    """Whether the pass deleted a version or a file, and so is worth a lineage event and an audit record."""
    return result.old_versions_removed > 0 or result.base_files_removed > 0


def audit_material_work(result: DatasetResult, *, subject: str) -> None:
    """Record on the audit trail what the pass deleted, under the table, or under the URI when no name is known."""
    if not _did_material_work(result):
        return
    audit(
        AuditAction.EXPIRE_VERSIONS,
        AuditOutcome.SUCCESS,
        subject=subject,
        **(about_table(result.table_id, result.uuids.table_uuid) if result.table_id else {"resource": result.uri}),
        dataset=result.uri,
        old_versions_removed=result.old_versions_removed,
        bytes_removed=result.bytes_removed,
        base_files_removed=result.base_files_removed,
        base_bytes_removed=result.base_bytes_removed,
        duration_seconds=result.duration_seconds,
    )


def _lane_of(result: DatasetResult) -> Literal["complete", "fail"] | None:
    """The lineage event a pass emits: `fail` when its maintenance failed, `complete` when it deleted something."""
    if result.table_id is None:
        return None
    if result.failed_at is FailedAt.MAINTAIN:
        return "fail"
    if result.failed_at is not FailedAt.OPEN and _did_material_work(result):
        return "complete"
    return None


async def emit_pass_lineage(emitter: MaintenanceEmitter, results: list[DatasetResult]) -> None:
    """Emit the lineage event of each dataset that has one; never raises, a lost event is logged."""
    for result in results:
        lane = _lane_of(result)
        if lane is None or result.table_id is None:
            continue
        try:
            if lane == "complete":
                await emitter.emit_maintenance(table_id=result.table_id, location=result.uri, uuids=result.uuids)
            else:
                await emitter.emit_maintenance_failed(table_id=result.table_id, location=result.uri, error=result.error or "", uuids=result.uuids)
        except Exception as exc:  # noqa: BLE001 — the emitter is best-effort; a publish failure never fails the pass
            log.warning("maintenance_%s_emit_error", lane, extra={"table": result.table_id, "error": str(exc)})


def governs(location: str, *, warehouse: str, settings: MaintenanceStore, database: Database) -> bool | None:
    """Whether maintenance may touch the table at `location`; `None` when the catalog's database does not answer.

    A deactivated warehouse's tables are left alone, since nothing may change a tenant's data while it is being closed
    down. The estate's own warehouse has no row, so it is judged by the configured buckets.
    """
    if not on_s3(location):
        return True
    if warehouse == settings.estate_warehouse:
        return split_s3_uri(location)[0] in settings.sweep_buckets
    try:
        record = database.read_blocking(partial(warehouse_records.get_warehouse, warehouse_id=warehouse))
    except LanceNamespaceError as exc:
        log.warning("maintenance_warehouse_unreadable", extra={"location": location, "warehouse": warehouse, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return None
    return record is not None and not record.is_deactivated


def read_for(location: str, held: TableRow, settings: MaintenanceSettings, *, database: Database, now: datetime) -> PassReadings | None:
    """What a pass reads before it touches the table; `None` when the manifest or the policy could not be read.

    Without its policy a table must not be expired, since the policy may keep its history. Where only the uuids the
    policy is kept under are missing, the readings come back without `owners`, and `name_dataset` refuses each dataset.
    """
    options = settings.storage_options()
    root = f"s3://{split_s3_uri(location)[0]}" if on_s3(location) else settings.resolved_control_root
    ids = table_ids_of(root, options, segments=held.segments)
    if ids is None:
        return None
    policy: maintenance_policies.PolicyRecord | None = None
    owners = policy_owners(ids, held.name, database=database)
    if owners is not None:
        try:
            policy = _governing_policy(database, owners, location)
        except (OSError, LanceNamespaceError) as exc:
            log.error("maintenance_policy_unreadable", extra={"uuid": held.uuid, "table": held.name, "error": str(exc)[:300]})
            return None
    context = PlanContext(policy=policy, now=now, older_than=timedelta(days=settings.older_than_days))
    return PassReadings(table_ids=ids, context=context, table=held.name, owners=owners, database=database)


def held_location(location: str) -> str:
    """`location` as a pass opens and compares it, decoded: a registered location may be percent-encoded."""
    return key_uri(store_of(location), decoded_path(location))


def _datasets_of(location: str, settings: MaintenanceStore) -> list[str] | None:
    """The table at `location` and each of its branches; `None` for a table declared but not yet written.

    When its branches cannot be read, the table is answered alone and the next pass reads them again.

    Raises:
        OSError: The table would not open, and the store could not say whether one stands there.
    """
    options = settings.storage_options()
    try:
        dataset = open_dataset(location, storage_options=options.in_clear(), session=shared_lance_session())
    except Exception as exc:  # noqa: BLE001 — the store's own answer below decides between an absent table and a fault
        if not objectfs.is_lance_dataset_root(store_place(location), options):
            return None
        log.warning("maintenance_table_unopened", extra={"uri": location, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return [location]
    try:
        branches = sorted(dataset.branches.list())
    except Exception as exc:  # noqa: BLE001 — the table's own pass opens it again and reports its own failure
        log.warning("maintenance_branches_unread", extra={"uri": location, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return [location]
    return [location, *(f"{location.rstrip('/')}/{BRANCH_CONTAINER}/{name}" for name in branches)]


def _forget_due(database: Database, table_uuid: str) -> None:
    """Take the table off the due list; never raises, a row that stays goes with the table's own row."""
    try:
        database.write_blocking(partial(delete_due, table_uuid=table_uuid))
    except LanceNamespaceError as exc:
        log.warning("maintenance_due_not_cleared", extra={"uuid": table_uuid, "error": f"{type(exc).__name__}: {exc}"[:300]})


def _failure_of(results: list[DatasetResult]) -> PassFailure | None:
    """The first failure among a pass's `results`; `None` when none failed."""
    for result in results:
        if result.failed_at is not None:
            return PassFailure(step=result.failed_at.value, error_class=result.error_type or "Error")
    return None


def _declined_by(results: list[DatasetResult]) -> DeclinedBy | None:
    """Why the pass refused or skipped the first dataset it left alone; `None` when it maintained each."""
    return next((reason for result in results if (reason := result.refused_by or result.skipped) is not None), None)


def _removed_by(results: list[DatasetResult]) -> PassRemoval | None:
    """What a pass removed from the table and its branches, a failed one's part included; `None` when it removed nothing."""
    versions = sum(result.old_versions_removed for result in results)
    freed = sum(result.bytes_removed + result.base_bytes_removed for result in results)
    return PassRemoval(versions=versions, bytes=freed) if versions or freed else None


def _record_outcome(
    database: Database, table_uuid: str, *, failure: PassFailure | None, declined_by: DeclinedBy | None = None, removed: PassRemoval | None = None
) -> None:
    """Record the pass's outcome as the table's last; never raises, and one not written leaves the previous one standing."""
    recorded = None if failure is not None else declined_by
    try:
        database.write_blocking(partial(record_outcome, table_uuid=table_uuid, failure=failure, declined_by=recorded, removed=removed))
    except LanceNamespaceError as exc:
        log.warning("maintenance_outcome_not_recorded", extra={"uuid": table_uuid, "error": f"{type(exc).__name__}: {exc}"[:300]})


def record_failed_pass(database: Database, table_uuid: str, *, error_class: str) -> None:
    """Record that the table's last pass failed as a whole."""
    _record_outcome(database, table_uuid, failure=PassFailure(step=RAISED_STEP, error_class=error_class))


def run_table_pass(task: TableTask, settings: MaintenanceSettings, *, database: Database, now: datetime | None = None) -> PassOutcome:
    """Run one table's pass on the table and each branch, record its outcome, and say when the next is due.

    One dataset's failure is in its result and does not stop the others. A table that is gone or trashed gets no pass; one
    whose row, policy or warehouse could not be read is tried again after `retry_seconds`.
    """
    now = now or datetime.now(UTC)
    try:
        held = row_at(database, task.location)
    except LanceNamespaceError as exc:
        log.warning("maintenance_table_row_unread", extra={"uuid": task.uuid, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return PassOutcome(next_due=now + timedelta(seconds=settings.retry_seconds))
    if held is None:
        # Its due record and cadence stamps went with its row.
        log.info("maintenance_task_table_gone", extra={"uuid": task.uuid, "location": task.location})
        return PassOutcome(ended="gone")
    if held.uuid != task.uuid:
        # The task's table may still stand elsewhere, so its due record is left to its own pass.
        log.warning("maintenance_task_names_anothers_location", extra={"uuid": task.uuid, "location": task.location, "held_by": held.uuid})
        return PassOutcome(ended="gone")
    if held.dropped:
        log.info("maintenance_task_table_trashed", extra={"uuid": task.uuid, "table": held.name})
        _forget_due(database, task.uuid)
        return PassOutcome(ended="trashed")
    try:
        return _pass_of(task, held, settings, database=database, now=now)
    except BaseException as exc:
        # A native library's panic is a BaseException, and fails the task as an Exception does.
        if is_fault(exc):
            record_failed_pass(database, task.uuid, error_class=type(exc).__name__)
        raise


def _pass_of(task: TableTask, held: TableRow, settings: MaintenanceSettings, *, database: Database, now: datetime) -> PassOutcome:
    """The pass of a table that stands, with its outcome recorded unless it raises."""
    if (governed := governs(task.location, warehouse=held.segments[0], settings=settings, database=database)) is not True:
        if governed is None:
            return PassOutcome(next_due=now + timedelta(seconds=settings.retry_seconds))
        log.warning("maintenance_task_outside_the_estate", extra={"uuid": task.uuid, "location": task.location})
        return PassOutcome(next_due=now + timedelta(hours=settings.recheck_hours))
    datasets = _datasets_of(held_location(task.location), settings)
    if datasets is None:
        log.info("maintenance_task_table_unwritten", extra={"uuid": task.uuid, "table": held.name})
        return PassOutcome(next_due=now + timedelta(hours=settings.recheck_hours))
    readings = read_for(task.location, held, settings, database=database, now=now)
    if readings is None:
        # Recorded as a failure, or the table would show an older outcome for as long as this read keeps failing.
        record_failed_pass(database, task.uuid, error_class=READINGS_UNREAD)
        return PassOutcome(next_due=now + timedelta(seconds=settings.retry_seconds))
    results = [maintain_dataset(uri, readings=readings, settings=settings) for uri in datasets]
    due = next_due(results, readings=readings, settings=settings)
    _record_outcome(database, task.uuid, failure=_failure_of(results), declined_by=_declined_by(results), removed=_removed_by(results))
    log.info("maintenance_table_pass", extra={"uuid": task.uuid, "table": held.name, "next_due": due.isoformat(), **memory_readings()})
    return PassOutcome(results=results, next_due=due)


def versions_due_at(ds: lance.LanceDataset, policy: ExpiryPolicy, *, now: datetime) -> datetime | None:
    """When enough of this ref's versions may be removed for a pass to run; `None` when no passing of time brings that.

    Lance's own count confirms the time, since a tag or a branch keeps a version whatever its age. Asked with the age a
    version will have, `explain_cleanup_old_versions` counts it and leaves a tagged one out (measured on pylance 13.0.0).
    """
    if not policy.cleanup_enabled:
        return None
    versions = ds.versions()
    enough = released_at(versions, policy)[policy.min_reclaimable - 1 :]
    if not enough:
        return None
    if enough[0] <= now and count_reclaimable(ds, policy, versions, now=now) >= policy.min_reclaimable:
        return now
    upcoming = next((at for at in enough if at > now), None)
    if upcoming is None or count_reclaimable(ds, policy, versions, now=now, at=upcoming) < policy.min_reclaimable:
        return None
    return upcoming


def staged_due_at(ds: lance.LanceDataset, uri: str, *, policy: ExpiryPolicy, options: StorageOptions, now: datetime) -> datetime | None:
    """When the first manifest no commit can land may be removed; `None` when there is none or the policy keeps everything.

    The time left is measured by the store's clock and added to `now`, so the two clocks need not agree.
    """
    if not policy.cleanup_enabled:
        return None
    left = lost_staged_manifests(uri, options, version=ds.version).due_in()
    return now + left if left is not None else None


def _dataset_due_at(result: DatasetResult, readings: PassReadings, *, settings: MaintenanceSettings) -> datetime | None:
    """When the dataset next needs a pass, read afresh after this one; `None` to wait for a commit or the recheck.

    One the pass could not decide on, its due record included, is tried again after `retry_seconds`.
    """
    now = readings.context.now
    if result.error is not None or result.skipped in (HISTORY_FENCED, POLICY_CHANGED) or result.refused_by in _ASKED_AGAIN:
        return now + timedelta(seconds=settings.retry_seconds)
    if result.refused is not None or result.trashed is not None:
        return None
    if result.due == "failed":
        return now + timedelta(seconds=settings.retry_seconds)
    named = name_dataset(result.uri, readings=readings, settings=settings)
    if isinstance(named, DatasetResult):
        return None
    plan = resolve_plan(readings.context)
    options = settings.storage_options()
    opened = DatasetOpener(result.uri, options)
    policy = _expiry_policy(plan, settings=settings)
    try:
        ds = opened()
        due = [at for at in (versions_due_at(ds, policy, now=now), staged_due_at(ds, result.uri, policy=policy, options=options, now=now)) if at is not None]
    except (OSError, ValueError) as exc:
        # Any other error is a bug here and must fail the task: retried like this it would repeat for ever, unseen.
        log.warning("maintenance_next_due_unread", extra={"uri": result.uri, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return now + timedelta(seconds=settings.retry_seconds)
    earliest = min(due, default=None)
    if earliest is None or plan.policy is None or (interval := plan.policy.settings.compact_interval_hours) is None:
        return earliest
    stamped = last_maintained(plan.policy, database=readings.database, table_uuid=named.owners.table_uuid, uri=result.uri)
    return max(earliest, stamped + timedelta(hours=interval)) if stamped is not None else earliest


def next_due(results: list[DatasetResult], *, readings: PassReadings, settings: MaintenanceSettings) -> datetime:
    """When the table next needs a pass: the earliest any of its datasets does, and at the latest `recheck_hours` from now.

    The recheck finds what no event announced: a commit whose event was lost, or versions freed by deleting a tag or a
    branch.
    """
    now = readings.context.now
    due = [at for result in results if (at := _dataset_due_at(result, readings, settings=settings)) is not None]
    return max(min([now + timedelta(hours=settings.recheck_hours), *due]), now + _SOONEST)


def memory_readings() -> dict[str, int]:
    """What this process's memory is made of.

    When `rss_bytes` climbs, `python_blocks` climbing with it means Python objects are kept; flat, that native code
    allocates.
    """
    return {**_session_occupancy(), "python_blocks": _python_heap_blocks(), "rss_bytes": _rss_bytes()}


def _rss_bytes() -> int:
    """This process's resident memory now; -1 without procfs. `ru_maxrss` would be its highest ever."""
    try:
        with Path("/proc/self/status").open(encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) << 10
    except OSError, IndexError, ValueError:  # pragma: no cover - a platform without procfs
        return -1
    return -1


def _python_heap_blocks() -> int:
    """Blocks held by CPython's allocator.

    `gc.get_objects()` misses what the collector does not track, which differs by version: a dict of plain values is
    untracked on 3.13.12 and tracked on 3.15.2 (measured).
    """
    return sys.getallocatedblocks()


def _session_occupancy() -> dict[str, int]:
    """The shared Lance session's size and its cap, in bytes; a size of -1 when it cannot be read."""
    settings = get_settings()
    metadata, index = affordable_cache_bytes(settings.lance_metadata_cache_mb << 20, settings.lance_index_cache_mb << 20)
    try:
        # `size_bytes` is a method, not a property.
        size = int(shared_lance_session().size_bytes())
    except AttributeError, TypeError, ValueError:  # pragma: no cover - a pylance that moved the accessor
        size = -1
    return {"lance_session_bytes": size, "lance_session_cap_bytes": metadata + index}
