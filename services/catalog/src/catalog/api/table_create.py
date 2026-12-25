"""The steps of `POST /v1/table/{id}/create` after routing.

An Overwrite of an existing table commits a new version of the same table. It keeps its uuid, its grants and its history,
since revoking the grants would leave the overwriter alone with the earlier versions. It needs `can_drop`, because it
replaces the current schema and rows, and it ignores deletion protection, which guards only the drop (ADR 0221).
"""

import json
import logging
from collections.abc import Callable, Mapping
from functools import partial
from uuid import UUID, uuid4

import anyio
import pyarrow as pa
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    CreateTableResponse,
    DescribeTableRequest,
    InvalidInputError,
    LanceNamespace,
    TableAlreadyExistsError,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict, SkipValidation

from catalog.api import idempotency as idem
from catalog.api import lineage_deps
from catalog.api.announcing import Announcer
from catalog.api.authz import door_gates, hierarchy, object_grants, write_doors
from catalog.api.authz.context import AuthzContext
from catalog.api.dependencies import Resolver, declared_base_judge, door_commit_filer, governed_storage
from catalog.api.security import actor_of
from catalog.core import encoding, native, provenance_guard, run_context, table_objects
from catalog.core.base_judge import BaseJudge
from catalog.core.config import Settings
from catalog.core.formats import reject_unsupported_properties
from catalog.core.identifiers import parse_identifier
from catalog.core.lineage_emit import CREATE_TABLE, OVERWRITE_TABLE, EmitFields, LineageEmitter, UuidReader, input_refs, run_inputs
from catalog.core.lineage_metadata import build_lineage_metadata, stamp_lineage_metadata
from catalog.core.modes import CreateMode
from catalog.core.run_context import RunContext, RunInput
from catalog.services import provenance, table_bases, table_claims
from catalog.services.announcement_intents import Announcement, ControlMessage, NameResolves
from catalog.services.commit_rows import CommitCaller
from catalog.services.tables import creation, versions
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


def table_exists(ns: LanceNamespace, segments: list[str]) -> bool:
    """Whether a table exists at `segments`, one that is only declared included. Blocks, so call it from a thread."""
    try:
        native.call(ns, "describe_table", DescribeTableRequest(id=segments, check_declared=True))
        return True
    except TableNotFoundError:
        return False


class CreateShape(BaseModel):
    """What a create asks for besides its rows, decoded from the request alone."""

    properties: dict[str, str] | None = None
    #: The external blob base to register. It is not approved yet: that is judged before the write.
    external_blob_base: str | None = None


def _parse_properties(raw: str | None) -> dict[str, str] | None:
    """Decode the `properties` query parameter, refusing anything but a JSON object of strings."""
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        # CPython raises a plain ValueError for an integer past its 4300-digit limit, and RecursionError for deep nesting.
        raise InvalidInputError(f"table properties is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise InvalidInputError(f"table properties must be a JSON object of string values, got {type(parsed).__name__}")
    properties: dict[str, str] = {}
    for key, value in parsed.items():
        if not isinstance(value, str):
            raise InvalidInputError(f"table properties must be a JSON object of string values; {key!r} is {type(value).__name__}")
        properties[key] = value
    return properties


def parse_create_shape(
    *,
    settings: Settings,
    data_base: list[str],
    properties: str | None,
    external_blob_base: str | None = None,
) -> CreateShape:
    """Decode a create's options, refusing a malformed one without a round trip.

    Call it before the idempotency claim, so that a request refused here holds no key.

    Raises:
        InvalidInputError: A data base is not on the allowlist, or a property is malformed, reserved or unsupported.
    """
    # Without this check a caller could have rows written to a bucket nobody approved.
    if data_base:
        approved = set(settings.multibase_data_base_list)
        rogue = [b for b in data_base if b not in approved]
        if rogue:
            raise InvalidInputError(f"data_base(s) not in the LANCE_MULTIBASE_DATA_BASES allowlist: {rogue}")
    parsed_properties = _parse_properties(properties)
    reject_unsupported_properties(parsed_properties)
    # The properties become the table's schema metadata, where some keys are reserved for provenance.
    provenance_guard.refuse_reserved_keys(parsed_properties or {}, door="create properties")
    # Every later write uses the encoding a create sets.
    encoding.require_valid_encoding(parsed_properties)
    return CreateShape(properties=parsed_properties, external_blob_base=external_blob_base)


async def create_governed_table(
    *,
    id: str,
    ns: LanceNamespace,
    root: str,
    context: AuthzContext,
    emitter: LineageEmitter,
    uuids: UuidReader,
    announcer: Announcer,
    resolver: Resolver,
    database: Database,
    so: StorageOptions,
    table: pa.Table,
    mode: CreateMode,
    shape: CreateShape,
    data_base: list[str],
    run: RunContext | None,
    converge: idem.Converge | None = None,
) -> CreateTableResponse:
    """Create a table from `table`, with its grants, provenance and announcements.

    The `table_created` event of a new table is filed before the write (ADR 0205). A create that stops after its write is
    announced by the relay, and one refused before it wrote withdraws the filing.

    `ns` is rooted at `root`, and a new table gets a directory of its own beneath it. `run` is judged already. `converge`
    is the claim of the request's idempotency key: a `Create` records on it, before the write, the answer for a resend.
    """
    await hierarchy.require_parent_exists(resolver, parse_identifier(id), ns=ns)
    # The base may not reach governed storage, or the table could be made to read another one's bytes.
    external_base = await run_in_threadpool(
        table_bases.requested_external_blob_base,
        shape.external_blob_base,
        table.schema,
        approved=context.settings.external_blob_bases_for(parse_identifier(id)[0]),
        warehouse=parse_identifier(id)[0],
        governed=governed_storage(context.settings, database),
    )
    segments = parse_identifier(id)
    table_id = fga_ids.canonical_object_id(segments)
    namespace = fga_ids.parent_namespace_id(segments) or ""
    created_by = context.token.subject if context.token is not None else None
    if context.settings.lineage_emit_enabled:
        table = stamp_lineage_metadata(table, build_lineage_metadata(namespace=context.settings.lineage_dataset_namespace))
    # Only an Overwrite asks this. Whether an ExistOk kept a table is known from its write (`CreatedTable.readback`),
    # since another create may write the table after a check here.
    overwrote_existing = mode is CreateMode.OVERWRITE and await run_in_threadpool(table_exists, ns, segments)
    overwriting: table_claims.DoorTable | None = None
    if overwrote_existing:
        overwritten = await resolver.table(segments, ns=ns)
        await door_gates.require_can_drop_table(context, table=overwritten)
        # The write is held to the table just authorized, whatever the name resolves to by then.
        overwriting = table_claims.DoorTable(
            ns,
            table_claims.claims_of(context.settings, database),
            overwritten,
            judge=declared_base_judge(context.settings, database),
            file_commit=door_commit_filer(context.settings, database),
            database=database,
            originator=announcer.originator,
        )
    operation = OVERWRITE_TABLE if overwrote_existing else CREATE_TABLE
    planned = None if overwrote_existing else await _planned(resolver, segments, root=root, so=so, converge=converge if mode is CreateMode.CREATE else None)
    grants = object_grants.GrantsBeforeWrite(context, resolver=resolver, segments=segments)
    # Keyed by the uuid each input was authorized as, so a rename since cannot put another table in the provenance.
    declared = await write_doors.declared_inputs(resolver, run)
    before_commit = await _declaring_inputs(database=database, resolver=resolver, declared=declared, table_id=table_id)
    create = partial(
        creation.create_table,
        ns,
        so,
        segments,
        table=table,
        root=root,
        # An Overwrite that found no table becomes a Create. A table made under the name since then is a conflict, because
        # overwriting it would skip the `can_drop` check above.
        mode=mode if overwrote_existing or mode is not CreateMode.OVERWRITE else CreateMode.CREATE,
        properties=shape.properties,
        external_blob_bases=[external_base] if external_base else [],
        data_bases=data_base or None,
        claims=table_claims.claims_of(context.settings, database),
        holder=table_id,
        transaction_properties=_attempted(run_context.commit_properties(run, author=created_by, operation=operation), planned),
        # Whom the reconciler names if it has to announce this write again.
        recorded_author=CommitCaller(author=created_by, originator=announcer.originator) if created_by is not None else None,
        overwriting=overwriting,
        before_commit=before_commit,
        file_commit=door_commit_filer(context.settings, database),
        before_register=grants,
        after_register=partial(grants.parent_as_authorized, ns),
        before_writing_declared=_writer_of_declared(context, segments=segments, database=database),
        table_uuid=planned.minted if planned is not None else None,
    )
    announced = [] if planned is None else [_created_announcement(planned, mode=mode, table_id=table_id, namespace=namespace, actor=actor_of(context.token))]
    target = fga_ids.table_object(planned.uuid) if planned is not None else table_id
    async with announcer.announcing(door="create_table", target=target, announcements=announced) as filing:
        async with filing.changing():
            written = await _write_the_table(create, kept=partial(creation.kept_table, ns, so, segments), ns=ns, mode=mode, grants=grants)
        response = await _govern_the_written(
            written,
            _Created(
                response=written.response,
                table=table,
                segments=segments,
                table_id=table_id,
                namespace=namespace,
                created_by=created_by,
                mode=mode,
                run=run,
                declared=declared,
                overwrote_existing=overwrote_existing,
                readback=written.readback,
            ),
            context=context,
            grants=grants,
            database=database,
            lineage=(emitter, uuids, so),
        )
        # An ExistOk that kept a table created nothing, and an Overwrite is announced as an `overwrite_table` write.
        if announced and written.readback is not None:
            await filing.send(_with_landing(announced[0], response))
    return response


async def _govern_the_written(
    written: creation.CreatedTable,
    created: _Created,
    *,
    context: AuthzContext,
    grants: object_grants.GrantsBeforeWrite,
    database: Database,
    lineage: tuple[LineageEmitter, UuidReader, StorageOptions],
) -> CreateTableResponse:
    """Settle the grants of a create that has written, check that the caller may see a kept table, and announce it."""
    response, segments = written.response, created.segments
    emitter, uuids, so = lineage

    # An existing table gains no grant from this request: making the caller its owner would hand over someone's table.
    # Grants written for a uuid that lost the race to the name are revoked.
    table_uuid = written.uuid or await run_in_threadpool(table_claims.uuid_at, database, response.location or "", segments)
    await grants.take_back_unless_kept(table_uuid)
    if written.readback is None:
        # The answer holds the kept table's location and version, which a caller who may not see it must not learn.
        await door_gates.require_sight_of_kept(context, segments=segments, location=response.location or "", database=database)
    judge = declared_base_judge(context.settings, database)
    await _announce_the_create_on_lineage(created, table_uuid=table_uuid, emitter=emitter, uuids=uuids, so=so, judge=judge)
    return response


class _Planned(BaseModel):
    """The table a create may bring into being."""

    model_config = ConfigDict(frozen=True)

    uuid: str
    #: The uuid this request minted; `None` when it writes a table an earlier request declared.
    minted: str | None
    location: str
    landed: NameResolves


async def _planned(resolver: Resolver, segments: list[str], *, root: str, so: StorageOptions, converge: idem.Converge | None) -> _Planned | None:
    """The table a create would bring into being at `segments`; `None` when a written table is there already.

    It gets a new uuid, or keeps that of a table an earlier request only declared. The plan is recorded on `converge` with
    the answer the create gives if it lands.

    Raises:
        ConcurrentModificationError: Another attempt took the key over since; nothing was changed.
    """
    standing = await resolver.table_now(segments)
    if standing.location is None:
        minted = str(uuid4())
        planned = _Planned(
            uuid=minted,
            minted=minted,
            location=f"{root.rstrip('/')}/{minted}",
            landed=NameResolves(segments=segments, uuid=minted, written=True, attempt=uuid4().hex),
        )
    elif standing.uuid is not None and not await run_in_threadpool(table_objects.holds_a_version, standing.location, so):
        planned = _Planned(
            uuid=standing.uuid,
            minted=None,
            location=standing.location,
            landed=NameResolves(segments=segments, uuid=standing.uuid, written=True, attempt=uuid4().hex),
        )
    else:
        return None
    if converge is not None:
        await converge.intend([planned.landed], CreateTableResponse(location=planned.location, version=1))
    return planned


def _attempted(properties: dict[str, str], planned: _Planned | None) -> dict[str, str]:
    """`properties` with the id of this attempt, by which the relay tells whether this create's write landed."""
    attempt = planned.landed.attempt if planned is not None else None
    return properties if attempt is None else {**properties, run_context.CREATE_ATTEMPT_PROPERTY: attempt}


def _created_announcement(planned: _Planned, *, mode: CreateMode, table_id: str, namespace: str, actor: str | None) -> Announcement:
    """The `table_created` event a create files before it writes, with the version and location it expects."""
    event = CatalogControlEvent(
        action="table_created",
        object_type="table",
        object_id=fga_ids.table_object(planned.uuid),
        object_name=table_id,
        actor=actor,
        extra={"namespace": namespace, "version": 1, "mode": mode, "location": planned.location},
    )
    return Announcement(evidence=planned.landed, message=ControlMessage(event=event))


def _with_landing(announcement: Announcement, response: CreateTableResponse) -> Announcement:
    """`announcement` with the version and location the write answered, under the id it was filed with."""
    message = announcement.message
    if not isinstance(message, ControlMessage):
        return announcement
    extra = {**message.event.extra, "version": response.version or 1, "location": response.location}
    return announcement.model_copy(update={"message": ControlMessage(event=message.event.model_copy(update={"extra": extra}))})


async def _declaring_inputs(*, database: Database, resolver: Resolver, declared: Mapping[str, RunInput], table_id: str) -> Callable[[str, str], None] | None:
    """A callback that records the run's inputs as provenance just before the commit, from the thread that writes.

    `None` when the run declares no input.
    """
    if not declared:
        return None
    declaration = provenance.Declaration(database, inputs=await lineage_deps.seen_inputs(resolver, declared))

    def before_commit(table_uuid: str, location: str) -> None:
        declaration.declare_from_thread(provenance.SeenTable(uuid=UUID(table_uuid), name=table_id, location=location))

    return before_commit


def _writer_of_declared(context: AuthzContext, *, segments: list[str], database: Database) -> Callable[[str], None]:
    """A callback that checks, from the thread that writes, that the caller may write a table someone else declared."""

    def before_writing_declared(location: str) -> None:
        anyio.from_thread.run(partial(door_gates.require_writer_of_declared, context, segments=segments, location=location, database=database))

    return before_writing_declared


async def _write_the_table(
    create: Callable[[], creation.CreatedTable],
    *,
    kept: Callable[[], CreateTableResponse | None],
    ns: LanceNamespace,
    mode: CreateMode,
    grants: object_grants.GrantsBeforeWrite,
) -> creation.CreatedTable:
    """Run `create`, revoking its grants if it fails. An ExistOk that loses a race answers the winner's table as kept."""
    try:
        try:
            written = await run_in_threadpool(create)
        except object_grants.ParentChangedError:
            # The table an ExistOk would keep is in a namespace this caller was not authorized on.
            raise
        except TableAlreadyExistsError, ConcurrentModificationError:
            # A winner that has declared the table and not yet written it has no version to answer, so the conflict is
            # raised and a retry finds the table.
            if mode is not CreateMode.EXIST_OK or (winner := await run_in_threadpool(kept)) is None:
                raise
            return creation.CreatedTable(response=winner, readback=None)
    except Exception:
        # A declaration that could not be rolled back keeps its grants, or nobody could reach the table.
        await grants.take_back_unless_standing(ns)
        raise
    return written


class _Created(BaseModel):
    """What a create did, as its announcement needs it."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    response: CreateTableResponse
    # The written table is a pyarrow object pydantic cannot validate.
    table: SkipValidation[pa.Table]
    segments: list[str]
    table_id: str
    namespace: str
    created_by: str | None
    mode: CreateMode
    run: RunContext | None
    #: The run's inputs, by the uuid each was authorized as.
    declared: dict[str, RunInput]
    overwrote_existing: bool
    #: What the write answered about its commit; `None` for an ExistOk that kept a table, whose version is another request's.
    readback: versions.CommitReadback | None


async def _announce_the_create_on_lineage(
    created: _Created, *, table_uuid: str, emitter: LineageEmitter, uuids: UuidReader, so: StorageOptions, judge: BaseJudge
) -> None:
    """Emit the lineage event of a create: a write when it overwrote a table, else the table's creation."""
    response, table, segments, mode, run = created.response, created.table, created.segments, created.mode, created.run
    table_id, namespace, created_by = created.table_id, created.namespace, created.created_by
    overwrote_existing, committed = created.overwrote_existing, created.readback is not None
    readback = created.readback or await run_in_threadpool(
        versions.read_version_and_schema, str(response.location), so, segments, judge=judge, pin_version=response.version, branch=None
    )
    # The request's schema is the table's only when the create was new: a kept table has its own, and an overwrite keeps the
    # table's provenance metadata.
    schema_fields = readback.schema_fields if mode is CreateMode.EXIST_OK or overwrote_existing else versions.payload_schema_fields(table.schema, segments)
    inputs = await input_refs(run_inputs(run, judged=created.declared), uuids=uuids) if committed else None
    table_uuids = await uuids.table(segments, uuid=table_uuid)
    if overwrote_existing:
        await emitter.emit_write(
            table_id=table_id,
            namespace=namespace,
            author=created_by,
            version=response.version,
            operation=OVERWRITE_TABLE,
            fields=EmitFields(
                source_uri=response.location,
                schema_fields=schema_fields,
                inputs=inputs,
                run=run,
                uuids=table_uuids,
                event_time=readback.committed_at,
                transaction_uuid=readback.transaction_uuid,
            ),
        )
    else:
        await emitter.emit_create(
            table_id=table_id,
            namespace=namespace,
            author=created_by,
            version=response.version or 1,
            fields=EmitFields(
                source_uri=response.location,
                schema_fields=schema_fields,
                inputs=inputs,
                run=run,
                commits_rows=table.num_rows > 0 and committed,
                uuids=table_uuids,
                event_time=readback.committed_at,
                transaction_uuid=readback.transaction_uuid,
                committed=committed,
            ),
        )
