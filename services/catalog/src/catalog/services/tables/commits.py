"""Commits a transaction to a table with the catalog's `rask.*` properties, and plans it again after a lost race.

A plan is made on the latest version of a branch and may only become the version after it. `captured` turns one of Lance's
own operations, such as an update, into such a plan.
"""

import json
import logging
import tempfile
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import partial
from typing import Any, Final, override

import lance
import pyarrow as pa
import pyarrow.fs as pafs
from lance import Transaction
from lance_namespace import (
    ConcurrentModificationError,
    CreateTableVersionRequest,
    CreateTableVersionResponse,
    DescribeTableRequest,
    DescribeTableResponse,
    DescribeTableVersionRequest,
    DescribeTableVersionResponse,
    InternalError,
    InvalidInputError,
    LanceNamespace,
    LanceNamespaceError,
    ListTableVersionsRequest,
    ListTableVersionsResponse,
    ServiceUnavailableError,
    TableVersion,
    TableVersionNotFoundError,
)
from opentelemetry import trace
from pydantic import BaseModel, ConfigDict, JsonValue, SkipValidation

from catalog.core import encoding, manifest_bytes, primary_keys
from catalog.core.config import shared_lance_session
from catalog.core.lance_refusals import refuses_the_write
from catalog.core.namespace import disarm_commit_path_cleanup
from catalog.core.run_context import AUTHOR_PROPERTY, IDEMPOTENCY_ANSWER_PROPERTY, IDEMPOTENCY_KEY_PROPERTY, OPERATION_PROPERTY
from catalog.core.table_objects import dataset_fs, delete_table_object, discard_detached_manifest, object_store_path
from catalog.core.vending import classified_columns, labelled_fields
from catalog.core.version_retention import recorded_branch
from catalog.services import commit_attempts, commit_rows, commit_turns, committed_files, contracts, table_claims
from catalog.services.commit_attempts import Ending, WrittenBy
from catalog.services.tables.versions import CommitReadback, identifier_to_commit_to, readback_of
from lakehouse.lancekit import branch_layout, manifest_names
from lakehouse.lancekit.commit_verdict import CommitVerdict, classify_commit_failure, is_retryable_conflict
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.problems.ns_errors import answers_as_fault
from lakehouse.process.spans import mark_failed
from lakehouse.records.committed_files import CommittedFiles
from lakehouse.storage.options import StorageOptions


__all__ = [
    "CommittedUnderKey",
    "KeyFence",
    "Landed",
    "NothingStaged",
    "captured",
    "commit_stamped",
    "committed_manifest_digest",
    "expressions_that_may_read_a_label",
    "forget_unlanded_author",
    "writing_data",
]


log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


#: How many times a commit is planned in all.
_STAMPED_COMMIT_ATTEMPTS: Final = 10


#: The first and the longest wait after a lost race, for a commit that could not get the branch's turn. All waits of one
#: commit come to 2.75 s, and up to half as much again.
_RETRY_WAIT_SECONDS: Final = 0.05


_RETRY_WAIT_CAP_SECONDS: Final = 0.4


def _turn_for_the_next_attempt(table: table_claims.DoorTable, ref: str | None, held: ExitStack, *, turn: str | None, attempt: int) -> str | None:
    """After a lost race, take the branch's turn if the commit does not have it, and return it. It is held until `held` ends.

    If the turn cannot be had, wait and return `None`: the next attempt goes without it.
    """
    if turn is not None or attempt + 1 == _STAMPED_COMMIT_ATTEMPTS:
        return turn
    try:
        return held.enter_context(table.commit_turn(ref))
    except commit_turns.CommitTurnBusyError as exc:
        log.warning("commit_turn_busy", extra={"table": table.segments, "ref": ref, "error": str(exc)})
        time.sleep(commit_turns.backoff(attempt, first=_RETRY_WAIT_SECONDS, cap=_RETRY_WAIT_CAP_SECONDS))
        return None


def commit_stamped[T](
    table: table_claims.DoorTable,
    so: StorageOptions,
    properties: dict[str, str],
    *,
    plan: Callable[[lance.LanceDataset], tuple[Transaction, T]],
    branch: str | None = None,
    opened: lance.LanceDataset | None = None,
    fence: KeyFence | None = None,
) -> Landed[T]:
    """Commit a planned transaction with extra transaction properties.

    Never commit the transaction with `LanceDataset.commit` alone. That rebases it over a writer who came first, and a
    merge planned in Python then no longer checks its keys, so that two writers can insert the same key (pylance
    13.0.0). Here the commit is written detached and then becomes exactly the version after the one it was planned on,
    or loses to whoever got there first.

    After a lost race the transaction is planned again on the new latest version, now with the branch's turn, for which
    other commits wait (`catalog.services.commit_turns`). Without it, a slow plan would lose every time to a writer that
    commits often. What a lost or refused attempt wrote is deleted. If it is not known whether an attempt was
    committed, its files stay.

    Args:
        table: The table.
        so: The storage options.
        properties: The properties to add, with the operation and the author.
        plan: Makes the transaction for a version of the dataset. It may be called several times.
        branch: The branch to commit to, or `None` for main.
        opened: The dataset, if the caller has it open. The first plan uses it.
        fence: Finds a commit that an earlier request with the same idempotency key has made.

    Raises:
        CommittedUnderKey: An earlier request with the same key has committed this write.
        ConcurrentModificationError: Every attempt lost its race, another request has taken over the key, or a version
            that has to be checked for the key cannot be read.
        TableChangedError: The table has changed since the request found it.
        InvalidInputError: The commit sets an encoding that Lance cannot use, or its rows repeat a value of the primary
            key.
        InvalidTableStateError: The commit breaks the table's data contract.
        ServiceUnavailableError: The object store or the database did not answer.
    """
    return _land(_stamped_commit(table, so, properties, branch=branch), plan, opened=opened, fence=fence)


def commit_stamped_keeping_labels[T](
    table: table_claims.DoorTable,
    so: StorageOptions,
    properties: dict[str, str],
    *,
    plan: Callable[[lance.LanceDataset], tuple[Transaction, T]],
    branch: str | None = None,
    opened: lance.LanceDataset | None = None,
) -> Landed[T]:
    """Do what `commit_stamped` does, and refuse a commit that removes or changes the `rask.*` metadata of a column.

    Use it for every change of the schema. A dropped column, or one whose type is set again, loses its classification
    (pylance 13.0.0), and clients could then get credentials for the table.

    Raises:
        InvalidInputError: The commit changes such metadata, or `commit_stamped` refuses it.
    """
    commit = _stamped_commit(table, so, properties, branch=branch).model_copy(update={"keeps_labels": True})
    return _land(commit, plan, opened=opened)


def _stamped_commit(table: table_claims.DoorTable, so: StorageOptions, properties: dict[str, str], *, branch: str | None) -> _StampedCommit:
    return _StampedCommit(table=table, so=so, properties=properties, ref=recorded_branch(branch), author=properties.get(AUTHOR_PROPERTY))


def _land[T](
    commit: _StampedCommit,
    plan: Callable[[lance.LanceDataset], tuple[Transaction, T]],
    *,
    opened: lance.LanceDataset | None,
    fence: KeyFence | None = None,
) -> Landed[T]:
    """Try the commit until one attempt succeeds or none is left."""
    table, ref = commit.table, commit.ref
    turn: str | None = None
    fenced = None if fence is None else _Fenced(fence=fence)
    with ExitStack() as held:
        for attempt in range(_STAMPED_COMMIT_ATTEMPTS):
            dataset = disarm_commit_path_cleanup(opened if opened is not None else table.open(commit.so, branch=ref), table.segments)
            opened = None
            if fenced is not None:
                fenced.refuse_landed(dataset)
            next_turn = partial(_turn_for_the_next_attempt, table, ref, held, turn=turn, attempt=attempt)
            outcome = _attempt_once(commit, dataset, plan, number=attempt + 1, turn=turn, next_turn=next_turn)
            turn = outcome.turn
            if outcome.landed is not None:
                commit_attempts.record(WrittenBy.CATALOG, commit.operation, Ending.LANDED)
                return outcome.landed
            if attempt + 1 < _STAMPED_COMMIT_ATTEMPTS:
                commit_attempts.record(WrittenBy.CATALOG, commit.operation, Ending.LOST)
        commit_attempts.record(WrittenBy.CATALOG, commit.operation, Ending.GAVE_UP)
        raise ConcurrentModificationError(f"the commit lost the race for the next version {_STAMPED_COMMIT_ATTEMPTS} times; retry it")


class Landed[T](BaseModel):
    """A commit that was made."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    version: int
    #: What `plan` measured.
    measured: SkipValidation[T]
    #: What the commit's event says about it.
    readback: CommitReadback
    #: The table's schema at the version, with its metadata.
    table_schema: SkipValidation[pa.Schema]


class KeyFence(BaseModel):
    """How a write with an idempotency key finds out whether an earlier request with that key was committed."""

    model_config = ConfigDict(frozen=True)

    #: The value of `rask.idempotency_key` in the transaction properties.
    mark: str
    #: Records that a version is about to be planned, and returns every version that was planned under the key.
    plan: Callable[[int], frozenset[int]]


class CommittedUnderKey(Exception):
    """An earlier request with the same key has committed the write. This is an outcome, and `answer` is its response."""

    def __init__(self, version: int, answer: dict[str, JsonValue]) -> None:
        super().__init__(f"version {version} carries the write's key")
        self.version = version
        self.answer = answer


class _Fenced:
    """A `KeyFence` for the attempts of one commit. It reads each version only once."""

    def __init__(self, fence: KeyFence) -> None:
        self._fence = fence
        self._read: set[int] = set()

    def refuse_landed(self, dataset: lance.LanceDataset) -> None:
        """Record the version that is planned next, then look for the key in the versions planned under it.

        The order matters. A request that loses a version to an earlier one with its key finds that version among the
        planned ones when it tries again.

        Raises:
            CommittedUnderKey: One of the versions has the key.
            ConcurrentModificationError: One of the versions cannot be read, so it is not known whether it has the key.
        """
        latest = int(dataset.version)
        for version in sorted(self._fence.plan(latest + 1)):
            if version > latest or version in self._read:
                continue
            try:
                transaction = dataset.read_transaction(version)
            except LanceNamespaceError:
                raise
            except Exception as exc:
                # The manifest is missing or damaged, or its operation is one that pylance cannot convert.
                raise ConcurrentModificationError(
                    f"version {version} of the table cannot be read, so whether an earlier attempt under the key committed cannot be told: "
                    "read the table, then send a new key"
                ) from exc
            self._read.add(version)
            properties = {} if transaction is None else transaction.transaction_properties or {}
            if properties.get(IDEMPOTENCY_KEY_PROPERTY) == self._fence.mark:
                raise CommittedUnderKey(version, json.loads(properties.get(IDEMPOTENCY_ANSWER_PROPERTY, "{}")))


class _StampedCommit(BaseModel):
    """What is the same for every attempt of one commit."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    # Tests pass a double here.
    table: SkipValidation[table_claims.DoorTable]
    so: StorageOptions
    properties: dict[str, str]
    #: The branch, or `None` for main.
    ref: str | None
    author: str | None
    #: Whether to refuse a commit that changes a column's `rask.*` metadata.
    keeps_labels: bool = False

    @property
    def operation(self) -> str:
        """The catalog's own name for the operation, as the commit is counted and traced by."""
        return self.properties.get(OPERATION_PROPERTY, commit_attempts.OTHER)


class _Attempt(BaseModel):
    """One attempt, written to the table as a detached version that no reader sees yet."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    #: The version it was planned on.
    dataset: SkipValidation[lance.LanceDataset]
    stamped: SkipValidation[Transaction]
    detached: SkipValidation[lance.LanceDataset]
    location: str
    #: The version it should become.
    version: int
    #: The id of the second detached manifest, which already has that version's number in it.
    finalize_id: int
    turn: str | None


class _AttemptOutcome[T](BaseModel):
    """The commit, or `None` where another attempt is needed, and the turn if it is held."""

    model_config = ConfigDict(frozen=True)

    landed: SkipValidation[Landed[T] | None]
    turn: str | None


class _Finalized(BaseModel):
    """Whether an attempt was committed, and the turn if it is held."""

    model_config = ConfigDict(frozen=True)

    landed: bool
    turn: str | None


class _PlantedFinalize(BaseModel):
    """The request that commits an attempt, and the digest of its manifest."""

    model_config = ConfigDict(frozen=True)

    request: CreateTableVersionRequest
    judged: str


@contextmanager
def writing_data(operation: str, *, attempt: int) -> Generator[None]:
    """Trace the block, in which Lance writes a table's data, as the attempt number `attempt` of `operation`, from 1.

    Lance writes from native code that no Python instrumentation sees. An error's text can quote the caller's values, so a
    failed span has only its class. A lost race and a refusal of the request are no failures of the catalog.
    """
    attributes = {"lance.catalog.operation": operation, "lance.catalog.attempt": attempt}
    with tracer.start_as_current_span(f"catalog.write {operation}", attributes=attributes, record_exception=False, set_status_on_exception=False) as span:
        try:
            yield
        except Exception as exc:
            if _fails_the_write(exc):
                mark_failed(span, type(exc))
            raise


def _fails_the_write(exc: Exception) -> bool:
    """Whether the door answers `exc` with a 5xx."""
    if isinstance(exc, _PlannedOnAStaleVersion) or (isinstance(exc, NothingStaged) and exc.measured == 0):
        return False
    return answers_as_fault(exc) and not refuses_the_write(exc)


def _attempt_once[T](
    commit: _StampedCommit,
    dataset: lance.LanceDataset,
    plan: Callable[[lance.LanceDataset], tuple[Transaction, T]],
    *,
    number: int,
    turn: str | None,
    next_turn: Callable[[], str | None],
) -> _AttemptOutcome[T]:
    """Plan, check and commit once. A failure before the commit itself deletes everything that the attempt wrote."""
    try:
        with writing_data(commit.operation, attempt=number):
            transaction, measured = plan(dataset)
    except _PlannedOnAStaleVersion:
        return _AttemptOutcome[T](landed=None, turn=next_turn())
    attempt = _commit_detached(commit, dataset, transaction, turn=turn)
    wrote: CommittedFiles | None = None
    recorded = finalizing = False
    try:
        _judge_attempt(commit, attempt)
        _file_the_attempt(commit)
        wrote = committed_files.added(
            dataset,
            attempt.detached,
            table_location=commit.table.location,
            branch=commit.ref,
            so=commit.so,
            transaction=attempt.stamped,
        )
        commit.table.record_committed_files(wrote)
        recorded = True
        planted = _write_the_finalize_manifest(commit, attempt)
        identifier = _prepare_the_finalize(commit, attempt, planted)
        landing = Landed[T](
            version=attempt.version,
            measured=measured,
            readback=readback_of(
                attempt.detached,
                commit.table.segments,
                uri=dataset.uri,
                version=attempt.version,
                transaction_uuid=attempt.stamped.uuid,
                branch_identifier=identifier,
            ),
            table_schema=attempt.detached.schema,
        )
        finalizing = True
        finalized = _finalize_attempt(commit, attempt, planted, wrote=wrote, next_turn=next_turn)
        if not finalized.landed:
            return _AttemptOutcome[T](landed=None, turn=finalized.turn)
    except BaseException:
        discard_detached_manifest(attempt.location, commit.so, attempt.finalize_id)
        if not finalizing:
            _discard_an_attempt_refused_before_its_finalize(commit, dataset, attempt, wrote=wrote)
            if recorded:
                _forget_committed_files(commit.table, attempt.stamped)
        raise
    finally:
        discard_detached_manifest(attempt.location, commit.so, attempt.detached.version)
    return _AttemptOutcome[T](landed=landing, turn=finalized.turn)


def _prepare_the_finalize(commit: _StampedCommit, attempt: _Attempt, planted: _PlantedFinalize) -> str | None:
    """Wait while another commit has the branch's turn, then record the author. Return the branch's identifier.

    A commit that was not announced is announced later only in the name of the author recorded for exactly this manifest
    (ADR 0187).

    Raises:
        TurnWaitRefusedError: Too many threads are already waiting.
        TableChangedError: The table's branches cannot be listed any more.
        ServiceUnavailableError: The catalog's database or the object store did not answer.
    """
    commit.table.wait_for_turn(commit.ref, mine=attempt.turn)
    identifier = identifier_to_commit_to(commit.table.location, commit.so, commit.table.segments, branch=commit.ref)
    if commit.author is not None:
        ref_key = commit_rows.ref_key(commit.ref, identifier)
        commit.table.record_author(attempt.stamped.uuid, version=attempt.version, ref=ref_key, author=commit.author, manifest=planted.judged)
    return identifier


def _file_the_attempt(commit: _StampedCommit) -> None:
    """Record that a commit is about to happen, so that it is announced even if this process stops after it.

    Do it for every attempt, since a later one may be committed long after the first record.
    """
    commit.table.file_pending_commit()


def _discard_an_attempt_refused_before_its_finalize(
    commit: _StampedCommit, dataset: lance.LanceDataset, attempt: _Attempt, *, wrote: CommittedFiles | None
) -> None:
    """Delete what an attempt wrote. `wrote` is `None` where it was refused before its files were listed."""
    if wrote is None:
        wrote = _read_attempt_files(commit.table, commit.so, dataset, after=attempt.detached, transaction=attempt.stamped, branch=commit.ref)
    _discard_unlanded_attempt(commit.table, commit.so, attempt.stamped, wrote=wrote, branch=commit.ref)


def _commit_detached(commit: _StampedCommit, dataset: lance.LanceDataset, transaction: Transaction, *, turn: str | None) -> _Attempt:
    """Add the properties to the transaction and write it as a detached version."""
    stamped = replace(transaction, read_version=dataset.version, transaction_properties={**(transaction.transaction_properties or {}), **commit.properties})
    detached = lance.LanceDataset.commit(dataset, stamped, detached=True)
    # Take it from the detached version. `dataset` reports the table's root even for a branch (pylance 13.0.0).
    location = detached.uri
    version = dataset.version + 1
    finalize_id = manifest_bytes.detached_id()
    return _Attempt(dataset=dataset, stamped=stamped, detached=detached, location=location, version=version, finalize_id=finalize_id, turn=turn)


def _judge_attempt(commit: _StampedCommit, attempt: _Attempt) -> None:
    """Refuse a commit with a lost label, a bad encoding, a repeated primary key or a broken data contract."""
    if commit.keeps_labels:
        _refuse_a_lost_label(attempt.dataset, attempt.detached)
    encoding.require_no_new_invalid_encoding(attempt.dataset, attempt.detached)
    primary_keys.refuse_repeats_in_version(attempt.detached, attempt.dataset, door=commit.properties[OPERATION_PROPERTY])
    contracts.require_kept(commit.table.contract(), attempt.dataset.schema, attempt.detached.schema, door=commit.properties[OPERATION_PROPERTY])


def _write_the_finalize_manifest(commit: _StampedCommit, attempt: _Attempt) -> _PlantedFinalize:
    """Write a copy of the detached manifest with the final version number in it, and make the request that commits it."""
    fs, base = dataset_fs(attempt.location, commit.so)
    versions = f"{base.rstrip('/')}/_versions"
    with fs.open_input_stream(f"{versions}/{manifest_names.detached_name(attempt.detached.version)}") as source:
        body = manifest_bytes.with_manifest_version(source.read(), attempt.version)
    with fs.open_output_stream(f"{versions}/{manifest_names.detached_name(attempt.finalize_id)}") as sink:
        sink.write(body)
    request = CreateTableVersionRequest(
        id=commit.table.segments,
        version=attempt.version,
        branch=commit.ref,
        manifest_path=f"{object_store_path(attempt.location)}/_versions/{manifest_names.detached_name(attempt.finalize_id)}",
        manifest_size=len(body),
    )
    return _PlantedFinalize(request=request, judged=commit_rows.manifest_digest(body))


def _finalize_attempt(
    commit: _StampedCommit, attempt: _Attempt, planted: _PlantedFinalize, *, wrote: CommittedFiles | None, next_turn: Callable[[], str | None]
) -> _Finalized:
    """Commit the attempt. If another writer came first, delete what it wrote."""
    try:
        commit.table.finalize_version(planted.request)
    except table_claims.TableChangedError:
        _discard_a_lost_finalize_unless_it_landed(commit, attempt, planted, wrote=wrote)
        raise
    except ConcurrentModificationError:
        if _discard_a_lost_finalize_unless_it_landed(commit, attempt, planted, wrote=wrote):
            # The store can report a conflict for a put that succeeded. Another attempt would apply the change twice.
            return _Finalized(landed=True, turn=attempt.turn)
        return _Finalized(landed=False, turn=next_turn())
    return _Finalized(landed=True, turn=attempt.turn)


def _discard_a_lost_finalize_unless_it_landed(commit: _StampedCommit, attempt: _Attempt, planted: _PlantedFinalize, *, wrote: CommittedFiles | None) -> bool:
    """Return whether the version is this attempt's after all. If it is another writer's, delete what the attempt wrote.

    Raises:
        ServiceUnavailableError: The store did not answer, so it is not known, and nothing but the staged manifest is
            deleted.
    """
    discard_detached_manifest(attempt.location, commit.so, attempt.finalize_id)
    landed = _landed_digest(commit.table, commit.so, location=attempt.location, version=attempt.version)
    if landed == planted.judged:
        return True
    if commit.author is not None:
        forget = partial(commit.table.forget_author, attempt.stamped.uuid, version=attempt.version)
        forget_unlanded_author(forget, commit.so, location=attempt.location, version=attempt.version, judged=planted.judged)
    if landed != _AMBIGUOUS_VERSION:
        _discard_unlanded_attempt(commit.table, commit.so, attempt.stamped, wrote=wrote, branch=commit.ref)
        _forget_committed_files(commit.table, attempt.stamped)
    return False


def _discard_unlanded_attempt(
    table: table_claims.DoorTable,
    so: StorageOptions,
    transaction: Transaction,
    *,
    wrote: CommittedFiles | None,
    branch: str | None,
) -> None:
    """Delete the files that an attempt wrote. Call it only once the attempt can no longer be committed.

    A delete that fails is logged, since another error may be on its way. Lance's cleanup removes such a file after 7
    days.
    """
    own = committed_files.written_by(transaction, wrote, branch=branch)
    for path in own:
        delete_table_object(table.location, so, path)
    log.info("commit_attempt_discarded", extra={"table": table.segments, "transaction": transaction.uuid, "files": len(own)})


def _forget_committed_files(table: table_claims.DoorTable, transaction: Transaction) -> None:
    """Delete the record of an attempt's files. A failure is logged and leaves the record."""
    try:
        table.forget_committed_files(transaction.uuid)
    except LanceNamespaceError as exc:
        log.warning("committed_files_unforgotten", extra={"table": table.segments, "transaction": transaction.uuid, "error": str(exc)[:300]})


def _read_attempt_files(
    table: table_claims.DoorTable, so: StorageOptions, before: lance.LanceDataset, *, after: lance.LanceDataset, transaction: Transaction, branch: str | None
) -> CommittedFiles | None:
    """List the files that a refused attempt added, or return `None` where they cannot be read.

    That is a store that does not answer, or a schema pyarrow cannot make, such as a blob type on bytes. An error here
    would hide why the attempt was refused.
    """
    try:
        return committed_files.added(before, after, table_location=table.location, branch=branch, so=so, transaction=transaction)
    except (OSError, TypeError) as exc:
        log.warning("commit_attempt_files_unread", extra={"table": table.segments, "transaction": transaction.uuid, "error": str(exc)[:300]})
        return None


#: The digest of a version that has two manifests (`committed_manifest_digest`). It does not show whose commit it is, so
#: nothing is deleted.
_AMBIGUOUS_VERSION: Final = ""


def _landed_digest(table: table_claims.DoorTable, so: StorageOptions, *, location: str, version: int) -> str | None:
    """Return what `committed_manifest_digest` does.

    Raises:
        ServiceUnavailableError: The store did not answer. Do not try again: the attempt may have been committed.
    """
    try:
        return committed_manifest_digest(location, so, version)
    except OSError as exc:
        log.warning("commit_landing_unread", extra={"table": table.segments, "version": version, "error": str(exc)[:300]})
        raise ServiceUnavailableError(f"the object store did not answer whether version {version} landed; describe the table before retrying") from exc


def forget_unlanded_author(forget: Callable[[], None], so: StorageOptions, *, location: str, version: int, judged: str) -> None:
    """Delete the author of an attempt with `forget`, unless `version` holds the attempt's manifest, whose digest is `judged`.

    A failure is only logged.
    """
    try:
        if committed_manifest_digest(location, so, version) == judged:
            return
        forget()
    except (OSError, LanceNamespaceError) as exc:
        log.warning("commit_author_unforgotten", extra={"location": location, "version": version, "manifest": judged, "error": str(exc)[:300]})


def committed_manifest_digest(location: str, so: StorageOptions, version: int) -> str | None:
    """Return the digest of a version's manifest, or `None` where there is no such version.

    Lance has two ways to name a manifest and reads only one of them for a table. If both files are there, the answer is
    an empty string.

    Args:
        location: The table's location, or `<location>/tree/<branch>` for a branch.
        so: The storage options.
        version: The version.

    Raises:
        OSError: The store refused the read or did not answer.
    """
    fs, base = dataset_fs(location, so)
    found: list[str] = []
    for name in manifest_names.committed_names(version):
        try:
            with fs.open_input_stream(f"{base.rstrip('/')}/_versions/{name}") as source:
                found.append(commit_rows.manifest_digest(source.read()))
        except FileNotFoundError:
            continue
    if not found:
        return None
    return found[0] if len(found) == 1 else ""


#: What Lance raises for an expression that it cannot plan.
_UNPLANNED: Final = (ValueError, OSError, RuntimeError, pa.ArrowException)


def _plans(dataset: lance.LanceDataset, expression: str) -> bool:
    try:
        # Lance refuses a scan that computes constants alone (pylance 15.0.0), and every table has `_rowid`.
        dataset.to_table(columns={"probe": expression, "beside": "_rowid"}, limit=0)
    except _UNPLANNED:
        return False
    return True


def expressions_that_may_read_a_label(dataset: lance.LanceDataset, expressions: Sequence[str]) -> list[str]:
    """Return those SQL expressions that are not shown to read no classified column.

    Never parse the SQL for this: quoted and unusual names are easy to get wrong. An expression is left out only if Lance
    plans it on an empty table without the classified columns. Every other one is returned, an invalid one too: a
    write runs some expressions that a scan refuses, such as an `update` from a lookup in a map (pylance 15.0.0), so a
    refusal does not tell what an expression reads.

    An expression that is exactly a classified column's name is returned without planning it: it is that column whatever
    it means in SQL, so `current_date` reads a column of that name (pylance 15.0.0) and plans as the date without it.

    A name that no column has falls back on one that differs only in case (pylance 15.0.0), so such columns are taken out
    with the classified one, and an expression that reads only them is returned too.

    Raises:
        OSError: The schema could not be read, or the empty table not written.
    """
    labelled = {path.split(".", 1)[0].casefold() for path in classified_columns(dataset)}
    if not labelled or not expressions:
        return []
    unlabelled = pa.schema([field for field in dataset.schema if field.name.casefold() not in labelled])
    with tempfile.TemporaryDirectory() as scratch:
        kept = lance.write_dataset(unlabelled.empty_table(), f"{scratch}/kept")  # noqa: TID251
        return [expression for expression in expressions if expression.casefold() in labelled or not _plans(kept, expression)]


def _refuse_a_lost_label(before: lance.LanceDataset, after: lance.LanceDataset) -> None:
    """Raise `InvalidInputError` if a field with `rask.*` metadata is gone or its metadata differs."""
    kept = labelled_fields(after)
    lost = sorted(path for field_id, (path, governed) in labelled_fields(before).items() if kept.get(field_id, ("", {}))[1] != governed)
    if lost:
        raise InvalidInputError(
            f"this would remove the label on {', '.join(lost)}: a label leaves a field only through update_field_metadata, which a classifier does"
        )


class _StagedCapture(Exception):
    """Ends an operation once its commit has been captured."""


class NothingStaged(InternalError):
    """A captured operation made no commit.

    An update that matches no row does this (pylance 15.0.0), and its caller must handle it. For any other operation it
    is a fault of ours.
    """

    def __init__(self, version: int, measured: object) -> None:
        super().__init__(f"the operation planned on version {version} staged no version; its handle was not opened under managed versioning")
        #: The version that the operation was planned on. It is still the latest.
        self.version = version
        #: What `measure` returned.
        self.measured = measured


class _PlannedOnAStaleVersion(Exception):
    """Another writer has committed since the plan was made, so it has to be made again."""


class _CapturingNamespace(LanceNamespace):
    """A namespace that lets Lance prepare the commit of an operation, and then takes it instead of committing it.

    It exists because Lance's update, delete, merge, schema and metadata operations take no transaction properties
    (pylance 13.0.0). Once they do, it can go.

    With managed versioning, Lance writes a manifest and asks the namespace to make it the next version. This one keeps
    that request and raises.

    It says that the version planned on is the latest, even when a newer one is there. Otherwise Lance would retry by
    itself against a busy table, for minutes, before `commit_stamped` could take the turn.
    """

    def __init__(self, table: table_claims.DoorTable, so: StorageOptions, *, ref: str | None, planned: int) -> None:
        self._table = table
        self._so = so
        self._ref = ref
        self._planned = planned
        self.staged: dict[str, Any] | None = None

    def ref_location(self, branch: str | None) -> str:
        """The location of a branch, or of the table for `None`."""
        root = self._table.location.rstrip("/")
        return root if branch is None else f"{root}/{branch_layout.BRANCH_CONTAINER}/{branch}"

    def _latest(self, branch: str | None) -> int:
        """The version planned on, or the real latest version of another branch. pylance always opens main first."""
        if branch == self._ref:
            return self._planned
        return int(open_dataset(self.ref_location(branch), storage_options=self._so.in_clear() or None, session=shared_lance_session()).version)

    @override
    def namespace_id(self) -> str:
        return "rask-stamped-commit"

    @override
    def describe_table(self, request: DescribeTableRequest) -> DescribeTableResponse:
        return DescribeTableResponse(location=self._table.location, managed_versioning=True, storage_options=self._so.in_clear() or None)

    def _version(self, branch: str | None, version: int) -> TableVersion:
        location = self.ref_location(branch)
        fs, base = dataset_fs(location, self._so)
        for name in manifest_names.committed_names(version):
            info = fs.get_file_info(f"{base.rstrip('/')}/_versions/{name}")
            if info.type == pafs.FileType.File:
                break
        else:
            raise TableVersionNotFoundError(f"version {version} is not on the ref")
        when = info.mtime_ns // 1_000_000 if info.mtime_ns is not None else None
        return TableVersion(version=version, manifest_path=f"{object_store_path(location)}/_versions/{name}", manifest_size=info.size, timestamp_millis=when)

    @override
    def list_table_versions(self, request: ListTableVersionsRequest) -> ListTableVersionsResponse:
        branch = recorded_branch(dict(request).get("branch"))
        return ListTableVersionsResponse(versions=[self._version(branch, self._latest(branch))])

    @override
    def describe_table_version(self, request: DescribeTableVersionRequest) -> DescribeTableVersionResponse:
        # After the capture, Lance asks here whether its commit went through (pylance 15.0.0). An error makes it give up
        # after three reads. "Not found" would make it look at the store, find another writer's version and start again.
        if self.staged is not None:
            raise _StagedCapture
        asked = dict(request)
        branch = recorded_branch(asked.get("branch"))
        version = int(asked["version"]) if asked.get("version") is not None else self._latest(branch)
        if branch == self._ref and version > self._planned:
            raise TableVersionNotFoundError(f"version {version} is not on the ref")
        return DescribeTableVersionResponse(version=self._version(branch, version))

    @override
    def create_table_version(self, request: CreateTableVersionRequest) -> CreateTableVersionResponse:
        self.staged = dict(request)
        raise _StagedCapture

    def moved(self) -> bool:
        """Whether the store has a newer version than the one planned on."""
        try:
            self._version(self._ref, self._planned + 1)
        except TableVersionNotFoundError:
            return False
        return True


def captured[T](
    table: table_claims.DoorTable,
    so: StorageOptions,
    operation: Callable[[lance.LanceDataset], object],
    *,
    branch: str | None,
    measure: Callable[[lance.LanceDataset], T] | None = None,
) -> Callable[[lance.LanceDataset], tuple[Transaction, T | None]]:
    """Make a plan for `commit_stamped` that runs one of Lance's own operations and takes its transaction.

    An error that Lance raises for the operation itself, such as an invalid predicate, passes through.

    Args:
        table: The table.
        so: The storage options.
        operation: Runs the operation on a dataset. It never returns normally if it makes a commit.
        branch: The branch, which has to be the one given to `commit_stamped`.
        measure: Reads something from the same version before the operation, such as how many rows match.

    Raises:
        NothingStaged: The operation made no commit. The plan raises this.
    """

    def plan(dataset: lance.LanceDataset) -> tuple[Transaction, T | None]:
        ref = recorded_branch(branch)
        namespace = _CapturingNamespace(table, so, ref=ref, planned=int(dataset.version))
        handle = open_dataset(namespace_client=namespace, table_id=table.segments, session=shared_lance_session())
        handle = handle.checkout_version((ref, dataset.version) if ref is not None else dataset.version)
        measured = measure(handle) if measure is not None else None
        try:
            operation(handle)
        except Exception as exc:
            if namespace.staged is None:
                if is_retryable_conflict(exc):
                    raise _PlannedOnAStaleVersion from exc
                # This also matches on the message, which can quote the caller's own words, such as a column named
                # `concurrent`. So it counts only if there really is a newer version.
                if classify_commit_failure(exc) is CommitVerdict.RETRYABLE_CONFLICT and namespace.moved():
                    raise _PlannedOnAStaleVersion from exc
                raise
            if not isinstance(exc, (_StagedCapture, OSError, RuntimeError)):
                raise
        if namespace.staged is None:
            raise NothingStaged(int(dataset.version), measured)
        try:
            transaction = _staged_transaction(namespace.ref_location(ref), so, str(namespace.staged["manifest_path"]))
        except FileNotFoundError as exc:
            # Lance deletes the manifest it wrote once it sees that another writer has the version (pylance 13.0.0).
            if namespace.moved():
                raise _PlannedOnAStaleVersion from exc
            raise
        if namespace.staged.get("version") != dataset.version + 1:
            raise _PlannedOnAStaleVersion
        return transaction, measured

    return plan


def _staged_transaction(location: str, so: StorageOptions, manifest_path: str) -> Transaction:
    """Read the transaction of a manifest that Lance staged, and delete the manifest.

    pylance can only read it from a version, so a copy is written as a detached one, and deleted too.

    Raises:
        InternalError: The manifest has no transaction.
    """
    name = manifest_path.rsplit("/", 1)[-1]
    fs, base = dataset_fs(location, so)
    versions = f"{base.rstrip('/')}/_versions"
    detached = manifest_bytes.detached_id()
    try:
        with fs.open_input_stream(f"{versions}/{name}") as source:
            body = manifest_bytes.with_manifest_version(source.read(), detached)
        with fs.open_output_stream(f"{versions}/{manifest_names.detached_name(detached)}") as sink:
            sink.write(body)
        transaction = open_dataset(location, version=detached, storage_options=so.in_clear() or None, session=shared_lance_session()).read_transaction(detached)
    finally:
        discard_detached_manifest(location, so, detached)
        delete_table_object(location, so, f"_versions/{name}")
    if transaction is None:
        raise InternalError("the staged manifest carries no transaction")
    return transaction
