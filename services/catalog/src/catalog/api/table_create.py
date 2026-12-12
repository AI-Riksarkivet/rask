"""The GOVERNED create — every step of ``POST /v1/table/{id}/create`` except the routing.

Moved out of ``api/v1/endpoints/data.py`` (catalog-api-03), where it was fourteen awaits and fifty
statements inline in the handler against a module median of two. ``schemas.py``'s own header states the
intent for that plane — "the endpoints stay routing-only" — and this is the sequence that never left.

The steps, and the order, are exactly what the door ran, because the ORDER is the contract:

1. shape guards that cost nothing (wildcards, the multi-base allowlist, ``properties`` as a map of
   strings, the LANCE-ONLY format rule) — :func:`parse_create_shape` — and the body read as an Arrow IPC stream
   (``tables.writes.read_arrow_body``). The door runs both before its idempotency claim, so a request that
   is invalid on its face never pays for a lookup (catalog-api-19) and never holds a key;
2. the parent-exists and live-trash guards — round trips, still strictly BEFORE the write;
3. the #21 lineage stamp into the decoded table's schema metadata;
4. the pre-existence probe, and for an Overwrite of an existing table its owner-tier drop gate and
   its deletion-protection guard;
5. the data-plane write, carrying the run the request's Context names in its transaction properties (the tier
   judge refused a missing run and an unreadable input before the door ran). A table this request brings into being is
   granted inside it, once its location's claim records its uuid and before the backend records it ([[LH-588]]), and a
   write that fails takes the grants back with the table;
6. the schema read-back, the lineage emit (``overwrite_table`` for an Overwrite of an existing table)
   and, for a table this request brought into being, the control emit.

**An Overwrite of an existing table is a new version of the same table** ([[LH-242]]). The spec's
words are "the existing table is dropped and a new table with this name is created" (spec.yaml
CreateTableRequest.mode), and the backend writes a Lance overwrite on the same dataset, whose earlier
versions stay readable by time travel. The catalog takes the second meaning whole: the id keeps its
grants (revoking them while the history they guard stays readable gave the overwriter that history and
took it from everyone else), and its provenance (``provenance_guard.keep_provenance``). The spec's "dropped"
survives as the owner-tier ``can_drop`` gate: the tip's schema and rows are replaced. Its protection is not asked:
protection guards the table's drop, and an overwrite keeps the table and every earlier version (ADR 0221).

It is a door's sequence, so it lives with the doors and asks ``catalog.api.authz``'s guards: they are the estate's one
implementation, and re-deriving them here would be the weakened duplicate the audit keeps finding elsewhere.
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
from catalog.services.tables import creation, versions
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


def table_exists(ns: LanceNamespace, segments: list[str]) -> bool:
    """True if a table already lives at ``segments`` (declared-only counts — it already holds an owner
    grant). Used to decide whether a create ``mode=Overwrite`` replaces an EXISTING table (which then
    needs the owner-tier gate, and is recorded as ``overwrite_table``) or
    creates a fresh one. Blocking native call → run in a threadpool."""
    try:
        native.call(ns, "describe_table", DescribeTableRequest(id=segments, check_declared=True))
        return True
    except TableNotFoundError:
        return False


class CreateShape(BaseModel):
    """What the create door decoded from the request itself, before its idempotency claim."""

    #: spec.yaml:3769-3775 types it as an object whose values are strings.
    properties: dict[str, str] | None = None
    #: The external blob base the create asks to register ([[LH-209]]), judged with settings before the write.
    external_blob_base: str | None = None


def _parse_properties(raw: str | None) -> dict[str, str] | None:
    """The ``properties`` query parameter as the spec types it, or a 400 naming what it is instead."""
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        # ValueError covers JSONDecodeError and the bare one CPython raises for an integer past its
        # 4300-digit conversion limit; RecursionError a value nested past the parser's depth, stack-bound from 3.14
        # (65,207 lists on CPython 3.15.2, aarch64). All three are the caller's.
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
    id: str,
    *,
    settings: Settings,
    data_base: list[str],
    properties: str | None,
    external_blob_base: str | None = None,
) -> CreateShape:
    """Refuse a create that is malformed on its face, and return what it decoded.

    Pure: no round trip, no write. The door calls it BEFORE its idempotency claim, beside the mode
    parse, so a request refused here is answered from the request alone, with no claim to mint and
    give back on the store.
    """
    # #3-B governance (the security crux): validate BEFORE any write. An off-allowlist base is a client
    # error (400), never a silent write to an unapproved bucket.
    if data_base:
        approved = set(settings.multibase_data_base_list)
        rogue = [b for b in data_base if b not in approved]
        if rogue:
            raise InvalidInputError(f"data_base(s) not in the LANCE_MULTIBASE_DATA_BASES allowlist: {rogue}")
    parsed_properties = _parse_properties(properties)
    # #78 format honesty: reject a client that tries to select another file format (see the helper).
    reject_unsupported_properties(parsed_properties)
    # Create properties are stamped onto the Lance file's schema metadata, so they meet the same
    # reserved-namespace rule as every other metadata write door ([[LH-208]]).
    provenance_guard.refuse_reserved_keys(parsed_properties or {}, door="create properties")
    # Every later write encodes under the knobs a create stamps, so a value Lance cannot honour is refused
    # before the claim ([[LH-246]]).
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
    """Create a Lance table from an Arrow-IPC stream, governed end to end.

    ``root`` is the root ``ns`` is rooted at, where a table this request brings into being is declared under its
    uuid (``tables.creation.declare_table``, ADR 0173 §5).

    ``mode``, ``shape`` and ``table`` arrive PARSED ONCE, by the door, which refuses a malformed one
    before its idempotency claim (``CreateMode.parse``, :func:`parse_create_shape`,
    ``tables.writes.read_arrow_body``); four decisions below turn on
    the mode: the pre-existence guards, the schema read-back and the announcements. ``run`` is the run the request's Context names, which the write judge already judged: it is stamped
    into the commit and its inputs become the event's inputs. ``converge`` is the request's keyed claim, where it sent a
    key: a ``Create`` records on it, before the write, what its landing leaves and the answer it then gives, so a resend
    after a lost answer is answered that.

    A table this request may bring into being (every create but an Overwrite of a standing table) is FILED BEFORE IT IS
    WRITTEN (ADR 0205): its ``table_created`` control event, landed once the name resolves, written, to the uuid the
    create declares (one it mints, or the one an earlier request declared under the name), and sent once this request
    committed that table. A create that stops after its write is announced by the catalog's relay, and one refused
    before it wrote withdraws the filing.
    """
    # THE ROUND TRIPS COME AFTER THE FREE CHECKS (catalog-api-19). These two both dial out — a
    # describe against the namespace backend and a trash-registry read on the object store — and they
    # used to be the handler's FIRST two statements, so the commonest way to get a create wrong (a
    # typo'd `data_base`, unparseable `properties`) cost two network round trips before the server
    # said what was actually wrong, and an outage of either answered 503/404 for a request that is
    # invalid on its face. Still strictly BEFORE the write, which is the property that matters: a
    # refusal here leaves nothing behind.
    #
    # #118: this door had NO parent guard at all — require_parent lives in tables.py and this route
    # lives here, so the Arrow create wrote real datasets into namespaces that do not exist, with a
    # live owner grant and no parent edge.
    await hierarchy.require_parent_exists(ns, "table", parse_identifier(id))
    # [[LH-209]] The one external blob base this create may register, judged before the write: none unless
    # the request names one, and never one that reaches governed storage.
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
    # #21: stamp the lineage coordinates into the Lance file's schema metadata so the data is
    # self-describing (reconcilable to the graph without the catalog). A metadata swap on the decoded
    # table that shares its buffers, so no payload is too large to stamp. Gated on lineage being
    # enabled: when off we don't stamp coordinates the graph never receives.
    if context.settings.lineage_emit_enabled:
        table = stamp_lineage_metadata(table, build_lineage_metadata(namespace=context.settings.lineage_dataset_namespace))
    # Pre-existence, computed BEFORE the write (declared-only counts — it already holds an owner grant), for an
    # Overwrite alone: an Overwrite of an EXISTING table replaces the tip's schema and rows, the spec's "dropped", so it
    # clears the owner-tier can_drop a real drop needs, not only the writer-tier can_create_table the router applied on
    # the parent, and it is announced as that table's overwrite, not its create. Whether an ExistOk kept a table is what
    # its write answers (`creation.CreatedTable.committed`), never this probe: a table only declared is written by every
    # mode, and a table another create wrote after the probe is kept ([[LH-492]]). A kept table's grants are its own:
    # the create takes back what it granted a uuid it did not keep (`take_back_unless_kept`).
    overwrote_existing = mode is CreateMode.OVERWRITE and await run_in_threadpool(table_exists, ns, segments)
    overwriting: table_claims.DoorTable | None = None
    if overwrote_existing:
        overwritten = await resolver.table(segments, ns=ns)
        await door_gates.require_can_drop_table(context, table=overwritten)
        # The table asked about is the one overwritten ([[LH-530]]).
        overwriting = table_claims.DoorTable(
            ns,
            table_claims.claims_of(context.settings, database),
            overwritten,
            judge=declared_base_judge(context.settings, database),
            file_commit=door_commit_filer(context.settings),
            database=database,
        )
    operation = OVERWRITE_TABLE if overwrote_existing else CREATE_TABLE
    planned = None if overwrote_existing else await _planned(resolver, segments, root=root, so=so, converge=converge if mode is CreateMode.CREATE else None)
    # The grants of a table this request brings into being are written before the backend records it ([[LH-588]]).
    grants = object_grants.GrantsBeforeWrite(context, resolver=resolver, segments=segments)
    # The inputs the run declares, by the uuid the write judge authorized each as: declared before the commit, and named by
    # the commit's announcement whatever their names hold by then.
    declared = await write_doors.declared_inputs(resolver, run)
    before_commit = await _declaring_inputs(database=database, resolver=resolver, declared=declared, table_id=table_id)
    # ``tables.creation.create_table`` picks the write path by schema off the event loop: a blob-v2 column needs
    # file format 2.2 (native create pins 2.1 and rejects it) → a direct 2.2 write; else → native create. (§9)
    create = partial(
        creation.create_table,
        ns,
        so,
        segments,
        table=table,
        root=root,
        # An Overwrite of a name the probe found no table under is a create: one made under the name since is refused as
        # the create's own conflict, never overwritten without the `can_drop` asked above ([[LH-530]]).
        mode=mode if overwrote_existing or mode is not CreateMode.OVERWRITE else CreateMode.CREATE,
        properties=shape.properties,
        external_blob_bases=[external_base] if external_base else [],
        data_bases=data_base or None,
        # Where the write's committed files and author are recorded, with the catalog's own credential and never through a vend.
        control=table_claims.control_root(context.settings),
        claims=table_claims.claims_of(context.settings, database),
        holder=table_id,
        transaction_properties=_attempted(run_context.commit_properties(run, author=created_by, operation=operation), planned),
        # The author the reconciler signs a lost announcement of this write for (ADR 0187).
        recorded_author=created_by,
        overwriting=overwriting,
        before_commit=before_commit,
        file_commit=door_commit_filer(context.settings),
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
                committed=written.committed,
            ),
            context=context,
            grants=grants,
            database=database,
            lineage=(emitter, uuids, so),
        )
        # Only a table this request brought into being is announced on the control lane. An ExistOk request that KEPT a
        # pre-existing table created nothing, and an Overwrite of an existing table kept its uuid, grants and protection:
        # it committed a new version of the same dataset (lance_docs transaction.md § Overwrite), so its announcement is
        # the `overwrite_table` lineage event, as `insert?mode=overwrite` and a staged Overwrite at `version/create`
        # announce theirs (ADR 0099, [[LH-415]]).
        if announced and written.committed:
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
    """What a create does once its write answered: the grants of a uuid it did not keep taken back, a kept table's sight
    asked, and the create announced on lineage; its answer."""
    response, segments = written.response, created.segments
    emitter, uuids, so = lineage

    # The table's grants are held by the uuid its location's claim records: the one this create minted, or the kept
    # table's own under ExistOk or an Overwrite (ADR 0173 §2, [[LH-524]]). Only a table this request brought into being
    # was granted, before it was written ([[LH-588]]); one the request found standing holds its own grants and gains
    # none, since granting the caller `owner` on it would seize it (audit: CRITICAL), and the grants written for a uuid
    # it did not keep (a declaration that lost the race to the name) are taken back.
    table_uuid = await run_in_threadpool(table_claims.uuid_at, database, response.location or "", segments)
    await grants.take_back_unless_kept(table_uuid)
    if not written.committed:
        # A table an ExistOk kept is answered by its location and version, which describe hides from a caller who
        # cannot see it: a `creator` of the namespace is told only that the name is taken, as a `Create` is.
        await door_gates.require_sight_of_kept(context, segments=segments, location=response.location or "", database=database)
    # Record provenance authoritatively: the catalog knows the verified principal. The
    # canonical id names the lineage Dataset as the catalog names the table, and the event carries the table's uuid,
    # which its OpenFGA object names (ADR 0173 §8, §10); the
    # run id is derived from the commit (`catalog.core.commit_ids`).
    # Inline-await (NOT BackgroundTasks — no retry, dies with the worker; fastapi anti-pattern) so the event
    # reaches the durable JetStream transport before the response. emit_create is best-effort internally,
    # so it never fails the create; JetStream + the consumer's idempotent MERGE-on-run_id give durability.
    # The per-version column schema (blob/vector-aware) for the WROTE edge (#24). A fresh create writes
    # exactly the request's table, so the payload schema IS the table's schema. Two exceptions take the true
    # schema read back PINNED at the version: ExistOk may have KEPT an existing table (nothing written,
    # response.version = the existing version), and an Overwrite of an existing table wrote the table's
    # provenance fields and metadata over the payload's. The read-back is made for every create, for the
    # commit's own time, the event's `eventTime` ([[LH-497]]). Best-effort either way (failure → []).
    await _announce_the_create_on_lineage(created, emitter=emitter, uuids=uuids, so=so, judge=declared_base_judge(context.settings, database))
    return response


class _Planned(BaseModel):
    """The table a create may bring into being: the uuid it is declared under, and where."""

    model_config = ConfigDict(frozen=True)

    uuid: str
    #: The uuid this request minted, ``None`` where it writes a table an earlier request declared under the name.
    minted: str | None
    location: str
    landed: NameResolves


async def _planned(resolver: Resolver, segments: list[str], *, root: str, so: StorageOptions, converge: idem.Converge | None) -> _Planned | None:
    """The table a create of ``segments`` brings into being where it writes one: under a uuid it mints where the name holds
    nothing, or the declared table's own where an earlier request only declared one (its location holds no committed
    version, as the store keeps it: ``table_objects.holds_a_version``; the backend's describe answers no
    ``is_only_declared`` unless asked to check, measured on pylance 15.0.0); ``None`` where the name holds a written
    table, which a ``Create`` is refused and an ExistOk keeps. Read afresh, after the create's free refusals. Recorded on
    ``converge``, a keyed ``Create``'s claim, with the answer its landing gives.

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
    """``properties`` with the create's attempt, which its ``table_created`` is judged by (``NameResolves.attempt``)."""
    attempt = planned.landed.attempt if planned is not None else None
    return properties if attempt is None else {**properties, run_context.CREATE_ATTEMPT_PROPERTY: attempt}


def _created_announcement(planned: _Planned, *, mode: CreateMode, table_id: str, namespace: str, actor: str | None) -> Announcement:
    """The ``table_created`` control event a create files before it writes, as the relay would send it: at the location the
    table is declared at, version 1."""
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
    """``announcement`` with the version and location the write answered, under the id it was filed with."""
    message = announcement.message
    if not isinstance(message, ControlMessage):
        return announcement
    extra = {**message.event.extra, "version": response.version or 1, "location": response.location}
    return announcement.model_copy(update={"message": ControlMessage(event=message.event.model_copy(update={"extra": extra}))})


async def _declaring_inputs(*, database: Database, resolver: Resolver, declared: Mapping[str, RunInput], table_id: str) -> Callable[[str, str], None] | None:
    """What a create hands its write to declare, as provenance (ADR 0231), each input its run names (``declared``, by the
    uuid the write judge authorized it as), once the table it writes holds its uuid and just before its pending entry is
    filed, from the write's thread; ``None`` when the commit declares no input."""
    if not declared:
        return None
    declaration = provenance.Declaration(database, inputs=await lineage_deps.seen_inputs(resolver, declared))

    def before_commit(table_uuid: str, location: str) -> None:
        declaration.declare_from_thread(provenance.SeenTable(uuid=UUID(table_uuid), name=table_id, location=location))

    return before_commit


def _writer_of_declared(context: AuthzContext, *, segments: list[str], database: Database) -> Callable[[str], None]:
    """What a create asks, from the thread it writes on, before writing the first version of a table an earlier request
    declared under the name (:func:`door_gates.require_writer_of_declared`)."""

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
    """Write the table ``create`` makes: its answer, and whether this request committed the version it answers, which an
    ExistOk that lost the race to the winner's table did not."""
    # A failed write takes back the grants written for it.
    try:
        try:
            written = await run_in_threadpool(create)
        except object_grants.ParentChangedError:
            # Not a race lost to another create of the name: the table an ExistOk would keep is in a namespace this
            # caller was not judged on ([[LH-585]]).
            raise
        except TableAlreadyExistsError, ConcurrentModificationError:
            # AN ExistOk THAT LOST THE RACE KEEPS THE WINNER'S TABLE. Two ExistOk creates in one pod both find no table
            # at the probe, and the backend's put-if-not-exists answers the loser's add as a conflict; ExistOk asks for
            # the table to exist, so the loser answers it as kept, and as kept it writes nothing and keeps no grant. A
            # winner still between its declaration and its first write holds no version yet, and the conflict stands: a
            # retry finds the table written.
            if mode is not CreateMode.EXIST_OK or (winner := await run_in_threadpool(kept)) is None:
                raise
            return creation.CreatedTable(response=winner, committed=False)
    except Exception:
        # A failed write is rolled back with its declaration, and so are its grants; a declaration whose rollback failed
        # stands, and keeps them.
        await grants.take_back_unless_standing(ns)
        raise
    return written


class _Created(BaseModel):
    """What a governed create did: its answer, the table it wrote, the names it announces under and how it landed."""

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
    #: The inputs the run declares, by the uuid the write judge authorized each as.
    declared: dict[str, RunInput]
    overwrote_existing: bool
    #: Whether this request committed the version it answers: not where an ExistOk kept a written table.
    committed: bool


async def _announce_the_create_on_lineage(created: _Created, *, emitter: LineageEmitter, uuids: UuidReader, so: StorageOptions, judge: BaseJudge) -> None:
    """Announce the create on lineage: as a write when it overwrote a table, else as the table's creation, from a read-back
    whose bases ``judge`` judges."""
    response, table, segments, mode, run = created.response, created.table, created.segments, created.mode, created.run
    table_id, namespace, created_by = created.table_id, created.namespace, created.created_by
    overwrote_existing, committed = created.overwrote_existing, created.committed
    readback = await run_in_threadpool(
        versions.read_version_and_schema, str(response.location), so, segments, judge=judge, pin_version=response.version, branch=None
    )
    schema_fields = readback.schema_fields if mode is CreateMode.EXIST_OK or overwrote_existing else versions.payload_schema_fields(table.schema, segments)
    # A table an ExistOk kept was written by no commit of this request, so it is derived from nothing this run read.
    inputs = await input_refs(run_inputs(run, judged=created.declared), uuids=uuids) if committed else None
    # Read through the location the write landed in, so a rename since cannot lend the event another table's uuid.
    table_uuids = await uuids.table(segments, location=response.location)
    if overwrote_existing:
        # Not a creation: the table, its creator and its CREATED edge all predate this request.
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
                source_uri=response.location,  # the real Lance URI → #23 reconcile can read the on-disk file
                schema_fields=schema_fields,
                inputs=inputs,
                run=run,
                # The payload's rows landed at v1 only when this request wrote the table.
                commits_rows=table.num_rows > 0 and committed,
                uuids=table_uuids,
                event_time=readback.committed_at,
                # A response that names no version is read back at none, so no transaction is read: the create is then
                # announced under a fresh run id rather than one derived for v1 (`LineageEmitter._run_id`).
                transaction_uuid=readback.transaction_uuid,
                committed=committed,
            ),
        )
