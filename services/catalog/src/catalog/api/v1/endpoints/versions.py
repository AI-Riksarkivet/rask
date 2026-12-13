"""Table version endpoints.

``list`` and ``describe`` delegate to the native backend, ``delete`` is served in-process through
``cleanup_old_versions``, ``create`` judges and finalizes a stock client's staged version (ADR 0157), and the two batch
ops answer 406, since the catalog judges one table version at a time (:func:`_batches_are_not_judged`).
"""

import logging
from functools import partial
from typing import Annotated, Final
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
    InternalError,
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
    TurnReadsDep,
)
from catalog.api.pagination import ListLimit, paginate_versions
from catalog.api.security import CurrentToken
from catalog.core import run_context, version_retention
from catalog.core.identifiers import parse_identifier, reconcile_body_id
from catalog.services import maintenance, managed_versions, provenance
from catalog.services.table_claims import DoorTable
from catalog.services.tables import versions
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AuditAction, AuditOutcome, about_table, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.lancekit import branch_layout
from lakehouse.process.own_threads import ThreadSet
from lakehouse.records import commit_records
from lakehouse.records.history_fences import HistoryWork
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


spec_router = APIRouter(prefix="/v1/table", tags=["version"])

#: THE MANAGEMENT SURFACE ([[LH-021]]). This module serves SPEC operations on `router` and rask's own
#: on this one — split by AUDIENCE rather than by topic, because a spec client discovering a verb like
#: `blobs` or `commit` on a spec prefix meets something the Lance namespace document never defines.
#: Both routers inherit the same three rungs from `api/v1/router.py`.
management_router = APIRouter(prefix="/management/v1/table", tags=["version-management"])


class HistoryRow(BaseModel):
    """One version of the table's commit log.

    OPEN ON PURPOSE: beside the fields named here a row carries whichever detail fields its operation has in Lance's
    transaction (`tables.versions._TXN_DETAIL_FIELDS`), a list as its count, so an operation a later Lance adds is
    listed with what it carries rather than dropped by a closed shape. A field the version has no value for is absent.
    """

    model_config = ConfigDict(extra="allow")

    version: int
    #: When the version was committed, as the manifest says it.
    timestamp: str
    #: Lance's own name for the operation (``Append``, ``Delete``, ``Overwrite``, ...); absent where the version's
    #: transaction could not be read.
    operation: str | None = None
    #: A delete's or an update's predicate as its caller wrote it, for a caller who may read the table's rows.
    predicate: str | None = None
    #: Whether the version set the table's columns.
    schema_set: bool | None = None
    #: Who committed the version, the verified caller the catalog recorded it for; absent where the catalog recorded no
    #: commit of it (a version committed past every door, or one older than the catalog's provenance).
    author: str | None = None
    #: The run that wrote the version, as its writer named it in the commit's Context; absent where it named none.
    run_id: UUID | None = None
    job_namespace: str | None = None
    job: str | None = None


class TableHistory(BaseModel):
    """A page of the table's commit log, newest first, and the token that continues it below the last version served
    (absent once the oldest version is served)."""

    table: str
    versions: list[HistoryRow]
    page_token: str | None = None


#: The highest version Lance numbers (a u64), and the digits it takes.
_MOST_VERSION: Final = 2**64 - 1
_MOST_VERSION_DIGITS: Final = len(str(_MOST_VERSION))


def _history_token(page_token: str | None) -> int | None:
    """The version a history page starts below, read off its token: a version number, as the door gave it.

    Raises:
        InvalidInputError: The token is not one this door gives.
    """
    if not page_token:
        return None
    # Measured by length first: Python refuses `int()` of more than 4,300 digits, and a version is Lance's u64.
    if len(page_token) > _MOST_VERSION_DIGITS or not page_token.isascii() or not page_token.isdigit() or int(page_token) > _MOST_VERSION:
        raise InvalidInputError(f"page_token must be the version number a history page answered, got {page_token[:_MOST_VERSION_DIGITS]!r}")
    return int(page_token)


@management_router.get("/{id}/history", response_model_exclude_none=True)
async def table_history(  # noqa: PLR0913 — the table, the store, the caller, the database and the page
    *,
    id: str,
    table: DoorTableDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    client: FgaClientDep,
    database: DatabaseDep,
    # `ge=1`: the page is a slice of the versions, and a negative bound would read as all but the last.
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    page_token: Annotated[str | None, Query(description="The token a page answered: the next page starts below the last version it served.")] = None,
) -> TableHistory:
    """The table's commit log, a page at a time — one row per version, newest first: **what** changed, **when**, and
    **who** committed it.

    WHAT and WHEN come from the format itself: ``versions()`` gives the timestamps and the transaction log the substance
    (the operation kind, the delete predicate exactly as the caller wrote it, which fields an update rewrote, fragment
    deltas, whether the schema was set). WHO is the catalog's own record, not the format's: every commit the catalog
    announces leaves its provenance as a row of its database (ADR 0231), and the page's versions are joined to those rows
    of the table's main in one statement, so each row carries the ``author`` the catalog verified and the ``run_id``,
    ``job_namespace`` and ``job`` its writer named, each absent where none is recorded.

    The describer's: ``can_get_metadata`` on the table, the same rung as describe/list-versions. A commit log is
    metadata about the data, so it is gated exactly like the schema is rather than being treated as public. One field
    of it is data: a delete's or an update's ``predicate`` names row values, so a row carries it only for a caller who
    may read the table's rows (``can_read_data``, [[LH-570]]).

    THE RUNG IS THE ROUTER'S, and this route has to be NAMED in ``read_actions.META_READ_ACTIONS`` to get it:
    ``authorize`` is a router-wide dependency, so an unnamed suffix is refused for every caller and no reader
    ever arrives. Pinned by
    ``services/catalog/tests/test_fga_model_contract.py::test_a_door_admits_the_rung_its_tier_names_and_refuses_the_one_below``.

    ``limit`` bounds one page's transaction reads, at most 200, so a table with 10k versions never turns a UI page
    into 10k object-store round trips; ``page_token`` reaches every version below, with no ceiling on the history.

    Raises:
        InvalidInputError: ``page_token`` is not a token this door gave.
        ServiceUnavailableError: The catalog's database did not answer the provenance read.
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


def _batches_are_not_judged(operation: str) -> UnsupportedOperationError:
    """The refusal for a multi-table commit: the catalog judges and finalizes one table version at a time.

    ``CreateTableVersion`` judges a staged manifest before the backend's put-if-not-exists, so a refusal leaves
    that table at its version. A batch finalizes several tables as one, and judging each before one atomic
    finalize is not something the ``dir`` backend offers, so a stock client commits each table on its own.
    """
    return UnsupportedOperationError(f"{operation} is not supported: commit each table through CreateTableVersion, which the catalog judges per table")


@spec_router.post("/version/batch-create", response_model_exclude_none=True)
def batch_create_table_versions(body: BatchCreateTableVersionsRequest) -> BatchCreateTableVersionsResponse:
    """Not supported (406): a batch finalizes several tables at once, and the catalog judges one at a time."""
    raise _batches_are_not_judged("BatchCreateTableVersions")


@spec_router.post("/batch-commit", response_model_exclude_none=True)
def batch_commit_tables(body: BatchCommitTablesRequest) -> BatchCommitTablesResponse:
    """Not supported (406): no sub-operation runs, ``declare_table`` and ``deregister_table`` included. Those two
    have their own doors, which carry the protection, ownership and lineage a batch would skip, and a version is
    committed per table through ``CreateTableVersion``."""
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
    branch: Annotated[str | None, Query(description="The ref whose version history to list. Omit for main.")] = None,
) -> ListTableVersionsResponse:
    """List the versions of table ``id`` via ``list_table_versions``; ``descending=true`` guarantees
    latest-to-oldest ordering, ``branch`` targets a non-main branch (spec 0.9 query params).

    PAGED HERE, NOT DOWNSTREAM, because the backend cannot page. Driven against a `dir` namespace
    2026-09-13 on a seven-version table: `limit=3` serves three rows and answers `page_token: None`,
    and a token it is handed changes nothing. `None` is what a client stops on, so forwarding `limit`
    told a caller asking for three of seven that it had seen everything — truncation wearing
    pagination's clothes.

    So the native call is made UNPAGINATED — the same rule `catalog.core.pagination` states for the name
    listings — and the cursor is this layer's. The full list is what the backend returns unbounded
    (measured: no limit gives all seven), and `ListLimit` still bounds what leaves the door.
    """
    req = ListTableVersionsRequest(
        id=parse_identifier(id),
        # Deliberately not forwarded: either one truncates or skips before this layer can page, and the
        # two cursors would then disagree about what "the next page" means.
        page_token=None,
        limit=None,
        descending=descending,
        branch=branch,
    )
    # The backend reports a branch the table lacks as a missing table; opening the ref answers the spec's 22 ([[LH-406]]).
    table.open_unchecked(so, branch=version_retention.recorded_branch(branch))
    answer = table.read_natively("list_table_versions", req)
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
    turn_reads: TurnReadsDep,
) -> CreateTableVersionResponse:
    """Finalize a client-staged manifest as the next version of the table or of one of its branches, after judging it
    ([[LH-471]], [[LH-490]], ADR 0157).

    The catalog answers ``managed_versioning=true``, so a stock writer stages ``_versions/<n>.manifest-<uuid>`` (under
    ``tree/<branch>/`` for a branch, which ``branch`` names) and asks here; ``managed_versions`` judges the version it
    describes against the one it follows on that ref and finalizes the judged bytes through the backend's
    put-if-not-exists. A refusal leaves the ref at its version and answers a typed spec error. A branch is created
    through ``CreateTableBranch``, and a branch this table does not list answers 404 (code 22).

    The staged manifest is judged at the door's location while it still holds the table authorized, and the finalize,
    which names the table, is made once the name is found still resolving there ([[LH-530]]).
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
        # Another writer took the version since this one staged it: a lost race, so its retry gets the ref's next turn ([[LH-259]]).
        await run_in_threadpool(table.hand_turn, ref.branch, managed_versions.writer_turn(caller, exc.transaction_uuid, exc.operation))
        raise
    commit = _StagedCommit(staged=staged, table=table, so=so, segments=segments, location=location, ref=ref, canonical=canonical, caller=caller)
    judged = await _judge_the_staged_version(commit, context=context, resolver=resolver)
    if judged.declared:
        # The finalize's pending entry declares the inputs just before it is filed (ADR 0231).
        table.declares(provenance.Declaration(database, inputs=await lineage_deps.seen_inputs(resolver, judged.declared)))
    response = await _finalize_the_judged_version(commit, judged, body=body, turn_reads=turn_reads)
    audit(
        AuditAction.COMMIT_VERSION,
        AuditOutcome.SUCCESS,
        subject=caller_subject(context.token),
        **about_table(canonical, table.resolved.uuid),
        version=staged.version,
        operation=staged.operation,
        branch=staged.branch,
    )
    await lineage_deps.emit_measured_write(
        emitter,
        segments,
        table=table,
        so=so,
        token=context.token,
        operation=managed_versions.lineage_operation(staged),
        uuids=uuids,
        pin_version=staged.version,
        branch=staged.branch,
        run=judged.run,
        declared=judged.declared,
        commits_rows=staged.creates and judged.verdict.adds_data,
    )
    return response


class _StagedCommit(BaseModel):
    """What judging and finalizing one staged version share: the version, the table and ref it continues, and its caller."""

    # `arbitrary_types_allowed` for `table`: the door's table is no pydantic type.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    staged: managed_versions.StagedVersion
    # The door's table is an opaque collaborator (an open dataset and its claims), not a value pydantic can judge.
    table: SkipValidation[DoorTable]
    so: StorageOptions
    segments: list[str]
    #: The table's location as the door holds it, where the staged manifest is judged.
    location: str
    ref: managed_versions.CommitRef
    canonical: str
    caller: str | None


async def _judge_the_staged_version(commit: _StagedCommit, *, context: AuthzContext, resolver: Resolver) -> _JudgedVersion:
    """Judge the staged version at the door's location, and record its author where it is announced."""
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
        # A table's first version holds no contract yet: one is set on a table that exists. A later one is judged by the
        # contract the table holds as it is judged, read now, so a contract set before then binds it.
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
            # A later version may change no field's labels (`managed_versions`); the first sets them, as a create does.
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
        # BEFORE THE FINALIZE: the reconciler signs a re-announcement only for the author the catalog recorded (ADR 0187).
        try:
            created = await run_in_threadpool(
                partial(
                    commit.table.record_author,
                    commit.staged.transaction_uuid,
                    version=commit.staged.version,
                    ref=commit.ref.key,
                    author=author,
                    manifest=commit.staged.manifest_digest,
                )
            )
        except commit_records.AuthorRecordedError as exc:
            raise InvalidInputError(
                f"commit refused: its transaction {commit.staged.transaction_uuid} is another commit's at version {commit.staged.version}"
            ) from exc
        except commit_records.UnreadableAuthorRecordError as exc:
            raise InternalError(f"commit refused: {exc}") from exc
    return created


class _JudgedVersion(BaseModel):
    """What judging a staged version decided: the verdict, the inputs its run declares, the run, and the author's record."""

    model_config = ConfigDict(frozen=True)

    verdict: managed_versions.Verdict
    declared: dict[str, run_context.RunInput]
    run: run_context.RunContext | None
    #: Whether this request created the author's record, which only it may forget.
    created: bool


async def _finalize_the_judged_version(
    commit: _StagedCommit,
    judged: _JudgedVersion,
    *,
    body: CreateTableVersionRequest,
    turn_reads: ThreadSet,
) -> CreateTableVersionResponse:
    """Record what the judged version adds, wait for its writer's turn (its record read on ``turn_reads``),
    and finalize it; the finalize's pending entry declares the version's inputs as provenance just before it is filed."""
    try:
        # BEFORE THE FINALIZE: each file the version adds is checked again from the moment it lands ([[LH-419]]).
        await run_in_threadpool(commit.table.record_committed_files, judged.verdict.files)
        writer = managed_versions.writer_turn(commit.caller, commit.staged.transaction_uuid, commit.staged.operation)
        # Waited out here, in the event loop, so a stock writer waiting holds no request thread; a turn handed to another stock
        # writer is not waited out, since this writer races it as Lance's own backoff spreads them ([[LH-259]]).
        kept = await commit.table.wait_for_doors_turn_in_loop(commit.ref.branch, reads=turn_reads, mine=writer.token if writer is not None else None)
        response = await run_in_threadpool(partial(managed_versions.finalize, writer=writer, kept=kept), commit.table, commit.staged, body, so=commit.so)
    except Exception:
        # Only the request that created the record deletes it: a retry sharing the transaction relies on its twin's. A
        # cancelled request is left out too, since its finalize may still land in the thread it runs in.
        if judged.created:
            await run_in_threadpool(managed_versions.forget_unlanded_author, commit.table, commit.staged, commit.so)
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
    """Describe one table version (the latest when the body names none).

    Backed by the native dir backend, which returns a spec-correct ``TableVersion`` (with ``manifest_path``
    / ``manifest_size`` / ``e_tag`` / ``timestamp``); ``native.call`` marshals the request to the dict the
    binding expects. A missing version raises the backend's ``TableVersionNotFoundError`` → 404. The answer names the
    table, so it is served only while the name still resolves to the door's location ([[LH-530]]).
    """
    req = body or DescribeTableVersionRequest()
    req.id = reconcile_body_id(parse_identifier(id), req.id)
    table.open_unchecked(so, branch=version_retention.recorded_branch(req.branch))
    described = table.read_natively("describe_table_version", req)
    return described


@spec_router.post("/{id}/version/delete", response_model_exclude_none=True)
async def batch_delete_table_versions(
    *,
    id: str,
    body: BatchDeleteTableVersionsRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
) -> BatchDeleteTableVersionsResponse:
    """Delete old versions of this table — never the current one, and never one a tag or a branch pins.

    ``ranges`` are the spec's ``VersionRange``: start inclusive, end exclusive, ``-1`` for "through the
    latest". A range that reaches the current version is refused (400), the spec's ``{0, -1}`` included:
    Lance commits by put-if-not-exists on the next number, so a deleted latest manifest is minted again
    by the next write and a pinned ``(table, version)`` would name different rows. A version a tag or a
    child branch pins is refused (409), naming the pin. Every range is judged before anything is
    deleted, and ``branch`` scopes the delete to that ref's own history.

    Owner tier (``can_drop``, the rung ``maintenance/run`` clears), and authorization alone governs it: this
    reclaims history, as ``maintenance/run`` does, and deletion protection guards dropping the table, not its
    history (ADR 0150). A version that must survive is tagged.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    return await run_in_threadpool(_delete_versions, table, so, body)


def _delete_versions(table: DoorTable, so: StorageOptions, body: BatchDeleteTableVersionsRequest) -> BatchDeleteTableVersionsResponse:
    ds = table.open_unchecked(so, branch=body.branch)
    ranges = [(r.start_version, r.end_version) for r in body.ranges]
    # [[LH-308]] Held while Lance deletes: it reads the refs once, so a tag or branch written meanwhile could pin a
    # version this deletes. A ref write holding it answers this request 409.
    # [[LH-232]] Each transaction file the cleanup removes is recorded; Lance records the rest itself.
    with table.history_held(HistoryWork.RECLAIM), stored_objects.recording_removed_transactions(branch_layout.ref_root(ds.uri, body.branch), so):
        deleted = maintenance.delete_versions(ds, ranges=ranges, branch=body.branch)
    return BatchDeleteTableVersionsResponse(deleted_count=deleted)
