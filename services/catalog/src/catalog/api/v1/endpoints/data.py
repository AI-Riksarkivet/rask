"""Table data endpoints: Arrow-IPC writes, query, count, update/delete, plans, blob serving."""

import json
import logging
import re
from collections.abc import Callable
from typing import Annotated, Final

from fastapi import APIRouter, Body, Header, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from lance_namespace import (
    AnalyzeTableQueryPlanRequest,
    CountTableRowsRequest,
    CreateTableResponse,
    DeleteFromTableRequest,
    DeleteFromTableResponse,
    ExplainTableQueryPlanRequest,
    InsertIntoTableRequest,
    InsertIntoTableResponse,
    InvalidInputError,
    MergeInsertIntoTableRequest,
    MergeInsertIntoTableResponse,
    QueryTableRequest,
    QueryTableResponse,
    UnsupportedOperationError,
    UpdateTableRequest,
    UpdateTableResponse,
)
from lance_namespace_urllib3_client.models import QueryTableRequestColumns
from pydantic import BaseModel, StringConstraints

from catalog.api import idempotency as idem
from catalog.api import lineage_deps, table_create
from catalog.api.authz import door_gates
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import (
    ControlEmitterDep,
    DatabaseDep,
    DataNamespaceDep,
    DoorTableDep,
    LineageEmitterDep,
    NamespaceDep,
    NamespaceRootDep,
    ObjectUuidsDep,
    ResolverDep,
    RunDep,
    SettingsDep,
    StorageOptionsDep,
    TurnReadsDep,
)
from catalog.api.rask_params import RaskDataBase, RaskExternalBlobBase
from catalog.api.security import Caller, CurrentToken
from catalog.core import encoding, formats, lance_refusals, provenance_guard, query_bounds, version_retention
from catalog.core.formats import reject_unsupported_properties
from catalog.core.identifiers import parse_identifier, reconcile_body_id
from catalog.core.lineage_emit import DELETE, INSERT, MERGE_INSERT, OVERWRITE_TABLE, UPDATE
from catalog.core.modes import CreateMode, InsertMode
from catalog.core.run_context import IDEMPOTENCY_KEY_PROPERTY
from catalog.core.serialization import dump
from catalog.schemas import TableChangesRequest
from catalog.services import blob_serving
from catalog.services.tables import reads, writes
from catalog.services.tables.commits import CommittedUnderKey, KeyFence
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import about_table, audit_read
from lakehouse.governed.door_caller import caller_subject


log = logging.getLogger(__name__)


ARROW_FILE = "application/vnd.apache.arrow.file"

_OCTET_STREAM = "application/octet-stream"


class ArrowFileResponse(Response):
    """Declares Arrow FILE framing to the SCHEMA generator; the handler still builds its own response.

    FastAPI takes a door's documented 200 content type from `response_class`, and defaults it to
    `JSONResponse` — so without this, `docs/catalog-openapi.json` advertises `application/json` for a
    door that has never answered JSON, and `frontend/console/src/lib/api/generated/catalog.ts` is
    generated from that document ([[LH-186]]). Passing `responses=` alone does NOT fix it: FastAPI
    merges the two and the JSON default stays alongside the truth.
    """

    media_type = ARROW_FILE


class OctetStreamResponse(Response):
    """The same declaration for the blob door, whose payload is arbitrary bytes."""

    media_type = _OCTET_STREAM


spec_router = APIRouter(prefix="/v1/table", tags=["data"])

#: THE MANAGEMENT SURFACE ([[LH-021]]). This module serves SPEC operations on `router` and rask's own
#: on this one — split by AUDIENCE rather than by topic, because a spec client discovering a verb like
#: `blobs` or `commit` on a spec prefix meets something the Lance namespace document never defines.
#: Both routers inherit the same three rungs from `api/v1/router.py`.
management_router = APIRouter(prefix="/management/v1/table", tags=["data-management"])


# The LANCE-ONLY guard now lives in `catalog.core.formats` — four other doors take the same
# `properties` map and none of them called it while it was private to this module.


@spec_router.post("/{id}/create", response_model_exclude_none=True)
async def create_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    ns: NamespaceDep,
    root: NamespaceRootDep,
    context: AuthzContextDep,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
    control: ControlEmitterDep,
    so: StorageOptionsDep,
    run: RunDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    data: Annotated[bytes, Body(media_type=ARROW_STREAM_MEDIA_TYPE)],
    mode: str | None = None,
    properties: str | None = None,
    storage_options: Annotated[str | None, Query(description="REFUSED: storage access is the catalog's to vend.")] = None,
    data_base: RaskDataBase = [],  # noqa: B006 — FastAPI Query default, not mutated
    external_blob_base: RaskExternalBlobBase = None,
) -> CreateTableResponse:
    """Create a Lance table from an Arrow-IPC stream — ``create_table``; seeds ownership + lineage.

    ``mode=Overwrite`` over an existing table writes a new version of it ([[LH-242]],
    ``table_create``'s module docstring). Protection guards a table's drop, not its rows (ADR 0221), so a protected
    table takes it as any table does.

    ``properties`` is the spec-0.9 JSON-encoded query parameter. Client-supplied ``storage_options``
    are refused 400 (code 13), never dropped unread: storage access is the catalog's to vend (two-tier
    secret model), so callers can't redirect writes or splice credentials, and a caller who sent them is
    told they did not apply.

    ``data_base`` (#3-B, repeatable) spreads the table's fragments across the named approved buckets (Lance
    multi-base). Each MUST be on the ``LANCE_MULTIBASE_DATA_BASES`` allowlist — a caller can never point a
    base at an arbitrary bucket. Omitted → a single-location table exactly as before.

    ``external_blob_base`` ([[LH-209]]) asks to register ONE external blob base, so the table's blob
    columns may hold ``Blob.from_uri`` pointers under it. It must lie inside a ``LANCE_EXTERNAL_BLOB_BASES``
    entry approved for the table's warehouse and outside governed storage
    (``table_bases.requested_external_blob_base``). Omitted → no
    external base, and a pointer in the rows is refused.

    The run the request's Context names (:mod:`catalog.core.run_context`) is stamped into the commit and its inputs
    become the create event's version-pinned inputs; the write judge has already refused a create under a namespace requiring a run that
    names none, and an input the caller cannot read.
    """
    # BEFORE `idem.begin`, like the register door's: a malformed mode, id, base or property map is a SHAPE
    # refusal, answered from the request alone, with no claim to mint and give back on the store.
    create_mode = CreateMode.parse(mode)
    if storage_options is not None:
        raise InvalidInputError(
            "storage_options are not accepted on create: the catalog writes with its own credential and vends one for "
            "direct access through DescribeTable or DeclareTable"
        )
    shape = table_create.parse_create_shape(
        id,
        settings=context.settings,
        data_base=data_base,
        external_blob_base=external_blob_base,
        properties=properties,
    )
    # The body is shape too, read off the loop. The table read here is the one written, so the payload
    # is decoded once.
    table = await run_in_threadpool(writes.read_arrow_body, data, max_bytes=context.settings.max_body_bytes)
    # The payload's schema metadata becomes the table's, so a reserved key in it is a forged claim
    # whether or not the lineage stamp would later overwrite it ([[LH-208]]).
    provenance_guard.refuse_reserved_keys((table.schema.metadata or {}).keys(), door="create payload")
    formats.refuse_flag_locking_keys((table.schema.metadata or {}).keys(), door="create payload")
    # The table keeps the payload's field metadata, so its encoding knobs meet the properties' rule ([[LH-246]]).
    encoding.require_valid_field_encoding(table.schema)
    namespace = parse_identifier(id)[:-1]
    if (labels := provenance_guard.field_labels(table.schema)) and (parent := await resolver.object("namespace", namespace)) is not None:
        await door_gates.require_classifier_to_set_labels(context, door="create", obj=parent, label=fga_ids.canonical_object_id(namespace), labels=labels)
    # OPTIONAL BY SPEC CONSTRAINT (see `catalog.api.idempotency`): a stock Lance client sends no key
    # and is unaffected. A caller that sends one gets the first attempt's answer back rather than a
    # second execution of a door that DROPS AND REWRITES the dataset under `mode=Overwrite`.
    converge = await keyed.begin(
        target=fga_ids.canonical_object_id(parse_identifier(id)), takeover="unknown" if create_mode is CreateMode.OVERWRITE else "rerun"
    )
    if converge.replay is not None:
        return CreateTableResponse.model_validate(converge.replay.body)

    response = await table_create.create_governed_table(
        context=context,
        id=id,
        ns=ns,
        root=root,
        emitter=emitter,
        uuids=uuids,
        control=control,
        resolver=resolver,
        database=database,
        so=so,
        table=table,
        mode=create_mode,
        shape=shape,
        data_base=data_base,
        run=run,
    )
    # AFTER the door succeeded, and only then: a failure raises past this line, and records no outcome the caller
    # never received. A refusal gives the claim back (`idem.keyed_door`); a fault leaves it in flight for its lease.
    await converge.remember(200, response)
    return response


# The published contract requires a body; the handler still accepts none, so a missing body meets the
# same 400 `InvalidInput` as missing bounds instead of FastAPI's 422.
@spec_router.post("/{id}/insert", response_model_exclude_none=True)
async def insert_into_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    table: DoorTableDep,
    settings: SettingsDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
    run: RunDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    turn_reads: TurnReadsDep,
    data: Annotated[bytes, Body(media_type=ARROW_STREAM_MEDIA_TYPE)],
    mode: str | None = None,
    branch: Annotated[str | None, Query(description="The ref to insert into. Omit for main.")] = None,
) -> InsertIntoTableResponse:
    """Append Arrow-IPC rows — ``insert_into_table``; emits an INSERT lineage event.
    ``branch`` targets a non-main branch (spec 0.9 query param for Arrow-IPC-body ops).

    ``mode=overwrite`` removes every row on the ref before inserting (spec.yaml InsertIntoTableRequest.mode),
    and it is recorded as ``overwrite_table`` with the ``OVERWRITE`` lifecycle state ([[LH-242]]). It asks the
    writer rung, not ``can_drop``: it keeps the table's schema, so it does what a delete of every row and an insert do
    (ADR 0099, [[LH-415]]), and like a delete it asks nothing of the table's protection, which guards its drop
    (ADR 0221).

    The verified caller and the run the request's Context names are stamped into the commit, on any ref ([[LH-225]], [[LH-497]]).

    Takes an optional ``Idempotency-Key`` (a UUID): a resend of the same request under the key (the same body bytes and
    parameters) is answered with the first request's response and commits nothing, the key sent with a different request
    or on another table, ref or mode is refused 400, and a request without one is served as ever."""
    segments = parse_identifier(id)
    # PARSED HERE, ONCE: pylance's `LanceDataset.insert` refuses a value outside Append/Overwrite with a
    # bare ValueError or OSError (500, measured on pylance 12.0.0), where the spec answers InvalidInput.
    # Ahead of the coerce because that opens the dataset, and a shape refusal costs no round trip.
    insert_mode = InsertMode.parse(mode)
    # Cast the incoming rows to the table's schema first, so a client that infers loose Arrow types (a
    # browser infers float64 for every JS number) can append to int64 columns — else the append 500s on
    # the mismatch. A genuinely incompatible payload becomes a clean 400 here, not a 500 downstream.
    data = await run_in_threadpool(writes.coerce_insert_arrow, table, so, data, branch=branch, max_bytes=settings.max_body_bytes, mode=insert_mode)
    req = InsertIntoTableRequest(id=segments, mode=insert_mode.value, branch=branch)
    # After every shape refusal, so a malformed body claims no key. The claim binds the mode too, so the key on another
    # mode is refused rather than answered with this append's response ([[LH-576]]).
    converge, answered = await _keyed_table_write(keyed, mode=insert_mode.value, segments=segments, branch=branch, answer=InsertIntoTableResponse)
    if answered is not None:
        return answered
    declared = await lineage_deps.declare_inputs(database=database, resolver=resolver, run=run, table=table)
    # A held commit turn is waited out here, in the event loop, so a writer waiting on it holds no request thread
    # ([[LH-259]]); the insert asks again right before Lance commits it.
    await table.wait_for_turn_in_loop(version_retention.recorded_branch(branch), reads=turn_reads)
    response, landed_before = await _keyed_commit(
        converge,
        InsertIntoTableResponse,
        lambda fence: writes.insert_into_table(
            table,
            so,
            req,
            data=data,
            max_bytes=settings.max_body_bytes,
            transaction_properties=_keyed_stamp(
                converge, lineage_deps.door_stamp(token, OVERWRITE_TABLE if insert_mode is InsertMode.OVERWRITE else INSERT, run)
            ),
            fence=fence,
        ),
    )
    if landed_before:
        return response
    # The version THIS insert committed, off the handle that committed it: a reopen would name whichever
    # append landed last.
    await lineage_deps.emit_measured_write(
        emitter,
        segments,
        location=table.location,
        judge=table.judge,
        so=so,
        token=token,
        operation=OVERWRITE_TABLE if insert_mode is InsertMode.OVERWRITE else INSERT,
        uuids=uuids,
        pin_version=response.version,
        # A branch has its own version sequence; reading this write back off main pins the edge to a
        # version that never carried it.
        branch=branch,
        run=run,
        declared=declared,
    )
    return response


async def _keyed_table_write[R: BaseModel](
    keyed: idem.KeyedDoor, *, segments: list[str], branch: str | None, answer: type[R], mode: str | None = None
) -> tuple[idem.Converge, R | None]:
    """Claim the request's ``Idempotency-Key`` for the table write on ``branch`` (an insert's in ``mode``), and the answer it already has.

    The four table writes whose blind retry applies again (an append lands its rows again, an update's ``x = x + 1`` adds
    again, a merge's or a delete's predicate takes rows another writer committed in between) share this one claim, under
    the rule :mod:`catalog.api.idempotency` states. The claim binds the door, the ref and the table, so the key on another
    of them is refused ([[LH-576]]), and keeps the request's digest, so the key sent with another request is refused too.
    The answer is the first attempt's when it recorded one; ``None`` means the door writes through :func:`_keyed_commit`.
    """
    moded = "" if mode is None else f" mode={mode}"
    converge = await keyed.begin_write(
        target=fga_ids.canonical_object_id(segments), qualifier=f"{moded} branch={version_retention.recorded_branch(branch) or ''}"
    )
    return converge, None if converge.replay is None else answer.model_validate(converge.replay.body)


async def _keyed_commit[R: BaseModel](converge: idem.Converge, answer: type[R], write: Callable[[KeyFence | None], R]) -> tuple[R, bool]:
    """Run ``write`` fenced under the request's key (:meth:`idem.Converge.fence`) and record what it answers; the answer, and
    whether an earlier attempt under the key had committed the write, which this one then answers from that commit's stamp
    and does not write again.

    A row write stamps its answer beside its key (``tables.writes``), so an attempt that took the key over from one lost
    after its commit answers what that commit answered.
    """
    try:
        response = await run_in_threadpool(write, converge.fence())
    except CommittedUnderKey as landed:
        response = answer.model_validate({**landed.answer, "version": landed.version})
        await converge.remember(200, response)
        return response, True
    # Recorded as soon as the write has committed: a failure after this line (the lineage emit) answers the caller an
    # error, and its resend under the key is answered with this commit rather than writing again.
    await converge.remember(200, response)
    return response, False


def _keyed_stamp(converge: idem.Converge, stamp: dict[str, str]) -> dict[str, str]:
    """The door's ``stamp`` and, under a key, the key, which its commit carries for a takeover to find."""
    return stamp if converge.mark is None else {**stamp, IDEMPOTENCY_KEY_PROPERTY: converge.mark}


#: ``spec.yaml`` MergeInsertIntoTable ``on``: required, a Lance field path per repetition, together one composite key.
MergeKeyQuery = Annotated[
    list[Annotated[str, StringConstraints(min_length=1)]],
    Query(
        min_length=1,
        description=(
            "Lance field paths to match rows on. Repeat the parameter once per field to match on a composite key; "
            "a row matches only when every listed field is equal."
        ),
    ),
]


@spec_router.post("/{id}/merge_insert", response_model_exclude_none=True)
async def merge_insert_into_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    table: DoorTableDep,
    settings: SettingsDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
    run: RunDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    data: Annotated[bytes, Body(media_type=ARROW_STREAM_MEDIA_TYPE)],
    on: MergeKeyQuery,
    when_matched_update_all: bool | None = None,
    when_matched_update_all_filt: str | None = None,
    when_not_matched_insert_all: bool | None = None,
    when_not_matched_by_source_delete: bool | None = None,
    when_not_matched_by_source_delete_filt: str | None = None,
    timeout: str | None = None,  # noqa: ASYNC109 — the spec's own query parameter of MergeInsertIntoTable, a string the backend reads
    use_index: bool | None = None,
    branch: Annotated[str | None, Query(description="The ref to merge into. Omit for main.")] = None,
) -> MergeInsertIntoTableResponse:
    """Upsert Arrow-IPC rows — ``merge_insert_into_table``; emits a MERGE_INSERT lineage event.
    The ``*_filt`` SQL filters, ``timeout``, ``use_index`` and ``branch`` are spec-0.9 query params.

    The verified caller and the run the request's Context names are stamped into the commit, on any ref, and the run's
    inputs become the event's version-pinned inputs ([[LH-225]], [[LH-497]]).

    The merge builds no index: a writer builds one on the ``on`` key with its own pylance, committed through
    ``version/create``, and the maintenance sweep lists a table whose index no longer covers its rows (ADR 0162).

    Takes an optional ``Idempotency-Key`` (a UUID): a resend of the same request under the key (the same body bytes and
    parameters) is answered with the first request's response and commits nothing, the key sent with a different request
    or on another table or ref is refused 400, and a request without one is served as ever."""
    segments = parse_identifier(id)
    if timeout is not None:
        # The catalog plans and commits the merge itself, under the table's commit turn and its own attempt budget
        # (`tables.commits.commit_stamped`), so a timeout the caller names would bound nothing the merge waits on.
        raise UnsupportedOperationError("timeout cannot be served: the catalog commits a merge under its own commit turn and attempt budget; omit it")
    req = MergeInsertIntoTableRequest(
        id=segments,
        on=list(on),
        when_matched_update_all=when_matched_update_all,
        when_matched_update_all_filt=when_matched_update_all_filt,
        when_not_matched_insert_all=when_not_matched_insert_all,
        when_not_matched_by_source_delete=when_not_matched_by_source_delete,
        when_not_matched_by_source_delete_filt=when_not_matched_by_source_delete_filt,
        use_index=use_index,
        branch=branch,
    )
    converge, answered = await _keyed_table_write(keyed, segments=segments, branch=branch, answer=MergeInsertIntoTableResponse)
    if answered is not None:
        return answered
    declared = await lineage_deps.declare_inputs(database=database, resolver=resolver, run=run, table=table)
    response, landed_before = await _keyed_commit(
        converge,
        MergeInsertIntoTableResponse,
        lambda fence: writes.merge_insert_into_table(
            table,
            so,
            req,
            data=data,
            max_bytes=settings.max_body_bytes,
            transaction_properties=_keyed_stamp(converge, lineage_deps.door_stamp(token, MERGE_INSERT, run)),
            fence=fence,
        ),
    )
    if landed_before:
        return response
    # merge can add/change columns (schema drift at this version) → record the post-write schema, read
    # PINNED at the version this merge produced so a concurrent writer can't smuggle in a later schema.
    await lineage_deps.emit_measured_write(
        emitter,
        segments,
        location=table.location,
        judge=table.judge,
        so=so,
        token=token,
        operation=MERGE_INSERT,
        uuids=uuids,
        pin_version=response.version,
        # Pinned AND branched, together: the dataplane call above already takes `branch=branch`, so a
        # trailer that does not is measuring a different dataset than the one just written.
        branch=branch,
        run=run,
        declared=declared,
    )
    return response


@spec_router.post("/{id}/update", response_model_exclude_none=True)
async def update_table(
    *,
    id: str,
    body: UpdateTableRequest,
    keyed: idem.KeyedDoorDep,
    table: DoorTableDep,
    context: AuthzContextDep,
    so: StorageOptionsDep,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
) -> UpdateTableResponse:
    """Update rows matching a predicate — ``update_table``; emits an UPDATE lineage event.

    Takes an optional ``Idempotency-Key`` (a UUID): a resend of the same request under the key (the same body bytes) is
    answered with the first request's response and commits nothing, the key sent with a different request or on another
    table or ref is refused 400, and a request without one is served as ever."""
    # LANCE-ONLY (2026-08-15 ruling). An update door is the create door's back way in: a table
    # made as Lance could otherwise be asked to change format afterwards, and the guard's contract is
    # that a format-selecting property is never silently ignored — on any door that accepts one.
    reject_unsupported_properties(body.properties)
    formats.refuse_properties_kept_nowhere(body.properties, door="update")
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    expressions = [expression for _, expression in body.updates or []]
    await door_gates.require_classifier_to_copy_a_label(context, table=table, so=so, branch=body.branch, expressions=expressions)
    converge, answered = await _keyed_table_write(keyed, segments=segments, branch=body.branch, answer=UpdateTableResponse)
    if answered is not None:
        return answered
    response, landed_before = await _keyed_commit(
        converge,
        UpdateTableResponse,
        lambda fence: writes.update_table(
            table, so, body, transaction_properties=_keyed_stamp(converge, lineage_deps.door_stamp(context.token, UPDATE)), fence=fence
        ),
    )
    if landed_before or response.updated_rows == 0:
        # An update that matched no row committed no version (`writes.update_table`), so it wrote nothing to tell of.
        return response
    await lineage_deps.emit_measured_write(
        emitter,
        segments,
        location=table.location,
        judge=table.judge,
        so=so,
        token=context.token,
        operation=UPDATE,
        uuids=uuids,
        pin_version=response.version,
        # The ref the dataplane committed to: the version above is that ref's number, and on main the
        # same number is a different snapshot.
        branch=body.branch,
    )
    return response


@spec_router.post("/{id}/delete", response_model_exclude_none=True)
async def delete_from_table(
    *,
    id: str,
    body: DeleteFromTableRequest,
    keyed: idem.KeyedDoorDep,
    table: DoorTableDep,
    settings: SettingsDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
) -> DeleteFromTableResponse:
    """Delete rows matching a predicate — ``delete_from_table``; emits a DELETE lineage event.

    Takes an optional ``Idempotency-Key`` (a UUID): a resend of the same request under the key (the same body bytes) is
    answered with the first request's response and commits nothing, the key sent with a different request or on another
    table or ref is refused 400, and a request without one is served as ever."""
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    converge, answered = await _keyed_table_write(keyed, segments=segments, branch=body.branch, answer=DeleteFromTableResponse)
    if answered is not None:
        return answered
    response, landed_before = await _keyed_commit(
        converge,
        DeleteFromTableResponse,
        lambda fence: writes.delete_from_table(
            table, so, body, transaction_properties=_keyed_stamp(converge, lineage_deps.door_stamp(token, DELETE)), fence=fence
        ),
    )
    if landed_before:
        return response
    # A row-delete doesn't change columns, but the event at this new version still carries the
    # (unchanged) schema, so every version the feed records has one, not just writes.
    await lineage_deps.emit_measured_write(
        emitter,
        segments,
        location=table.location,
        judge=table.judge,
        so=so,
        token=token,
        operation=DELETE,
        uuids=uuids,
        pin_version=response.version,
        # The ref the dataplane committed to: the version above is that ref's number, and on main the
        # same number is a different snapshot.
        branch=body.branch,
    )
    return response


# A single-range ``bytes=`` header: ``bytes=0-3`` / ``bytes=100-`` / ``bytes=-500``. Multi-range and
# other units deliberately don't match — RFC 9110 §14.1.1 lets a server ignore a Range it doesn't
# support, so those fall through to the full 200 rather than a guessy 416.
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _parse_range(header: str | None) -> tuple[int | None, int | None] | None:
    """Parse a single-range ``Range`` header into ``(first, last)`` (both inclusive; ``None`` = open).

    ``bytes=-n`` (suffix) → ``(None, n)``; ``bytes=a-`` → ``(a, None)``; ``bytes=a-b`` → ``(a, b)``.
    Anything else — malformed, multi-range, non-bytes unit, ``last < first``, the empty ``bytes=-`` —
    returns ``None``, which the endpoint treats as "no range" (full 200), per RFC 9110's permission
    to ignore unsupported Range headers. Pure, so it is unit-testable without a dataset.
    """
    if not header:
        return None
    match = _RANGE_RE.match(header.strip())
    if not match:
        return None
    first, last = match.group(1), match.group(2)
    if not first and not last:
        return None
    if not first:
        return None, int(last)
    if not last:
        return int(first), None
    lo, hi = int(first), int(last)
    return None if hi < lo else (lo, hi)


def _serves(media_type: str) -> dict[int | str, dict[str, object]]:
    """The `responses=` a door answering BYTES needs, so its published contract matches what it sends.

    FastAPI reads the 200 content type from here and nowhere else. The `media_type` handed to the
    `Response` object is chosen at request time, long after the schema is generated — so without this
    a door answers Arrow for its whole life while `docs/catalog-openapi.json` says `application/json`,
    and `frontend/console/src/lib/api/generated/catalog.ts` is generated from that ([[LH-186]]).

    `{"type": "string", "format": "binary"}` is OpenAPI's way of saying "opaque bytes"; there is no
    schema for an Arrow FILE beyond its media type, and inventing one would describe the payload
    wrongly rather than leave it undescribed.
    """
    return {200: {"content": {media_type: {"schema": {"type": "string", "format": "binary"}}}}}


#: What the blob door answers besides a whole payload's 200: a range's 206, a null's 204, an unsatisfiable range's 416.
_BLOB_RESPONSES: Final[dict[int | str, dict[str, object]]] = {
    **_serves(_OCTET_STREAM),
    206: {
        "description": "The bytes a `Range` asked for, with `Content-Range`.",
        "content": {_OCTET_STREAM: {"schema": {"type": "string", "format": "binary"}}},
    },
    204: {"description": "The row holds no value: a null blob, which an empty payload's 200 is not."},
    416: {"description": "No byte the `Range` names lies in the payload; `Content-Range` gives its size."},
}


@management_router.get("/{id}/blobs", responses=_BLOB_RESPONSES, response_class=OctetStreamResponse)
async def read_table_blob(
    *,
    id: str,
    table: DoorTableDep,
    so: StorageOptionsDep,
    column: Annotated[str, Query(min_length=1)],
    row: Annotated[int, Query(ge=0)],
    version: Annotated[int | None, Query(ge=1)] = None,
    range_header: Annotated[str | None, Header(alias="Range")] = None,
    token: CurrentToken = None,
    if_range: Annotated[str | None, Header(alias="If-Range")] = None,
) -> Response:
    """Serve one blob payload over plain HTTP — the credential-less consumer path (§9 P1).

    A browser/notebook/service with NO storage credentials fetches blob bytes straight from the
    catalog: ``GET /management/v1/table/{id}/blobs?column=payload&row=3[&version=N]``. ``Range: bytes=…`` is
    honoured (206 + ``Content-Range``), an unsatisfiable range gets the RFC 416 + ``bytes */size``,
    and every response carries ``Accept-Ranges: bytes`` plus a strong ``ETag``
    (``"<version>-<column>-<row>"``) so clients can resume safely: an ``If-Range`` that no longer
    matches (the table was overwritten mid-download) downgrades the range to a full 200 instead of
    silently splicing bytes from two incarnations. The body is STREAMED in bounded windows (each a
    lazy ``BlobFile.read_range``), so a multi-GB payload never buffers in the catalog — the
    read-side mirror of the write-side body-limit OOM guard. ``row`` is the POSITIONAL index at the
    served version (pin ``version`` for a stable address across overwrites).

    ONE ROW PER REQUEST, and a client wanting the same byte range from MANY rows should not loop here
    ([[LH-035]]). pylance's ``LanceDataset.read_blob_ranges(blob_column, requests, selector=…)`` takes a
    sequence of ``(row, offset, length)`` tuples and plans them as ONE call — verified against
    pylance 11.0.0, and its signature unchanged on 13.0.0 — so N loops over this endpoint become N round trips and N independent
    plans where the batched API makes one. This door is deliberately the credential-less SINGLE-blob
    path; it is not the shape to build a scan on, and nothing here would tell a caller that.

    Authz: the router-level ``authorize`` maps the ``blobs`` suffix to reader-tier ``can_read_data``
    (same rung as ``/query``) — this endpoint serves DATA, so credential-vending tiers apply
    unchanged; it just removes the need for the credentials themselves.
    """
    blob = await run_in_threadpool(
        blob_serving.read_blob,
        table,
        so,
        column=column,
        row=row,
        version=version,
        range_spec=_parse_range(range_header),
        if_range=if_range,
    )
    # A BLOB READ IS THE MOST DISCLOSING READ THERE IS — it returns the bytes themselves — so it is
    # recorded with the address it served: the column, the version it resolved (pinned or the head), the
    # positional row at that version and the byte window. Version and row name one row exactly, so the
    # record says which bytes left without a second read to resolve the row's `_rowid`.
    # Before the 416 branch on purpose: an unsatisfiable RANGE still told the caller the object's size
    # and ETag, which is a probe worth having in the log.
    audit_read(
        subject=_reader(token),
        **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid),
        version=blob.version,
        columns=[column],
        row=row,
        offset=blob.start,
        length=blob.length,
    )
    if blob.null:
        # A null holds no value, which an empty payload's 200 would misreport as present and empty; a 204 carries no
        # Content-Length (RFC 9110 §8.6) and no range applies to it.
        return Response(status_code=204, headers={"ETag": blob.etag})
    headers = {"Accept-Ranges": "bytes", "ETag": blob.etag}
    if not blob.satisfiable:
        headers["Content-Range"] = f"bytes */{blob.size}"
        return Response(status_code=416, headers=headers)
    headers["Content-Length"] = str(blob.length)
    if blob.ranged:
        headers["Content-Range"] = f"bytes {blob.start}-{blob.end}/{blob.size}"
    # StreamingResponse iterates the sync generator in a threadpool (starlette iterate_in_threadpool),
    # so each bounded read_range window runs off the event loop and only one window is ever in memory.
    return StreamingResponse(
        blob.chunks(),
        status_code=206 if blob.ranged else 200,
        media_type=_OCTET_STREAM,
        headers=headers,
    )


def _column_names(columns: QueryTableRequestColumns | None) -> list[str] | None:
    """The source field paths a request narrowed its read to, or ``None`` when it named none (every column).

    The spec's ``columns`` carries either ``column_names`` or ``column_aliases`` (alias → source path); an alias is
    recorded by the path it reads, since the path is what was disclosed.
    """
    if columns is None:
        return None
    if columns.column_names:
        return columns.column_names
    if columns.column_aliases:
        return list(columns.column_aliases.values())
    return None


def _reader(token: Caller | None) -> str:
    """Who is reading — the verified subject, or the service itself on an unauthenticated profile.

    Same expression the grant doors use (`members.py`), and it must never be blank: a read record whose
    subject is empty answers the one question the log exists for with silence.
    """
    return caller_subject(token)


@spec_router.post(
    "/{id}/query",
    responses=_serves(ARROW_FILE),
    response_class=ArrowFileResponse,
)
def query_table(
    *,
    id: str,
    body: QueryTableRequest,
    table: DoorTableDep,
    data_ns: DataNamespaceDep,
    settings: SettingsDep,
    so: StorageOptionsDep,
    token: CurrentToken = None,
) -> Response:
    """Run a query and return matching rows as an Arrow-IPC file — wraps ``query_table``.

    The native query names the table, so its rows are served only when the name still resolves to the location the
    door opened ([[LH-530]]).
    """
    body.id = reconcile_body_id(parse_identifier(id), body.id)
    reads.refuse_a_branch_this_door_cannot_honour(body.branch, door="query_table")
    query_bounds.refuse_an_unbounded_boolean_chain(body.filter, field="filter")
    # PINNED TO THE VERSION WHOSE BASES WERE JUDGED ([[LH-279]]): the native query opens the table inside
    # Rust, where a planted base answered with another table's rows (lh279 m2).
    judged = table.open(so, version=body.version)
    query_bounds.refuse_an_unbounded_result(judged, k=body.k, offset=body.offset, columns=body.columns, max_bytes=settings.query_max_response_mb << 20)
    body.version = int(judged.version)
    with lance_refusals.caller_query("invalid query"):
        response = table.read_natively("query_table", body, via=data_ns)
    if not isinstance(response, QueryTableResponse) or not isinstance(response.data, bytes):
        raise TypeError(f"query_table must answer a QueryTableResponse carrying Arrow bytes, got {type(response).__name__}: {response!r:.200}")
    # AFTER the read, not before: an audit line for rows nobody received is a false record, and this
    # door's refusals (branch, identifier) raise above. § J1 — the estate authorized every read and then
    # forgot it happened.
    # `columns` is the spec's `QueryTableRequestColumns` (names or aliases), normalised to the field paths read: the
    # audit record is flat by contract, and a wrapper object would land differently in every sink.
    audit_read(
        subject=_reader(token),
        **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid),
        version=body.version,
        columns=_column_names(body.columns),
    )
    return Response(content=response.data, media_type=ARROW_FILE)


@management_router.post("/{id}/changes", responses=_serves(ARROW_FILE), response_class=ArrowFileResponse)
def table_changes(*, id: str, body: TableChangesRequest, table: DoorTableDep, so: StorageOptionsDep, token: CurrentToken = None) -> Response:
    """Rows that changed in ``(begin_version, end_version]`` — Arrow-IPC, like ``query``.

    Answers the change data feed `lance_docs/lance/format/table/row_id_lineage.md:426-454` documents, from one snapshot at
    the window's end, and refuses a window the version columns cannot describe; the rules and the
    consumer contract live in `catalog.services.changes`, the read in `tables.reads.read_changes`.

    A CHANGE FEED IS A READ, which settles both policy questions: it is gated like one and audited like
    one (§ J1), because following every row a table ever received is the most disclosing read
    available, not a metadata lookup.

    It names no person a notifier addresses: a version advance changes an OBJECT, not
    what any particular person may do, so it is an untargeted control event like the other 31 and
    reaches a feed rather than a person.

    THE GATE IS NOT AUTOMATIC — `read_actions.DATA_READ_ACTIONS` must name `changes`, or the router
    refuses the route for every caller. Any rung above the reader's refuses the feed's whole audience
    and records a write in the audit trail: measured 2026-09-08 at the writer rung, `can_write_data
    ALLOW` beside the `read_data` record for the same call. Pinned by
    `services/catalog/tests/test_fga_model_contract.py::test_a_door_admits_the_rung_its_tier_names_and_refuses_the_one_below`.
    """
    # ONE CALL FOR ALL THREE KINDS: the window is one snapshot, opened at its end, and `deleted` is
    # answered from the transaction range on that same handle rather than from a scan — learning which
    # rows a table LOST is as disclosing as learning which it gained, so it is audited identically.
    end, data = reads.read_changes(
        table, so, begin_version=body.begin_version, end_version=body.end_version, kind=body.kind, columns=body.columns, branch=body.branch
    )
    audit_read(
        subject=_reader(token),
        **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid),
        version=end,
        columns=body.columns,
        change_kind=body.kind,
    )
    # STREAMED, like the blob door above and for the same reason: a feed's size is a property of the
    # DATA and this door has no bound to offer — the version window is the only cursor, and one
    # version can carry the whole table. The audit is emitted BEFORE the first byte on purpose: the
    # disclosure is the request, and a consumer that hangs up mid-stream has still made it.
    #
    # RETURNED rather than declared as `response_class=` + `yield from`, which is the form the fastapi
    # skill prefers — and that preference is wrong for a producer that VALIDATES. Measured 2026-09-22
    # on this FastAPI: with `yield from`, the endpoint IS the generator, so a raise from the producer
    # lands after the response has begun and the caller receives **200 with an empty body**; returning
    # the response calls the producer in the endpoint body, where the same raise is a 500 that
    # `install_problem_handlers` turns into the 400 the caller can act on. `read_changes` pulls its
    # first batch eagerly for exactly that reason, and this line is the other half of it.
    return StreamingResponse(data, media_type=ARROW_FILE)


@spec_router.post("/{id}/count_rows")
def count_table_rows(
    *,
    id: str,
    table: DoorTableDep,
    data_ns: DataNamespaceDep,
    so: StorageOptionsDep,
    body: CountTableRowsRequest | None = None,
    token: CurrentToken = None,
) -> int:
    """Count the table's rows on the ref the request names — ``count_table_rows``; answers a bare JSON integer.

    Routed through `tables.reads` rather than straight to `native.call` so that `branch` is honoured. It
    was not: the parameter reached the upstream implementation, which answered from main regardless,
    so a branch-scoped count returned a plausible number for the wrong dataset with a 200.
    """
    req = body or CountTableRowsRequest()
    req.id = reconcile_body_id(parse_identifier(id), req.id)
    # A JSON INTEGER, per `components.responses.CountTableRowsResponse`: "Row count serialized
    # transparently as a bare number for the REST namespace."
    counted = reads.count_rows(table, so, req, data_ns=data_ns)
    # A COUNT IS A READ. It answers a question about the rows without returning them, and a subject that
    # can count is a subject that can probe — so it belongs in the same log as a query (§ J1).
    audit_read(subject=_reader(token), **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid), version=counted.version)
    return counted.count


@spec_router.post("/{id}/explain_plan")
def explain_table_query_plan(
    *, id: str, body: ExplainTableQueryPlanRequest, table: DoorTableDep, so: StorageOptionsDep, token: CurrentToken = None
) -> Response:
    """Return the logical query plan — ``explain_table_query_plan``; plain text, served once the name still resolves to the door's location."""
    body.id = reconcile_body_id(parse_identifier(id), body.id)
    # BOTH CHANNELS. `ExplainTableQueryPlanRequest` nests the whole query, so a branch can arrive at
    # the top level OR inside `query` — and guarding only the outer one left the inner one serving
    # main's plan with a 200 for a branch that had never been created. A guard that covers one of two
    # channels reads as a guard while being none. Each channel is judged on its own, since `main` in one says nothing
    # about the branch the other names ([[LH-547]]).
    reads.refuse_a_branch_this_door_cannot_honour(body.branch, door="explain_table_query_plan")
    reads.refuse_a_branch_this_door_cannot_honour(body.query.branch if body.query else None, door="explain_table_query_plan")
    query_bounds.refuse_an_unbounded_boolean_chain(body.query.filter if body.query else None, field="query.filter")
    judged = int(table.open(so, version=body.query.version if body.query else None).version)
    if body.query is not None:
        body.query.version = judged
    with lance_refusals.caller_query("invalid query"):
        result = table.read_natively("explain_table_query_plan", body)
    # A JSON-ENCODED STRING, per `components.responses`. It answered `text/plain`, which the 0.12.0
    # reqwest client rejects outright (the Python urllib3 client tolerates it, which is why rask's own
    # e2e never noticed). `JSONResponse` on a `str` encodes it AS a string, so a plan that happens to
    # look like JSON round-trips as the opaque text it is rather than being mistaken for structure.
    plan = result if isinstance(result, str) else json.dumps(dump(result))
    # AN EXPLAIN IS A READ OF THE SHAPE, not of the rows: it discloses the columns, the filters and
    # the plan the engine would run — exactly what a subject probing a table it may not query would
    # ask for. § J1 counts it as a read for that reason.
    audit_read(
        subject=_reader(token),
        **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid),
        version=judged,
        columns=_column_names(body.query.columns if body.query else None),
    )
    return JSONResponse(content=plan)


@spec_router.post("/{id}/analyze_plan")
def analyze_table_query_plan(
    *,
    id: str,
    body: AnalyzeTableQueryPlanRequest,
    table: DoorTableDep,
    data_ns: DataNamespaceDep,
    settings: SettingsDep,
    so: StorageOptionsDep,
    token: CurrentToken = None,
) -> Response:
    """Return the analyzed query plan with runtime metrics — ``analyze_table_query_plan``; plain text, served once the name still resolves to the door's location."""
    body.id = reconcile_body_id(parse_identifier(id), body.id)
    reads.refuse_a_branch_this_door_cannot_honour(body.branch, door="analyze_table_query_plan")
    query_bounds.refuse_an_unbounded_boolean_chain(body.filter, field="filter")
    # ANALYZE RUNS THE QUERY to report its metrics, so it spends what `/query` would and takes its bound.
    judged = table.open(so, version=body.version)
    query_bounds.refuse_an_unbounded_result(judged, k=body.k, offset=body.offset, columns=body.columns, max_bytes=settings.query_max_response_mb << 20)
    body.version = int(judged.version)
    with lance_refusals.caller_query("invalid query"):
        result = table.read_natively("analyze_table_query_plan", body, via=data_ns)
    # A JSON-ENCODED STRING, per `components.responses`. It answered `text/plain`, which the 0.12.0
    # reqwest client rejects outright (the Python urllib3 client tolerates it, which is why rask's own
    # e2e never noticed). `JSONResponse` on a `str` encodes it AS a string, so a plan that happens to
    # look like JSON round-trips as the opaque text it is rather than being mistaken for structure.
    plan = result if isinstance(result, str) else json.dumps(dump(result))
    # AN ANALYZE IS A READ OF THE ROWS: it runs the query and reports how many rows the filter matched, which is a
    # yes/no about the values, so it is recorded like the query it ran.
    audit_read(
        subject=_reader(token),
        **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid),
        version=body.version,
        columns=_column_names(body.columns),
    )
    return JSONResponse(content=plan)
