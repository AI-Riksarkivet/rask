"""Best-effort OpenLineage emission from the catalog to the lineage service.

The catalog is the only component that knows the *verified* principal on every write, so it is
the authoritative source of "who created/changed a table". On a table create it emits an
OpenLineage ``RunEvent`` (output = the table, ``author`` = the token sub, plus a ``lance`` run
facet naming the operation + version) on the bus, where the lineage service takes it.

Emission is **inline-awaited + best-effort**: the write endpoints ``await`` it (NOT a FastAPI
BackgroundTasks fire-and-forget — that dies with the worker + can't reach the durable transport before
the response) but it swallows every error, so the lineage service being down/slow can never block or
fail a catalog write. There is one transport, :class:`BusEmitter`: it publishes on the bus, NATS JetStream, over this
process's own connection (``lakehouse.events.bus``), so the catalog hands no caller's credential to another service. One bounded
attempt whose acknowledgement means the stream holds the event. The lineage service pulls it from its own durable
consumer on its own connection, and a delivery it cannot record within its lane's attempts is parked: kept in the
provenance namespace's ``refusals`` table, ERROR-logged and counted, for the estate admin to replay
(``lineage.api.ingest_lane``, docs/RESILIENCE.md). With ``LANCE_LINEAGE_OUTBOX_URI`` set the event is staged in the
object-store outbox (``lakehouse.events.outbox``) before the publish, which narrows the loss window
to commit→stage; the catalog's commit reconcile announces a version whose event a crash in that window lost,
from the version log (``catalog.api.commit_reconcile``, [[LH-497]]).

A versioned announcement's run id is derived from its commit (:mod:`catalog.core.commit_ids`), and its ``eventTime`` is
the commit's own time, so the original and a re-announcement of one commit are one event.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Final, Protocol, runtime_checkable

import lance
from pydantic import BaseModel, ConfigDict, InstanceOf, SkipValidation

from catalog.core.commit_ids import CommitIds, UnkeyedCommitIds, commit_run_id, lifecycle_run_id
from catalog.core.identifiers import warehouse_of
from catalog.core.run_context import RunContext
from catalog.core.schema_facet import SchemaFields
from lakehouse.events import outbox, outbox_metrics
from lakehouse.events.bus import Bus
from lakehouse.events.cloud_events import CloudEvent, lineage_envelope
from lakehouse.events.lineage_events import AUTHOR_FACET, LANCE_FACET, DatasetUuids, with_dataset_uuids
from lakehouse.events.openlineage import (
    BRANCH_IDENTIFIER,
    DATASET_EVENT_SCHEMA_URL,
    DATASOURCE_FACET_SCHEMA_URL,
    RUN_EVENT_SCHEMA_URL,
    SYMLINKS_FACET,
    VERSION_FACET_SCHEMA_URL,
    JobRef,
    ParentRunFacet,
    RunRef,
    author_facet,
    catalog_facet,
    lance_facet,
    lifecycle_facet,
    lifecycle_state,
    processing_engine_facet,
    schema_facet,
    symlinks_facet,
    table_type_facet,
)
from lakehouse.events.signing import CanonError, SigningKey, attach_signature, author_of
from lakehouse.events.undelivered import Undelivered
from lakehouse.governed import fga_ids
from lakehouse.governed.signing_key import SigningKeyHolder, SigningKeyUnavailableError
from lakehouse.governed.subjects import is_person_subject
from lakehouse.naming import is_safe_project
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

#: What `catalog.lineage_emit.failed` says it counts, which an operator reads to judge what a rising count lost.
_UNDELIVERED_DESCRIPTION = (
    "Catalog lineage emits that did not reach the bus, by `reason`: `publish` (the bus refused or did not answer), "
    "`unsigned` (the catalog had no signing key, or the event no canonical form) or `derive` (its run id could not be "
    "derived while the catalog's key was away), and by `staged`: whether the lineage outbox holds the event for lineage's "
    "relay. A write's announcement no outbox holds reaches lineage only when the commit reconcile announces that version "
    "from the table's log; one the outbox holds waits for the relay."
)


#: Operation markers carried in the OpenLineage ``rask_lance`` run facet. Lineage's ingest authorizer reads them to
#: pick the relation a write needs and to admit a drop (``lineage.api.fga_deps``), and a notifier renders them, so the
#: producers and those readers share these contract strings.
CREATE_TABLE = "create_table"
INSERT = "insert"
MERGE_INSERT = "merge_insert"
UPDATE = "update"
DELETE = "delete"
#: A table drop — recorded as a versionless run on the dataset (it has no version after the drop). The feed
#: keeps it as a historical provenance record, as a forwarded graph backend keeps the dropped dataset (Marquez
#: does); the operation names it a drop so a reader can tell it was deleted, not just last-written.
DROP_TABLE = "drop_table"
#: A table deregister — detaches the table from the catalog WITHOUT deleting its data. Recorded as a
#: versionless run (asymmetric with drop, which deletes) so the detach has a provenance marker instead of
#: leaving the dataset looking like a still-live, never-touched table.
DEREGISTER_TABLE = "deregister_table"
#: Schema-evolution ops. Each bumps the Lance version; add/alter/drop change the column set, so their event
#: carries the NEW per-version schema facet, and a reader of the feed or a forwarded graph backend follows the
#: evolution instead of freezing at create-time. ``update_field_metadata`` / ``update_schema_metadata`` bump the
#: version without changing columns but still record a versioned write for provenance completeness.
ADD_COLUMNS = "add_columns"
ALTER_COLUMNS = "alter_columns"
DROP_COLUMNS = "drop_columns"
UPDATE_FIELD_METADATA = "update_field_metadata"
UPDATE_SCHEMA_METADATA = "update_schema_metadata"
#: Index lifecycle. Building/dropping an index bumps the Lance version (new manifest) without touching data
#: or schema; recorded so provenance shows when a scalar/vector index was (re)built or removed.
CREATE_INDEX = "create_index"
DROP_INDEX = "drop_index"
#: A compaction landed: fragments were merged and the table got a new version. Recorded for the same
#: reason the index ops are — the version moved and an operator asking "what touched this table at
#: 03:00?" must get an answer — but kept DISTINCT from the data ops on purpose. A compaction changes
#: no row, so folding it into ``insert``/``update`` would put a content change in the feed where none
#: happened, and a consumer replaying the writes would see phantom writes on every maintenance pass.
COMPACT_TABLE = "compact_table"
#: Restore moves the table's current version to a prior one — a real version-state change, recorded as a
#: versioned write at the new (restored) version.
RESTORE_TABLE = "restore_table"
#: A create or an insert in Overwrite mode that replaced an EXISTING table's contents ([[LH-242]]): a new
#: version of the same table, its history and grants intact. Distinct from ``create_table`` because no table
#: came into being, and from ``insert`` because the rows before it are gone from the tip; it carries the standard ``OVERWRITE`` lifecycle state.
OVERWRITE_TABLE = "overwrite_table"
#: Declare reserves a table id with no data yet (versionless); register attaches an existing storage
#: location. Both are "the table came into existence in this catalog" events, like ``create_table``.
DECLARE_TABLE = "declare_table"
REGISTER_TABLE = "register_table"
#: A table moved to a new name, its uuid, data and grants kept: one DatasetEvent on the new name, whose standard
#: ``lifecycleStateChange`` is ``RENAME`` with the old name as ``previousIdentifier`` ([[LH-554]]).
RENAME_TABLE = "rename_table"
#: A table coming into the catalog or leaving it: versionless markers whose door files them before its act, so the relay
#: can send one a failure left ([[LH-576]]).
LIFECYCLE_MARKERS = frozenset({DROP_TABLE, DEREGISTER_TABLE, DECLARE_TABLE, REGISTER_TABLE, RENAME_TABLE})

#: OpenLineage ``producer`` URI — identifies the software that emitted the event (spec-required,
#: and what a Marquez-style consumer records as the event source).
_PRODUCER = "https://github.com/AI-Riksarkivet/rask/tree/main/services/catalog/src/catalog/core/lineage_emit.py"

#: OpenLineage standard ``DatasetVersionDatasetFacet`` schema URL. The output dataset carries this
#: facet so the lineage service records the Lance version on every edge the write asserts
#: (``lineage.services.provenance.edges_of`` reads ``outputs[].facets.version.datasetVersion``) — without it
#: the edge is versionless (the custom ``rask_lance`` run facet is not read for version).
_VERSION_FACET_SCHEMA = VERSION_FACET_SCHEMA_URL

#: OpenLineage standard ``DatasourceDatasetFacet`` schema URL. The output dataset carries this facet with
#: the **physical storage URI**, the standard field a graph backend the feed is forwarded to records as where
#: the dataset lives.
_DATASOURCE_FACET_SCHEMA = DATASOURCE_FACET_SCHEMA_URL


class UuidReader(Protocol):
    """Reads a table's uuid and its namespace's for an event (``catalog.api.dependencies.ObjectUuids``): ``uuid`` when the
    door resolved the table, else the claim at ``location``, else the table its name names now. Never raises."""

    async def table(self, segments: list[str], *, location: str | None = None, uuid: str | None = None) -> DatasetUuids: ...

    async def branch_identifier(self, segments: list[str], branch: str) -> str | None:
        """The incarnation of the table's ``branch`` now (``tables.versions.branch_identifier``), or ``None``. Never raises."""
        ...


class InputPin(BaseModel):
    """A source dataset an emitted write derives from, with the EXACT version it consumed.

    The API-surface shape (catalog ``segments``, as any ``{id}`` route uses); ``emit_write_event`` resolves
    it to the canonical lineage/FGA id. A pinned ``version`` becomes a ``DatasetVersionDatasetFacet`` on the
    input edge — the reproducibility handshake a derived write (a pipeline's merge_insert from ``source@N``)
    needs so its provenance names the precise input version, not just the dataset.
    """

    segments: list[str]
    version: int
    #: The branch the version is on, ``None`` for main: a branch numbers its versions apart from main.
    branch: str | None = None


class InputRef(BaseModel):
    """A resolved input edge for the wire builder: the table's canonical id, pinned version, its branch and its uuids.

    Named in the event's own dataset namespace, the catalog's: an input the catalog names is one of its tables."""

    model_config = ConfigDict(frozen=True)

    name: str
    version: int
    branch: str | None = None
    uuids: InstanceOf[DatasetUuids] = DatasetUuids()
    #: The incarnation of ``branch`` when the event was built ([[LH-413]]): a branch deleted and created again under the
    #: name restarts its numbering, so ``(table, branch, version)`` names two commits without it.
    branch_identifier: str | None = None


async def input_refs(pins: list[InputPin] | None, *, uuids: UuidReader) -> list[InputRef] | None:
    """``pins`` resolved to the canonical ids FGA keys on and the uuids the edge list keys on, so an edge names the real table."""
    refs = [
        InputRef(
            name=fga_ids.canonical_object_id(pin.segments),
            version=pin.version,
            branch=pin.branch,
            uuids=await uuids.table(pin.segments),
            branch_identifier=await uuids.branch_identifier(pin.segments, pin.branch) if pin.branch is not None else None,
        )
        for pin in pins or []
    ]
    return refs or None


def run_inputs(run: RunContext | None) -> list[InputPin] | None:
    """The inputs a run names, as the pins a write's event derives from."""
    if run is None or not run.inputs:
        return None
    return [InputPin(segments=list(entry.table), version=entry.version, branch=entry.branch) for entry in run.inputs]


def _input_dataset(ref: InputRef, *, namespace: str) -> dict[str, Any]:
    """An OpenLineage INPUT dataset under the catalog's dataset ``namespace``, carrying the standard
    ``DatasetVersionDatasetFacet`` of the version it read, and rask's ``rask_lance`` facet naming the branch that version
    is on."""
    facets: dict[str, Any] = {"version": {"_producer": _PRODUCER, "_schemaURL": _VERSION_FACET_SCHEMA, "datasetVersion": str(ref.version)}}
    if ref.branch is not None:
        identifier = {BRANCH_IDENTIFIER: ref.branch_identifier} if ref.branch_identifier is not None else {}
        facets[LANCE_FACET] = lance_facet(_PRODUCER, ref=ref.branch, **identifier)
    dataset: dict[str, Any] = {"namespace": namespace, "name": ref.name, "facets": facets}
    return with_dataset_uuids(dataset, ref.uuids, producer=_PRODUCER)


def _is_ddl(operation: str) -> bool:
    """Whether this operation CHANGED THE TABLE'S DEFINITION rather than its rows.

    Read off `_LIFECYCLE_BY_OPERATION` rather than restated: that map already answers "is this DDL" for
    the standard lifecycle facet, and a second list is a second place for a new operation to be
    forgotten — it would keep emitting a run, and the phantom it mints is invisible until someone
    counts the feed's runs.

    ``OVERWRITE`` is not DDL here: an overwrite committed rows at a version, and only a run's output names
    the version a write made (``docs/COMMIT-EVENTS.md``). A create that committed rows is the same case, but
    the operation alone cannot say so: :func:`build_write_event` reads ``commits_rows`` for it.
    """
    state = lifecycle_state(operation)
    return state is not None and state != "OVERWRITE"


def _as_dataset_event(*, output: dict[str, Any], run_facets: dict[str, Any], event_time: str) -> dict[str, Any]:
    """The same write, shaped as the spec's ``DatasetEvent``: no run, no job, no event type.

    THE RUN FACETS MOVE ONTO THE DATASET, they are not dropped. `author` and `lance` are rask's OWN
    custom facets rather than spec-typed run facets, and two readers depend on them: the ingest
    authorizer takes `rask_author.sub` (and refuses the standard `ownership` facet, so there is nowhere else
    for it to go) and `rask_lance.operation` (the relation the change needs, and whether it is a drop), and
    a notifier takes `rask_author.sub`, `rask_lance.project`, `rask_lance.originator` and `rask_lance.operation`. Leaving them on
    a run that no longer exists would silently unauthor every DDL change and silence the person it
    belongs to.

    `processingEngine` DOES NOT MOVE, and the omission is the spec rather than an oversight:
    `ProcessingEngineRunFacet` is typed for a run, and this event has none. Nothing is lost that a
    reader can act on — the `catalog` facet already names who governs this table, and for a DDL change
    the engine is always the catalog committing in-process.
    """
    facets = dict(output.get("facets") or {})
    for name in (AUTHOR_FACET, LANCE_FACET):
        if name in run_facets:
            facets[name] = run_facets[name]
    # The dataset's own `rask_lance` facet names the table's uuids (ADR 0173 §10); the run's joins it rather than replacing it.
    if LANCE_FACET in run_facets and isinstance(own := (output.get("facets") or {}).get(LANCE_FACET), dict):
        facets[LANCE_FACET] = {**own, **run_facets[LANCE_FACET]}
    return {
        "eventTime": event_time,
        "producer": _PRODUCER,
        "schemaURL": DATASET_EVENT_SCHEMA_URL,
        "dataset": {"namespace": output["namespace"], "name": output["name"], "facets": facets},
    }


def build_write_event(
    *,
    table_id: str,
    namespace: str,
    author: str | None,
    version: int | None,
    operation: str,
    run_id: str,
    event_time: str,
    job_namespace: str,
    source_uri: str | None = None,
    schema_fields: SchemaFields | None = None,
    inputs: list[InputRef] | None = None,
    run: RunContext | None = None,
    project: str | None = None,
    originator: str | None = None,
    branch: str | None = None,
    branch_identifier: str | None = None,
    commits_rows: bool = False,
    catalog_impl: str = "",
    warehouse_uri: str = "",
    uuids: DatasetUuids | None = None,
    renamed_from: str | None = None,
) -> dict[str, Any]:
    """Build the OpenLineage ``RunEvent`` (wire JSON) for any catalog write to a table.

    ``table_id`` is the catalog's canonical id (e.g. ``alpha$bronze$images``), the lineage ``Dataset`` name a caller of
    the doors reads, under ``namespace``, the catalog's dataset namespace (``lance-namespace://<host><prefix>``,
    :data:`lakehouse.naming.CATALOG_DATASET_SCHEME`, [[LH-553]]), which every input is named under too; the table's
    identity across a rename is the uuid ``uuids`` carries in the output's ``rask_lance`` facet, which its OpenFGA object
    (``table:<uuid>``) names (ADR 0173 §8, §10). ``operation`` is the catalog op (``create_table`` / ``insert`` /
    ``merge_insert`` / ``update`` / ``delete``). ``version`` is the Lance version the write produced; when it is ``None``
    (e.g. an insert whose response carries no version) the standard version facet is omitted so the
    event records the run without asserting a version. ``run_id`` / ``event_time`` are injected
    so the builder is pure and deterministically testable.

    ``inputs`` names the tables this write is DERIVED FROM, each at the version it read. Default ``None`` → no input
    edge, the normal case for a fresh write.

    ``run`` is the run the writer named (:mod:`catalog.core.run_context`): the standard ``parent`` run facet, so a graph
    backend files this commit's run under the writer's ([[LH-554]]). ``run_id`` is this event's own id, the catalog's.

    ``renamed_from`` is the canonical id a rename moved the table from, the lifecycle facet's ``previousIdentifier``
    under the same dataset ``namespace``.

    ``commits_rows`` says the commit added rows ([[LH-492]]): a table's first version can, through the catalog's
    ``create`` door or a stock client's ``version/create``. Such a create is announced as a run whose output names
    the version and whose author is the caller, as an Overwrite is, because only a run's output carries a write.

    ``uuids`` are the table's and its namespace's (ADR 0173 §10): the output's ``rask_lance`` facet carries them beside its
    name, as each input's carries its own, so lineage keys the table by what a rename keeps.
    """
    write = _Write(
        table_id=table_id,
        namespace=namespace,
        author=author,
        version=version,
        operation=operation,
        job_namespace=job_namespace,
        source_uri=source_uri,
        schema_fields=schema_fields,
        run=run,
        project=project,
        originator=originator,
        branch=branch,
        branch_identifier=branch_identifier,
        catalog_impl=catalog_impl,
        warehouse_uri=warehouse_uri,
        uuids=uuids,
        renamed_from=renamed_from,
    )
    run_facets = _run_facets_of(write)
    output = _output_dataset_of(write)
    # A DDL change that DERIVED the table from another one keeps its run, and the spec is why: a
    # `DatasetEvent` has only `dataset` — no `inputs` — and the edge list builds every edge from a run's
    # inputs (`lineage.services.provenance.edges_of`), so moving it would sever the edge its run declared.
    # A definition change that committed rows keeps its run for the same reason an Overwrite
    # does: those rows are a write at this version, and a follower acting on writes reads them off a run.
    if _is_ddl(operation) and not inputs and not commits_rows:
        return _as_dataset_event(output=output, run_facets=run_facets, event_time=event_time)
    return {
        "eventType": "COMPLETE",
        "eventTime": event_time,
        "producer": _PRODUCER,
        "schemaURL": RUN_EVENT_SCHEMA_URL,
        "run": {"runId": run_id, "facets": run_facets},
        # Job identity is per-TABLE (``<operation>.<table_id>``), not the bare op — else every table's
        # writes lump into one job (``insert``) whose output set spans every table, in the feed and in a
        # forwarded graph backend. Per-table keeps a job's output set scoped to the one table it wrote.
        "job": {"namespace": job_namespace, "name": f"{operation}.{table_id}"},
        "inputs": [_input_dataset(ref, namespace=namespace) for ref in (inputs or [])],
        "outputs": [output],
    }


class _Write(BaseModel):
    """A catalog write as its event describes it: the arguments of :func:`build_write_event` both builders read."""

    model_config = ConfigDict(frozen=True)

    table_id: str
    namespace: str
    author: str | None
    version: int | None
    operation: str
    job_namespace: str
    source_uri: str | None
    schema_fields: SchemaFields | None
    run: RunContext | None
    project: str | None
    originator: str | None
    branch: str | None
    branch_identifier: str | None
    catalog_impl: str
    warehouse_uri: str
    uuids: DatasetUuids | None
    renamed_from: str | None


def _run_facets_of(write: _Write) -> dict[str, Any]:
    """The run facets of a catalog write's event: the ``rask_lance`` facet, the engine, the parent run and the author."""
    operation, version, branch, branch_identifier = write.operation, write.version, write.branch, write.branch_identifier
    project, originator, run, author = write.project, write.originator, write.run, write.author
    lance_fields: dict[str, Any] = {"operation": operation}
    if version is not None:
        lance_fields["version"] = version
    # THE REF THE WRITE LANDED ON, because the version alone does not identify a snapshot. A branch is a
    # whole parallel dataset under `tree/<name>/` with its OWN version sequence
    # (`core/namespace.py::open_resolved_dataset`), so one number names two different states. Measured on the
    # installed pylance: main at v2, a branch write gives branch v3, a later main write gives main v3 —
    # same dataset, same number, different contents. The edge list records the ref beside the version
    # (`out_branch`), so `(table, ref, version)` names one commit.
    #
    # ABSENT for main rather than the literal "main": every historical write carries no ref, so a literal
    # would make them all look like a different one, and a consumer asking "was this a branch write?" by
    # testing presence would get yes for everything.
    if branch:
        lance_fields["ref"] = branch
        # WHICH INCARNATION of that ref. A deleted and recreated branch restarts its numbering, so
        # `(table, ref, N)` names two different commits; pylance 12 records a fresh `branch_identifier`
        # UUID for each create, and it differs across a delete-and-recreate in the same second while
        # `parentVersion` and `createAt` are identical (measured on 12.0.0). Main has no identifier.
        if branch_identifier:
            lance_fields[BRANCH_IDENTIFIER] = branch_identifier
    # THE TENANT, and it is WATCH targeting's only key. A notifier reads
    # `run.facets.rask_lance.project` and its fan-out skips the
    # watcher loop ENTIRELY when it is absent — so while this facet carried only operation/version,
    # every catalog-authored event in the estate reached zero watchers. Not a broken watch: a
    # producer that never named the tenant the watch is keyed on.
    #
    # GUARDED, and OMITTED rather than sanitized when it fails. `is_safe_project` is the check, because
    # a value outside the path-safe shape must never become a lineage-name qualifier. Omitting is the
    # safe direction — a project-less run reaches its author and no watchers, whereas a coerced one
    # could reach the WRONG tenant's watchers, which is a disclosure rather than a miss.
    if project and is_safe_project(project):
        lance_fields["project"] = project
    # `enforce_author` overwrites `author` with the authenticating service's sub, so a service-made
    # write can only name its human here. Targeting only — it authorizes nothing.
    if is_person_subject(originator):
        lance_fields["originator"] = originator
    run_facets: dict[str, Any] = {LANCE_FACET: lance_facet(_PRODUCER, **lance_fields)}
    # WHICH ENGINE WROTE THIS, in the field a non-rask consumer reads. The catalog commits through
    # pylance in-process while a user's pipeline writes through whatever engine it runs, so "what produced
    # this table" has more than one answer and, without this facet, no way for a forwarded graph backend
    # to tell them apart. Stamped
    # beside `lance` rather than inside it: `rask_lance.operation` is rask's own vocabulary and opaque to
    # anyone else, and the engine is exactly the part that is not rask-specific.
    run_facets["processing_engine"] = processing_engine_facet(_PRODUCER, name="lance", version=lance.__version__)
    if run is not None:
        parent = ParentRunFacet(producer=_PRODUCER, run=RunRef(run_id=str(run.run_id)), job=JobRef(namespace=run.job_namespace, name=run.job))
        run_facets["parent"] = parent.model_dump(by_alias=True, exclude_none=True)
    if author is not None:
        run_facets[AUTHOR_FACET] = author_facet(_PRODUCER, author)
    return run_facets


def _output_dataset_of(write: _Write) -> dict[str, Any]:
    """The output dataset of a catalog write's event: the table under its canonical id, its facets and its uuids."""
    table_id, namespace, version, operation, job_namespace = write.table_id, write.namespace, write.version, write.operation, write.job_namespace
    source_uri, schema_fields, catalog_impl, warehouse_uri = write.source_uri, write.schema_fields, write.catalog_impl, write.warehouse_uri
    uuids, renamed_from = write.uuids, write.renamed_from
    output: dict[str, Any] = {"namespace": namespace, "name": table_id}
    facets: dict[str, Any] = {}
    if version is not None:
        # Standard version facet → the edges this write asserts carry the Lance version (#20).
        facets["version"] = {
            "_producer": _PRODUCER,
            "_schemaURL": _VERSION_FACET_SCHEMA,
            "datasetVersion": str(version),
        }
    if source_uri:
        # Standard dataSource facet → the physical Lance URI, where a graph backend records the dataset lives.
        facets["dataSource"] = {
            "_producer": _PRODUCER,
            "_schemaURL": _DATASOURCE_FACET_SCHEMA,
            "name": source_uri,
            "uri": source_uri,
        }
        # The same location as the IDENTIFIER an engine reading the table by it names (`s3://<bucket>` and the key), so a
        # graph backend joins that engine's events to this table's ([[LH-553]]; Marquez keys a dataset by every symlink it
        # was first seen under, `DatasetSymlinkDao`, 0.51.1). Absent where the door names no location: a drop or a
        # deregister ends the table, and its location's symlink was laid by the event that made it.
        facets[SYMLINKS_FACET] = symlinks_facet(_PRODUCER, location=source_uri)
    # WHAT THIS DID TO THE DATASET, in the spec's own six-value vocabulary. `rask_lance.operation` already
    # carries rask's more specific name and stays — this is the half a standard consumer can read, and
    # without it a create, a drop and an alter are one event with a different opaque string. Empty for
    # a DATA operation, deliberately: see `lifecycle_facet`.
    if lifecycle := lifecycle_facet(_PRODUCER, operation, renamed_from=(namespace, renamed_from) if renamed_from is not None else None):
        facets["lifecycleStateChange"] = lifecycle
    if schema_fields:
        # Standard schema facet → the per-version column schema (blob/vector-aware) (#24), so a
        # catalog-written table carries its real columns in the feed and in a forwarded graph backend.
        # Built by the SHARED lakehouse.events.openlineage helper — one spec version across all emitters.
        facets["schema"] = schema_facet(_PRODUCER, schema_fields)
    # WHICH CATALOG GOVERNS THIS, so two estates writing `bronze$events` are not one dataset in a shared
    # graph backend. `job_namespace` is reused as the catalog's NAME rather than taking a second parameter:
    # it is already this catalog's identity on every event it emits, and a separate value could drift
    # into the facet and the job disagreeing about who is speaking.
    if catalog := catalog_facet(_PRODUCER, impl=catalog_impl, name=job_namespace, warehouse_uri=warehouse_uri):
        facets["catalog"] = catalog
    # WHAT KIND of thing this is. Unconditionally TABLE: this builder serves CATALOG writes, and the
    # catalog writes governed Lance tables and nothing else — an external source reaches the feed as
    # an INPUT ref, never as something this event wrote.
    facets["datasetType"] = table_type_facet(_PRODUCER)
    if facets:
        output["facets"] = facets
    output = with_dataset_uuids(output, uuids or DatasetUuids(), producer=_PRODUCER)
    return output


#: How the emitter learns which TENANT a write belongs to, given the warehouse the table's name begins with ([[LH-593]]).
#:
#: A callable rather than a registry import, for the reason every other seam in this estate is one: the
#: builder stays pure and testable, and a deployment with no warehouse registry supplies nothing rather
#: than a stub that lies. Wired once in `main.py`, as one read of the warehouse's record.
#:
#: IT CANNOT BE A STRING RULE. A warehouse id is chosen by its project's admin and `CONTROL_ID_PATTERN` allows `-` inside
#: it, so `acme-bronze` may be project `acme`'s warehouse or project `acme-bronze`'s, and guessing wrong notifies the wrong
#: tenant's watchers. The warehouse's record is the only sound answer.
type ProjectResolver = Callable[[str], Awaitable[str | None]]


class EmitFields(BaseModel):
    """The OPTIONAL metadata every emit accepts, declared ONCE (CAT-CORE-07).

    All eight emitter methods (the Protocol's two, and ``OriginatorBoundEmitter``'s, ``NoopEmitter``'s and
    ``_BaseLineageEmitter``'s pairs) take this one model as ``fields`` rather than restating its members, because a copy
    that misses a keyword does not fail to type: it silently DROPS the field. ``originator`` names the person a service
    wrote FOR, so dropping it puts the row in the wrong inbox. A forwarding layer hands the model on whole.

    The REQUIRED arguments (``table_id``, ``namespace``, ``author``, ``version``, and ``operation`` on
    the write side) stay explicit: they differ between ``emit_create`` and ``emit_write``, and a
    required member of an all-optional bundle would be an optional one.

    The tenant is no field here: the emitter resolves it from the warehouse the table's name begins with in ``emit_write``,
    so an event names the project the warehouse's record names and no other.
    """

    model_config = ConfigDict(frozen=True)

    #: When the commit was made (``tables.versions.CommitReadback.committed_at``), the event's ``eventTime``; now when unknown.
    event_time: str | None = None
    #: The physical Lance URI → the standard ``dataSource`` facet.
    source_uri: str | None = None
    #: The per-version column schema → the standard ``schema`` facet (#24).
    schema_fields: SchemaFields | None = None
    #: The version-pinned source dataset(s) this write DERIVES FROM.
    inputs: list[InstanceOf[InputRef]] | None = None
    #: The run the writer named, the event's standard ``parent`` run.
    run: InstanceOf[RunContext] | None = None
    #: The person a SERVICE made this write for, when ``author`` is the service.
    originator: str | None = None
    #: The Lance REF the write committed to (``None`` = main). Absent for main rather than the literal
    #: "main": every historical write carries none, so a literal would make them all read as a different
    #: ref, and a consumer testing PRESENCE would answer "was this a branch write?" with yes for every one.
    branch: str | None = None
    #: The incarnation of ``branch`` the write committed to (pylance's ``branch_identifier``): a recreated
    #: branch restarts its version numbering, so the ref and version alone name two commits.
    branch_identifier: str | None = None
    #: Whether the commit added rows, which makes a create a write (:func:`build_write_event`).
    commits_rows: bool = False
    #: The table's and its namespace's uuids (ADR 0173 §10), which the output names beside its name.
    uuids: InstanceOf[DatasetUuids] | None = None
    #: The canonical id a rename moved the table from, the lifecycle facet's ``previousIdentifier``.
    renamed_from: str | None = None


#: An emit that carries none of the optional metadata.
NO_FIELDS: Final = EmitFields()


class UnsignedMarkerError(Exception):
    """An event the catalog would publish unsigned while it signs (one naming no author), asked to be sealed for a row of
    events owed: the relay publishes only a row it can verify as the catalog's own, so such an event is sent as it always
    was, after its change, and never filed."""


@runtime_checkable
class LineageEmitter(Protocol):
    """Emits catalog write events to the lineage service (best-effort)."""

    async def project_for(self, warehouse_id: str) -> str | None:
        """The tenant owning warehouse ``warehouse_id``, or ``None`` when it cannot be resolved."""
        ...

    async def emit_create(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int,
        fields: EmitFields = NO_FIELDS,
    ) -> None: ...

    async def emit_write(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int | None,
        operation: str,
        fields: EmitFields = NO_FIELDS,
    ) -> None: ...

    async def seal_write(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int | None,
        operation: str,
        fields: EmitFields = NO_FIELDS,
    ) -> CloudEvent | None:
        """The event :meth:`emit_write` would publish, signed and enveloped as the bus carries it and published nowhere;
        ``None`` where it goes unannounced. What a door files before its change (`catalog.api.announcing`).

        Raises:
            UnsignedMarkerError: The catalog signs and would leave the event unsigned (it names no author).
            SigningKeyUnavailableError: The catalog signs and does not hold its key.
            CanonError: The event has no canonical form.
        """
        ...


class OriginatorBoundEmitter(BaseModel):
    """One request's ORIGINATOR claim bound to the app-scoped emitter.

    `enforce_author` overwrites `author` with the authenticating service's sub, so a write a service
    makes FOR a person can only name that person through `rask_lance.originator`. Every layer below already
    carried the field; nothing above could set it, which made the capability unreachable from any door.

    A wrapper rather than a field on the emitter, because the two have different lifetimes: the emitter
    is built ONCE in the lifespan and shared by every concurrent request, so a claim stored on it would
    ride onto a different caller's event — a row in the wrong person's inbox, which is worse than the
    silence. Frozen so that is not merely a convention. The transport stays shared; only the
    binding is per-request.

    An explicitly passed `originator` still wins: a producer that resolved a better answer than the
    header is not overruled by the door.
    """

    # `arbitrary_types_allowed` for `inner`: the emitter is a live collaborator, shared as the very object the app holds.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    inner: SkipValidation[LineageEmitter]
    originator: str | None

    def _bind(self, fields: EmitFields) -> EmitFields:
        """This request's ORIGINATOR claim, applied only where the producer supplied none.

        An explicitly passed ``originator`` still wins: a producer that resolved a better answer than
        the header is not overruled by the door.
        """
        return fields.model_copy(update={"originator": fields.originator or self.originator})

    async def project_for(self, warehouse_id: str) -> str | None:
        return await self.inner.project_for(warehouse_id)

    async def emit_create(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int,
        fields: EmitFields = NO_FIELDS,
    ) -> None:
        await self.inner.emit_create(table_id=table_id, namespace=namespace, author=author, version=version, fields=self._bind(fields))

    async def emit_write(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int | None,
        operation: str,
        fields: EmitFields = NO_FIELDS,
    ) -> None:
        await self.inner.emit_write(table_id=table_id, namespace=namespace, author=author, version=version, operation=operation, fields=self._bind(fields))

    async def seal_write(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int | None,
        operation: str,
        fields: EmitFields = NO_FIELDS,
    ) -> CloudEvent | None:
        return await self.inner.seal_write(
            table_id=table_id, namespace=namespace, author=author, version=version, operation=operation, fields=self._bind(fields)
        )


class NoopEmitter:
    """The emitter used when lineage emission is disabled — does nothing."""

    async def project_for(self, warehouse_id: str) -> str | None:
        return None

    async def emit_create(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int,
        fields: EmitFields = NO_FIELDS,
    ) -> None:
        return None

    async def emit_write(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int | None,
        operation: str,
        fields: EmitFields = NO_FIELDS,
    ) -> None:
        return None

    async def seal_write(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int | None,
        operation: str,
        fields: EmitFields = NO_FIELDS,
    ) -> CloudEvent | None:
        return None


class _BaseLineageEmitter:
    """Shared emit logic; subclasses implement only the transport (``_send``).

    ``emit_create`` is ``emit_write`` with ``operation=create_table``; ``emit_write`` builds the standard
    OpenLineage RunEvent (identical for every transport) and hands it to ``_send``. Both transports are
    best-effort — ``_send`` swallows failures so a lineage outage never breaks a catalog write."""

    _job_namespace: str
    #: The namespace every dataset this catalog names is under: its endpoint (:data:`lakehouse.naming.CATALOG_DATASET_SCHEME`,
    #: [[LH-553]]), required of every transport so no wiring falls back to a name another estate holds too.
    _dataset_namespace: str
    #: Set by `make_emitter`; absent in the hand-constructed emitters the tests build, which is why it
    #: carries a class-level default rather than being required in every `__init__`.
    _project_resolver: ProjectResolver | None = None
    #: The catalog's self-description for the standard `catalog` facet ([[LIN-002]]), set the same way
    #: and for the same reason. Empty renders NO facet rather than a blank one, which is what keeps an
    #: emitter built without them honest instead of claiming an unnamed catalog.
    _catalog_impl: str = ""
    _warehouse_uri: str = ""
    #: The key every versioned announcement's run id is derived under (`catalog.core.commit_ids`). Set by `make_emitter`;
    #: an emitter built without one derives under the empty key, as a stack with no secret store does.
    _commit_ids: CommitIds | None = None
    #: Whether a write of an operation under this parent namespace goes unannounced: a row write in the namespace the
    #: catalog keeps for provenance (`catalog.services.provenance_namespace`), whose rows ARE the announcements lineage
    #: recorded, so announcing their own commits would record them again, without end. Set by `make_emitter`.
    _unannounced: Callable[[str, str], bool] | None = None
    #: What this emitter counts of the events it did not get onto the bus.
    _undelivered: Undelivered

    async def project_for(self, warehouse_id: str) -> str | None:
        """Resolve the tenant, swallowing failure. BEST-EFFORT LIKE THE EMIT ITSELF: this runs on a
        committed write, and a registry blip must cost the watchers their notification, never the
        caller their request. `None` emits the event to its author alone.

        A failure is logged at WARNING with its cause: the event goes out naming no `rask_lance.project`, which reaches
        none of the project's watchers, and coverage is decided here at the producer, where nothing downstream can
        tell the miss from a warehouse that has no tenant."""
        if self._project_resolver is None or not warehouse_id:
            return None
        try:
            return await self._project_resolver(warehouse_id)
        except Exception as exc:  # noqa: BLE001 — the committed write is answered whatever the registry says
            log.warning("lineage_project_unresolved", extra={"warehouse": warehouse_id, "error": str(exc)[:300]})
            return None

    async def emit_create(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int,
        fields: EmitFields = NO_FIELDS,
    ) -> None:
        # The whole optional bundle rides through verbatim: a create can DERIVE FROM a version-pinned
        # source (a client's publish, a job's first write) and carry producer run facets, the
        # same metadata merge_insert accepts, and the bundle is named rather than restated so no field is dropped here.
        await self.emit_write(table_id=table_id, namespace=namespace, author=author, version=version, operation=CREATE_TABLE, fields=fields)

    async def emit_write(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int | None,
        operation: str,
        fields: EmitFields = NO_FIELDS,
    ) -> None:
        try:
            event = await self._built(table_id=table_id, namespace=namespace, author=author, version=version, operation=operation, fields=fields)
        except SigningKeyUnavailableError as exc:
            # The gate (`catalog.api.signing_gate`) refuses the write before its commit while the key is missing, so only a
            # key lost between the gate and here reaches this; the reconciler announces the commit once the key is back.
            self._undelivered.withheld("derive")
            log.warning("lineage_emit_withheld_underived", extra={"operation": operation, "table": table_id, "error": str(exc)})
            return
        if event is not None:
            await self._send(event, operation=operation, table_id=table_id)

    async def seal_write(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int | None,
        operation: str,
        fields: EmitFields = NO_FIELDS,
    ) -> CloudEvent | None:
        event = await self._built(table_id=table_id, namespace=namespace, author=author, version=version, operation=operation, fields=fields)
        return None if event is None else self._sealed(event)

    async def _built(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int | None,
        operation: str,
        fields: EmitFields,
    ) -> dict[str, Any] | None:
        """The OpenLineage event of a write, unsigned; ``None`` where it goes unannounced.

        Raises:
            SigningKeyUnavailableError: Its run id is derived under a key the catalog does not hold.
        """
        # HERE, the one place every catalog emit passes through, so no door can announce a provenance row.
        if self._unannounced is not None and self._unannounced(namespace, operation):
            return None
        # THE EVENT'S TENANT, resolved once, here, for the same reason: a tenant owns a warehouse, so the key is the
        # warehouse the table's name begins with however deep the table lies ([[LH-573]], [[LH-593]]). Best-effort: this
        # runs on a committed write, so an unresolvable tenant costs a notification, not a request.
        project = await self.project_for(warehouse_of(namespace))
        return build_write_event(
            table_id=table_id,
            namespace=self._dataset_namespace,
            author=author,
            version=version,
            operation=operation,
            run_id=self._run_id(version, operation, fields),
            event_time=fields.event_time or datetime.now(UTC).isoformat(),
            job_namespace=self._job_namespace,
            source_uri=fields.source_uri,
            schema_fields=fields.schema_fields,
            inputs=fields.inputs,
            run=fields.run,
            project=project,
            originator=fields.originator,
            branch=fields.branch,
            branch_identifier=fields.branch_identifier,
            commits_rows=fields.commits_rows,
            uuids=fields.uuids,
            renamed_from=fields.renamed_from,
            catalog_impl=self._catalog_impl,
            warehouse_uri=self._warehouse_uri,
        )

    def _run_id(self, version: int | None, operation: str, fields: EmitFields) -> str:
        """The event's run id, for a version of a table the catalog minted a uuid for: derived from the commit, so every
        announcement of one commit is one run ([[LH-497]]). A table's lifecycle marker
        (a drop, a declare) whose door fixed its time when it filed the announcement is derived from that time, so the
        door's announcement and the relay's are one run ([[LH-576]]). A fresh id for any other versionless event.

        Raises:
            SigningKeyUnavailableError: The catalog reads its key from the store and does not hold it.
        """
        uuids = fields.uuids
        table_uuid = uuids.table_uuid if uuids is not None else None
        event_time = fields.event_time
        if version is None and table_uuid and event_time and operation in LIFECYCLE_MARKERS:
            return lifecycle_run_id((self._commit_ids or UnkeyedCommitIds()).key(), table_uuid=table_uuid, operation=operation, announced_at=event_time)
        if version is None or not table_uuid:
            # Time-ordered (UUIDv7), as the OpenLineage client mints a run id.
            return str(uuid.uuid7())
        key = (self._commit_ids or UnkeyedCommitIds()).key()
        return commit_run_id(key, table_uuid=table_uuid, branch=fields.branch, branch_identifier=fields.branch_identifier, version=version)

    async def _send(self, event: dict[str, Any], *, operation: str, table_id: str) -> None:  # pragma: no cover — abstract
        raise NotImplementedError

    def _sealed(self, event: dict[str, Any]) -> CloudEvent:  # pragma: no cover — abstract
        raise NotImplementedError


class BusEmitter(_BaseLineageEmitter):
    """Publishes OpenLineage events on the bus, NATS JetStream, over this process's own connection.

    One bounded publish per event (`lakehouse.events.bus.publish_event`): the stream's acknowledgement is the delivery, and
    an event it did not acknowledge stays in the outbox for lineage's relay. Each event rides
    the envelope derived from it (`lakehouse.events.cloud_events.lineage_envelope`), with the publish's trace context. The topic
    is versioned (``lineage.events.v1``). The bus says which of its users published
    an event and not which person the producer wrote it for, so the ``author`` stamped inside is a claim until the
    event is signed. A catalog holding a signing key signs each authored event as itself (:meth:`_signed`), and
    where signing is enforced the subscriber admits an event only when that signature verifies against the keys
    the catalog publishes (the anti-forgery ``enforce_author`` guard is only for the open HTTP endpoint).
    """

    def __init__(
        self,
        bus: Bus,
        topic: str,
        *,
        job_namespace: str,
        dataset_namespace: str,
        timeout_seconds: float,
        outbox_uri: str = "",
        storage_options: Callable[[], StorageOptions] | None = None,
        signing: SigningKeyHolder[SigningKey] | None = None,
    ) -> None:
        self._bus = bus
        self._topic = topic
        self._job_namespace = job_namespace
        self._dataset_namespace = dataset_namespace
        self._timeout_seconds = timeout_seconds
        self._outbox_uri = outbox_uri
        outbox_metrics.create_series("lineage")
        self._undelivered = Undelivered("catalog", "lineage", description=_UNDELIVERED_DESCRIPTION, withheld=("unsigned", "derive"))
        #: Read at every stage, never held: the key pair in it rotates while the catalog runs ([[XC-082]]).
        self._storage_options = storage_options
        #: THIS CATALOG'S OWN SIGNING KEY ([[LH-064]]). None is a catalog with no store to sign from, which emits
        #: unsigned as it always did. A holder without a key emits nothing at all, never an unsigned event.
        self._signing = signing

    def _signed(self, event: dict[str, Any]) -> dict[str, Any]:
        """The event as it goes on the wire: signed by this catalog, or unchanged when it does not sign.

        THE AUTHOR DECIDES THE SHAPE. A catalog event is authored by the signed-in PERSON, and this
        service holds no credential of theirs — so it signs as ITSELF and DECLARES the subject it is
        acting for. That is an attestation ("the catalog authenticated this person and says so"), not
        a claim that the person signed; only their own credential could make the second. A RunEvent and a
        DatasetEvent are signed alike: the author rides the dataset's facets on the second shape.

        AN UNAUTHORED EVENT IS LEFT UNSIGNED, and this is the leg that would be easy to get backwards: a verifier
        refuses a signer that is not its event's author, so a signature on an event with none could never verify.
        The catalog stamps no author when it authenticated nobody, and that estate does not enforce signatures.
        The key is asked for first, so a signer without one emits nothing, whatever the event.

        Raises:
            SigningKeyUnavailableError: this catalog signs and has no key.
            CanonError: the event has no canonical form.
        """
        if self._signing is None:
            return event
        key = self._signing.key()
        author = author_of(event)
        if author is None:
            return event
        on_behalf_of = None if author == self._signing.identity else author
        return attach_signature(event, key=key, identity=self._signing.identity, on_behalf_of=on_behalf_of)

    def _sealed(self, event: dict[str, Any]) -> CloudEvent:
        """``event`` signed and in the envelope the bus carries it in, raising what :meth:`_signed` raises.

        Raises:
            UnsignedMarkerError: This catalog signs and the event names no author, so :meth:`_signed` leaves it unsigned:
                a row holding it could never prove it the catalog's, so it is not sealed for one.
        """
        if self._signing is not None and author_of(event) is None:
            raise UnsignedMarkerError("the catalog signs, and an event naming no author goes out unsigned, so it is not sealed for a row")
        return lineage_envelope(self._signed(event))

    async def _send(self, event: dict[str, Any], *, operation: str, table_id: str) -> None:
        try:
            # SIGNED INSIDE THE TRY, like everything else about an emit: this runs AFTER the Lance write committed, so a
            # signature that cannot be made is a lost announcement, counted and logged, and never a failed request.
            event = self._signed(event)
            # STAGED, then published, then dropped on ack (#4). The emit is inline-awaited and
            # best-effort AFTER the Lance write commits, so an unstaged event is lost to a crash between the
            # write and the publish until the commit reconcile finds the version the feed lacks ([[LH-497]]); a
            # user's pipeline reads this announcement off lineage's `GET /events` to start its next hop, so
            # staging keeps that wait to a crash between the commit and the stage.
            #
            # Degrades to exactly the previous plain publish when `outbox_uri` is empty, which is the
            # default — so this is inert until a deployment sets LANCE_LINEAGE_OUTBOX_URI. Bounded by
            # the same timeout, so a bus that does not answer still cannot pin the request path.
            await outbox.publish_with_outbox(
                self._bus,
                lineage_envelope(event),
                outbox_uri=self._outbox_uri,
                storage_options=self._storage_options() if self._storage_options is not None else StorageOptions(),
                topic=self._topic,
                timeout_seconds=self._timeout_seconds,
                lane="lineage",
            )
        except (SigningKeyUnavailableError, CanonError) as exc:
            self._undelivered.withheld("unsigned")
            log.warning("lineage_emit_withheld_unsigned", extra={"operation": operation, "table": table_id, "error": str(exc)})
        except Exception as exc:
            staged = outbox.left_staged(exc)
            self._undelivered.unpublished(staged=staged)
            log.warning("lineage_publish_failed", extra={"operation": operation, "table": table_id, "error": str(exc), "staged": staged}, exc_info=exc)


def make_emitter(
    *,
    enabled: bool,
    bus: Bus | None,
    topic: str,
    job_namespace: str,
    dataset_namespace: str,
    timeout_seconds: float = 5.0,
    project_resolver: ProjectResolver | None = None,
    outbox_uri: str = "",
    storage_options: Callable[[], StorageOptions] | None = None,
    catalog_impl: str = "",
    warehouse_uri: str = "",
    signing: SigningKeyHolder[SigningKey] | None = None,
    unannounced: Callable[[str, str], bool] | None = None,
    commit_ids: CommitIds | None = None,
) -> LineageEmitter:
    """The catalog's lineage emitter: the bus emitter over this process's own connection, or the no-op when emission is
    off or the process is named no bus.

    ``unannounced`` answers, for a write's parent namespace and operation, whether it goes unannounced (the provenance
    namespace's own rows). ``commit_ids`` holds the key a versioned announcement's run id is derived under.
    ``dataset_namespace`` is the catalog's endpoint, every dataset's namespace ([[LH-553]])."""
    if not enabled or bus is None:
        return NoopEmitter()
    emitter = BusEmitter(
        bus,
        topic,
        job_namespace=job_namespace,
        dataset_namespace=dataset_namespace,
        timeout_seconds=timeout_seconds,
        outbox_uri=outbox_uri,
        storage_options=storage_options,
        # The bus says which of its users published an event, never which person it was written for: the signature is
        # what names that person to lineage.
        signing=signing,
    )
    emitter._project_resolver = project_resolver
    emitter._catalog_impl = catalog_impl
    emitter._warehouse_uri = warehouse_uri
    emitter._unannounced = unannounced
    emitter._commit_ids = commit_ids
    return emitter


async def emit_write_event(
    emitter: LineageEmitter,
    segments: list[str],
    *,
    author: str | None,
    version: int | None,
    operation: str,
    uuids: UuidReader,
    known: DatasetUuids | None = None,
    branch: str | None = None,
    branch_identifier: str | None = None,
    schema_fields: SchemaFields | None = None,
    source_uri: str | None = None,
    inputs: list[InputPin] | None = None,
    run: RunContext | None = None,
    commits_rows: bool = False,
    event_time: str | None = None,
) -> None:
    """Publish a best-effort lineage event for a catalog mutation, awaited INLINE in the handler.

    Awaited (not queued via FastAPI ``BackgroundTasks``) so the event reaches the durable JetStream
    transport BEFORE the response returns — ``BackgroundTasks`` have no retry and die with the worker
    (fastapi anti-pattern). ``emit_write`` is best-effort (it swallows a publish failure), so awaiting it
    never fails the catalog write; JetStream message-durability + the feed's insert-only merge on its key
    give at-least-once delivery that lands one row. ``version=None`` records the run without a version.
    ``source_uri`` attaches the standard dataSource facet (the physical storage URI) — passed by ops that
    (re)attach a location, e.g. ``register``/``declare``.
    ``inputs`` names the source dataset(s) this write is DERIVED FROM, each optionally version-pinned (a pipeline's write
    passes the inputs its run names); ``run`` is that run, the event's ``parent``.
    ``commits_rows`` says the commit added rows, which makes a create a write (:func:`build_write_event`).
    ``event_time`` is when the commit was made, the event's ``eventTime``; a versioned event's run id is derived from
    the commit (:mod:`catalog.core.commit_ids`).
    Names come from ``fga_ids.canonical_object_id``, so the lineage Dataset is named as the catalog names the table.

    ``uuids`` reads the table's uuid and its namespace's, which the event names beside the names (ADR 0173 §10), and each
    input's. A door whose act ends the table read them before acting and passes them as ``known``. Otherwise the claim at
    ``source_uri``, the location the door acted on, names the table, so a rename landing since cannot lend the event
    another table's uuid; a door that names no location reads the claim of the table its name names now.
    """
    refs = await input_refs(inputs, uuids=uuids)
    table_uuids = known if known is not None else await uuids.table(segments, location=source_uri)
    await emitter.emit_write(
        table_id=fga_ids.canonical_object_id(segments),
        namespace=fga_ids.parent_namespace_id(segments) or "",
        author=author,
        version=version,
        operation=operation,
        fields=EmitFields(
            source_uri=source_uri,
            schema_fields=schema_fields,
            inputs=refs,
            run=run,
            branch=branch,
            branch_identifier=branch_identifier,
            commits_rows=commits_rows,
            uuids=table_uuids,
            event_time=event_time,
        ),
    )
