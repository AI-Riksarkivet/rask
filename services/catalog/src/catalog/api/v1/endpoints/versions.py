"""The endpoints that list, describe, commit and delete table versions.

A client that writes with Lance itself commits through `create_table_version`, which judges every such commit (ADR 0157).
"""

import logging
from functools import partial
from typing import Annotated, Final, cast
from uuid import UUID

from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    BatchCommitTablesRequest,
    BatchCommitTablesResponse,
    BatchCreateTableVersionsRequest,
    BatchCreateTableVersionsResponse,
    BatchDeleteTableVersionsRequest,
    BatchDeleteTableVersionsResponse,
    CreateTableVersionRequest,
    CreateTableVersionResponse,
    DescribeTableVersionRequest,
    DescribeTableVersionResponse,
    InvalidInputError,
    ListTableVersionsRequest,
    ListTableVersionsResponse,
    UnsupportedOperationError,
)
from pydantic import BaseModel, ConfigDict, SkipValidation

from catalog.api import lineage_deps
from catalog.api.authz import decisions, door_gates, write_doors
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import (
    DatabaseDep,
    DoorTableDep,
    FgaClientDep,
    LineageEmitterDep,
    ObjectUuidsDep,
    Resolver,
    ResolverDep,
    StorageOptionsDep,
)
from catalog.api.pagination import ListLimit, paginate_versions
from catalog.api.security import CurrentToken
from catalog.core import run_context, version_retention
from catalog.core.identifiers import parse_identifier, reconcile_body_id
from catalog.services import commit_rows, maintenance, managed_versions, provenance
from catalog.services.table_claims import DoorTable
from catalog.services.tables import sizes, versions
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AuditAction, AuditOutcome, about_table, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.lancekit import branch_layout
from lakehouse.records.history_holds import HistoryWork
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions
from lakehouse.table_paths import store_place


log = logging.getLogger(__name__)


spec_router = APIRouter(prefix="/v1/table", tags=["version"])
management_router = APIRouter(prefix="/management/v1/table", tags=["version-management"])


class HistoryRow(BaseModel):
    """One version in the table's commit log.

    A row may hold further fields, the details Lance records for its operation, with a list given as its length. A field
    without a value is left out.
    """

    model_config = ConfigDict(extra="allow")

    version: int
    timestamp: str
    #: Lance's name for the operation, such as `Append` or `Delete`; absent when the transaction could not be read.
    operation: str | None = None
    #: The catalog's own name for the operation, such as `insert` or `compact_table`; absent when the catalog did not record the commit.
    recorded_operation: str | None = None
    #: How many rows the version holds; absent when Lance recorded no count.
    rows: int | None = None
    #: How many more rows it holds than the version before it, negative for fewer. A version that replaces rows changes the
    #: count by 0. Absent when the version before it is gone or has no count.
    rows_changed: int | None = None
    #: How many data files the version reads its rows from, without the files that hold large blobs apart; absent when Lance
    #: recorded no count.
    files: int | None = None
    #: How many more data files it has than the version before it, negative for fewer, as after a compaction. Absent when the
    #: version before it is gone or has no count.
    files_changed: int | None = None
    #: A delete's or an update's predicate, shown only to a caller who may read the table's rows.
    predicate: str | None = None
    #: Whether the version set the table's columns.
    schema_set: bool | None = None
    #: How many data files a `DataReplacement` put in the place of others; absent for any other operation.
    replacements: int | None = None
    #: Whether a `DataReplacement` changed values; `false` when the new files hold the same values as those they replaced.
    data_change: bool | None = None
    #: The verified caller; absent when the catalog did not record the commit.
    author: str | None = None
    #: The run as the writer named it; absent when it named none.
    run_id: UUID | None = None
    job_namespace: str | None = None
    job: str | None = None


class TableHistory(BaseModel):
    """A page of the table's commit log, newest first, and the token for the next page if there is one."""

    table: str
    versions: list[HistoryRow]
    page_token: str | None = None


#: The highest version number Lance can hold, a u64.
_MOST_VERSION: Final = 2**64 - 1
_MOST_VERSION_DIGITS: Final = len(str(_MOST_VERSION))


def _history_token(page_token: str | None) -> int | None:
    """The version a history page starts below, read off its token.

    Raises:
        InvalidInputError: The token is not a version number.
    """
    if not page_token:
        return None
    # The length comes first, because Python's `int()` raises on more than 4,300 digits.
    if len(page_token) > _MOST_VERSION_DIGITS or not page_token.isascii() or not page_token.isdigit() or int(page_token) > _MOST_VERSION:
        raise InvalidInputError(f"page_token must be the version number a history page answered, got {page_token[:_MOST_VERSION_DIGITS]!r}")
    return int(page_token)


@management_router.get("/{id}/history", response_model_exclude_none=True)
async def get_table_history(
    *,
    id: str,
    table: DoorTableDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    client: FgaClientDep,
    database: DatabaseDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    page_token: Annotated[str | None, Query(description="The previous page's `page_token`, to continue with older versions.")] = None,
) -> TableHistory:
    """The commit log of the table's main branch, newest first, a page at a time: what changed, when and by whom.

    Requires `can_get_metadata`. A delete's or an update's `predicate` names row values, so it is left out for a caller
    without `can_read_data`. A `page_token` that is not a version number is refused with 400.
    """
    before = _history_token(page_token)
    page = await run_in_threadpool(partial(versions.table_history, table, so, limit, before=before))
    rows = page.rows
    async with database.reading() as session:
        recorded = await provenance.commits_among(session, UUID(table.resolved.require_uuid()), versions=[int(row["version"]) for row in rows])
    for row in rows:
        if (who := recorded.get(int(row["version"]))) is not None:
            row.update(who.model_dump(exclude_none=True))
    if client is not None and token is not None and (uuid := table.resolved.uuid) is not None:
        reads = await decisions.check_recording_outage(client, user=token.subject, relation="can_read_data", obj=fga_ids.table_object(uuid))
        if not reads:
            for row in rows:
                row.pop("predicate", None)
    return TableHistory.model_validate({"table": id, "versions": rows, "page_token": None if page.before is None else str(page.before)})


@management_router.get("/{id}/size")
async def get_table_size(*, id: str, table: DoorTableDep, so: StorageOptionsDep, database: DatabaseDep) -> sizes.TableSize:  # noqa: ARG001
    """How many bytes the latest version of the table's main branch takes in the object store.

    Requires `can_get_metadata`. `bytes` is its data files and their blob files, and `blob_bytes` the blob files alone: a
    small blob lies inside its data file and counts in `bytes` only. An external blob is a pointer, and the object it
    points at is not counted. Older versions, other branches and indexes are not counted either.

    The catalog has no record of a data file it did not commit, as for a table registered with files it already had. That
    file counts at the size the table gives for it, and its blob files are left out. `complete` is false when `bytes` may be
    too low for that reason: there is such a file, and the table has a blob column or gives no size for the file.
    """
    latest = await run_in_threadpool(sizes.latest_files, table, so)
    async with database.reading() as session:
        return await sizes.size_of(session, UUID(table.resolved.require_uuid()), latest)


def _batches_are_not_judged(operation: str) -> UnsupportedOperationError:
    """The refusal of a commit of several tables at once.

    The namespace backend cannot commit several tables atomically after each has been judged.
    """
    return UnsupportedOperationError(f"{operation} is not supported: commit each table through CreateTableVersion, which the catalog judges per table")


@spec_router.post("/version/batch-create", response_model_exclude_none=True)
def batch_create_table_versions(body: BatchCreateTableVersionsRequest) -> BatchCreateTableVersionsResponse:  # noqa: ARG001
    """Not supported (406). Commit each table with `POST /v1/table/{id}/version/create`."""
    raise _batches_are_not_judged("BatchCreateTableVersions")


@spec_router.post("/batch-commit", response_model_exclude_none=True)
def batch_commit_tables(body: BatchCommitTablesRequest) -> BatchCommitTablesResponse:  # noqa: ARG001
    """Not supported (406), and none of the operations in the body is run.

    Commit each table with `POST /v1/table/{id}/version/create`, and declare or deregister each with its own call.
    """
    raise _batches_are_not_judged("BatchCommitTables")


@spec_router.post("/{id}/version/list", response_model_exclude_none=True)
def list_table_versions(
    *,
    id: str,
    table: DoorTableDep,
    so: StorageOptionsDep,
    limit: ListLimit,
    page_token: str | None = None,
    descending: bool | None = None,
    branch: Annotated[str | None, Query(description="The branch whose versions to list; omit for main.")] = None,
) -> ListTableVersionsResponse:
    """List a table's versions, a page at a time; `descending=true` gives the newest first.

    A branch the table does not have is answered 404 (code 22), and a `page_token` that is not a version number is
    refused with 400.
    """
    req = ListTableVersionsRequest(
        id=parse_identifier(id),
        # The page is cut below: given a limit, the backend cuts the list and answers no token for the rest.
        page_token=None,
        limit=None,
        descending=descending,
        branch=branch,
    )
    # Opening the branch answers the spec's code 22 for a missing one, which the backend reports as a missing table.
    table.open_unchecked(so, branch=version_retention.recorded_branch(branch))
    answer = cast("ListTableVersionsResponse", table.read_natively("list_table_versions", req))  # typed by the method's name
    rows = list(answer.versions or [])
    by_version = {row.version: row for row in rows}
    try:
        page, next_token = paginate_versions(list(by_version), page_token, limit, descending=bool(descending))
    except ValueError as exc:
        raise InvalidInputError(f"page_token must be a version number, got {page_token!r}") from exc
    answer.versions = [by_version[version] for version in page]
    answer.page_token = next_token
    return answer


@spec_router.post("/{id}/version/create", response_model_exclude_none=True)
async def create_table_version(
    *,
    id: str,
    body: CreateTableVersionRequest,
    table: DoorTableDep,
    context: AuthzContextDep,
    so: StorageOptionsDep,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
    resolver: ResolverDep,
    database: DatabaseDep,
) -> CreateTableVersionResponse:
    """Commit a manifest a client has staged in the table's storage as the next version of the table or of a branch.

    A Lance client makes this call itself when the table is described with `managed_versioning: true`. Before the commit,
    the change is checked as it would be on the table's other endpoints: the caller's permission for that operation, the
    run and inputs it must name, the table's data contract, and the files it adds. A refused commit leaves the table at
    its version and the staged manifest where it is.

    Refused with 409 when another writer has taken the version. A branch the table does not have is answered 404 (code
    22); create one with `POST /v1/table/{id}/branches/create`. A commit that writes more primary keys, or moves more
    rows, than the catalog can judge in a third of its pod's memory is refused with 400, whose problem body gives the most
    that fit as `rows_that_fit`.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    await run_in_threadpool(table.require_held)
    location = table.location
    canonical = fga_ids.canonical_object_id(segments)
    caller = context.token.subject if context.token is not None else None
    ref = await run_in_threadpool(managed_versions.commit_ref, location, so, version_retention.recorded_branch(body.branch))
    try:
        staged = await run_in_threadpool(managed_versions.stage, ref, so, body)
    except managed_versions.VersionTakenError as exc:
        # Another writer took the version meanwhile, so this writer's retry gets the branch's next turn.
        await run_in_threadpool(table.hand_turn, ref.branch, managed_versions.writer_turn(caller, exc.transaction_uuid, exc.operation))
        raise
    commit = _StagedCommit(staged=staged, table=table, so=so, segments=segments, location=location, ref=ref, canonical=canonical, caller=caller)
    judged = await _judge_the_staged_version(commit, context=context, resolver=resolver)
    if judged.declared:
        table.declares(provenance.Declaration(database, inputs=await lineage_deps.seen_inputs(resolver, judged.declared)))
    response = await _finalize_the_judged_version(commit, judged, body=body)
    audit(
        AuditAction.COMMIT_VERSION,
        AuditOutcome.SUCCESS,
        subject=caller_subject(context.token),
        **about_table(canonical, table.resolved.uuid),
        version=staged.version,
        operation=staged.operation,
        branch=staged.branch,
    )
    # The client made the transaction, so what the event says of it is read from the version.
    readback = await run_in_threadpool(
        versions.read_version_and_schema, table.location, so, segments, judge=table.judge, pin_version=staged.version, branch=staged.branch
    )
    await lineage_deps.emit_committed_write(
        emitter,
        segments,
        table=table,
        token=context.token,
        operation=managed_versions.lineage_operation(staged),
        uuids=uuids,
        readback=readback.model_copy(update={"branch_identifier": ref.identifier}),
        branch=staged.branch,
        run=judged.run,
        declared=judged.declared,
        commits_rows=staged.creates and judged.verdict.adds_data,
    )
    return response


class _StagedCommit(BaseModel):
    """A staged version, the table and branch it continues, and its caller."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    staged: managed_versions.StagedVersion
    table: SkipValidation[DoorTable]
    so: StorageOptions
    segments: list[str]
    #: The location the caller was authorized for, where the staged manifest is judged.
    location: str
    ref: managed_versions.CommitRef
    canonical: str
    caller: str | None


async def _judge_the_staged_version(commit: _StagedCommit, *, context: AuthzContext, resolver: Resolver) -> _JudgedVersion:
    """Judge the staged version and record its author; a refusal deletes the catalog's own copies of the manifest."""
    try:
        await door_gates.require_staged_operation(
            context,
            segments=commit.segments,
            location=commit.location,
            operation=commit.staged.operation,
            creates=commit.staged.creates,
            updates_existing_indices=commit.staged.updates_existing_indices,
            database=commit.table.database,
        )
        judge = commit.table.judge
        record = await run_in_threadpool(judge.read_record, commit.location)
        run = run_context.from_properties(commit.staged.properties)
        run_context.require_caller_authored(commit.staged.properties, caller=context.token.subject if context.token is not None else None)
        # A contract is set only on a table that exists, so a first version has none.
        held = None if commit.staged.creates else (await commit.table.read_governance()).contract
        verdict = await run_in_threadpool(
            partial(
                managed_versions.judge,
                base_judge=judge,
                external_bases=record.entries if record is not None else (),
                contract=held.contract() if held is not None else None,
            ),
            commit.staged,
            commit.so,
        )
        declared = await write_doors.judge_staged_run(
            context, resolver=resolver, ns=commit.table.namespace, segments=commit.segments, run=run, adds_data=verdict.adds_data
        )
        if commit.staged.creates:
            # Only a first version may set labels; `managed_versions` refuses a later one that changes any.
            labels = await run_in_threadpool(managed_versions.staged_field_labels, commit.staged, commit.so)
            await door_gates.require_classifier_to_set_labels(
                context, door="version/create", obj=fga_ids.table_object(commit.table.resolved.require_uuid()), label=commit.canonical, labels=labels
            )
        created = await _record_the_staged_author(commit)
    except BaseException:
        await run_in_threadpool(managed_versions.refuse, commit.staged, commit.so)
        raise
    finally:
        await run_in_threadpool(managed_versions.discard, commit.staged, commit.so)
    return _JudgedVersion(verdict=verdict, declared=declared, run=run, created=created)


async def _record_the_staged_author(commit: _StagedCommit) -> bool:
    """Record the staged version's author; whether this request created the record."""
    created = False
    author = commit.caller
    if author is not None:
        # Before the commit, because the reconciler announces a missed commit only for an author on record (ADR 0187).
        try:
            created = await run_in_threadpool(
                partial(
                    commit.table.record_author,
                    commit.staged.transaction.uuid,
                    version=commit.staged.version,
                    ref=commit.ref.key,
                    author=author,
                    manifest=commit.staged.manifest_digest,
                )
            )
        except commit_rows.AuthorRecordedError as exc:
            raise InvalidInputError(
                f"commit refused: its transaction {commit.staged.transaction.uuid} is another commit's at version {commit.staged.version}"
            ) from exc
    return created


class _JudgedVersion(BaseModel):
    """What judging a staged version decided."""

    model_config = ConfigDict(frozen=True)

    verdict: managed_versions.Verdict
    declared: dict[str, run_context.RunInput]
    run: run_context.RunContext | None
    #: Whether this request created the author's record; only the request that did may delete it.
    created: bool


async def _finalize_the_judged_version(
    commit: _StagedCommit,
    judged: _JudgedVersion,
    *,
    body: CreateTableVersionRequest,
) -> CreateTableVersionResponse:
    """Record the files the judged version adds, wait for the writer's turn, and commit it."""
    try:
        # Before the commit, so that every file is on record from the moment the version is live.
        await run_in_threadpool(commit.table.record_committed_files, judged.verdict.files)
        writer = managed_versions.writer_turn(commit.caller, commit.staged.transaction.uuid, commit.staged.operation)
        # Waiting in the event loop holds no request thread. A turn kept for another client-side writer is not waited out:
        # Lance's own backoff spreads those two apart.
        kept = await commit.table.wait_for_doors_turn_in_loop(commit.ref.branch, mine=writer.token if writer is not None else None)
        response = await run_in_threadpool(partial(managed_versions.finalize, writer=writer, kept=kept), commit.table, commit.staged, body, so=commit.so)
    except Exception as exc:
        # A retry of the same transaction relies on the first request's record, so only the request that created it settles
        # it. A cancelled request does not, because its commit may still land in the thread it runs in.
        if judged.created:
            await run_in_threadpool(managed_versions.settle_failure, commit.table, commit.staged, commit.so, failure=exc)
        raise
    return response


@spec_router.post("/{id}/version/describe", response_model_exclude_none=True)
def describe_table_version(
    *,
    id: str,
    table: DoorTableDep,
    so: StorageOptionsDep,
    body: DescribeTableVersionRequest | None = None,
) -> DescribeTableVersionResponse:
    """Describe one version of the table, the latest when the body names none.

    A version or a branch the table does not have is answered 404.
    """
    req = body or DescribeTableVersionRequest()
    req.id = reconcile_body_id(parse_identifier(id), req.id)
    table.open_unchecked(so, branch=version_retention.recorded_branch(req.branch))
    return cast("DescribeTableVersionResponse", table.read_natively("describe_table_version", req))  # typed by the method's name


@spec_router.post("/{id}/version/delete", response_model_exclude_none=True)
async def batch_delete_table_versions(
    *,
    id: str,
    body: BatchDeleteTableVersionsRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
) -> BatchDeleteTableVersionsResponse:
    """Delete old versions of the table, or of the branch the body names. This cannot be undone.

    Requires `can_drop`; deletion protection does not prevent it. Each range starts at `start_version` and ends before
    `end_version`, where `-1` means through the latest.

    A range that reaches the current version is refused with 400, so `{0, -1}` always is. A version a tag or a branch
    holds is refused with 409, which names the holder; tag a version to keep it. Also refused with 409 while a tag or
    branch of the table is being written. Every range is checked before anything is deleted.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    return await run_in_threadpool(_delete_versions, table, so, body)


def _delete_versions(table: DoorTable, so: StorageOptions, body: BatchDeleteTableVersionsRequest) -> BatchDeleteTableVersionsResponse:
    ds = table.open_unchecked(so, branch=body.branch)
    ranges = [(r.start_version, r.end_version) for r in body.ranges]
    # Lance reads the tags and branches once, so one written during the delete could pin a version it deletes.
    # Lance's audit records every file it removes except the transaction files, which are recorded here.
    with table.history_held(HistoryWork.RECLAIM), stored_objects.recording_removed_transactions(store_place(branch_layout.ref_root(ds.uri, body.branch)), so):
        deleted = maintenance.delete_versions(ds, ranges=ranges, branch=body.branch)
    return BatchDeleteTableVersionsResponse(deleted_count=deleted)
