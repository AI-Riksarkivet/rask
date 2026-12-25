"""The OpenLineage events that announce the catalog's writes, naming the verified caller who made each one.

An event is emitted after its write has committed, so a failure to emit is logged and counted and never fails the
request. Await the emit in the handler: a FastAPI background task dies with the worker before the event is kept anywhere.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final, Protocol, override, runtime_checkable

import lance
from pydantic import BaseModel, ConfigDict, InstanceOf, SkipValidation, ValidationError

from catalog.core.commit_ids import CommitIds, UnkeyedCommitIds, commit_run_id, lifecycle_run_id
from catalog.core.identifiers import warehouse_of
from catalog.core.provenance_commits import Commit, CommitInput
from catalog.core.run_context import RunContext, RunInput
from catalog.core.schema_facet import SchemaFields
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.events.lineage_events import AUTHOR_FACET, LANCE_FACET, DatasetUuids
from lakehouse.events.openlineage import (
    DATASET_EVENT_SCHEMA_URL,
    RUN_EVENT_SCHEMA_URL,
    SYMLINKS_FACET,
    author_facet,
    catalog_facet,
    dataset_lance_facet,
    datasource_facet,
    facet_bag,
    lance_facet,
    lifecycle_facet,
    lifecycle_state,
    parent_run_facet,
    processing_engine_facet,
    schema_facet,
    symlinks_facet,
    table_type_facet,
    version_facet,
    wire,
)
from lakehouse.events.openlineage_models import BaseFacet, DatasetEvent, InputDataset, Job, OutputDataset, RaskLanceFacet, Run, RunEvent, StaticDataset
from lakehouse.events.undelivered import Undelivered
from lakehouse.governed import fga_ids
from lakehouse.governed.signing_key import SigningKeyUnavailableError
from lakehouse.governed.subjects import is_person_subject
from lakehouse.naming import is_safe_project


log = logging.getLogger(__name__)

#: The operation names an event carries in its `rask_lance` facet. Consumers outside this repository match on them.
CREATE_TABLE = "create_table"
INSERT = "insert"
MERGE_INSERT = "merge_insert"
UPDATE = "update"
DELETE = "delete"
DROP_TABLE = "drop_table"
#: The table left the catalog and its data stands.
DEREGISTER_TABLE = "deregister_table"
ADD_COLUMNS = "add_columns"
ALTER_COLUMNS = "alter_columns"
DROP_COLUMNS = "drop_columns"
UPDATE_FIELD_METADATA = "update_field_metadata"
UPDATE_SCHEMA_METADATA = "update_schema_metadata"
CREATE_INDEX = "create_index"
DROP_INDEX = "drop_index"
#: Kept apart from the operations that write rows: a compaction changes none, and a consumer replaying writes skips it.
COMPACT_TABLE = "compact_table"
#: The table's current version went back to an earlier one's contents, as a new version.
RESTORE_TABLE = "restore_table"
#: A create or insert replaced the rows of an existing table, which keeps its history and grants.
OVERWRITE_TABLE = "overwrite_table"
#: A table id was reserved, with no data yet.
DECLARE_TABLE = "declare_table"
#: An existing dataset was attached under a table id.
REGISTER_TABLE = "register_table"
RENAME_TABLE = "rename_table"
#: Operations that change a table's place in the catalog and commit no version. Their event is filed before the change, so
#: one a failure left behind can still be sent.
LIFECYCLE_MARKERS = frozenset({DROP_TABLE, DEREGISTER_TABLE, DECLARE_TABLE, REGISTER_TABLE, RENAME_TABLE})
#: Operations that commit a version and change neither the table's rows nor its columns.
NOT_WRITES: Final = frozenset({CREATE_INDEX, DROP_INDEX, COMPACT_TABLE, UPDATE_FIELD_METADATA, UPDATE_SCHEMA_METADATA})

_PRODUCER = "urn:rask:catalog"


class UuidReader(Protocol):
    """Reads the uuids an event names its table by. Neither method raises."""

    async def table(self, segments: list[str], *, location: str | None = None, uuid: str | None = None) -> DatasetUuids:
        """The table's uuid and its namespace's: of `uuid` when given, else of the table at `location`, else by name."""
        ...

    async def branch_identifier(self, segments: list[str], branch: str) -> str | None:
        """The identifier pylance gave the branch that stands now, or `None`."""
        ...


class InputPin(BaseModel):
    """A table a write derives from, at the version it read, named as the API names tables."""

    segments: list[str]
    version: int
    #: `None` for main. A branch numbers its versions apart from main.
    branch: str | None = None
    #: The uuid the write's door resolved this input to. `None` where no door did, and then the name is resolved when the
    #: event is built.
    uuid: str | None = None


class InputRef(BaseModel):
    """An `InputPin` resolved to the table's canonical id and uuids."""

    model_config = ConfigDict(frozen=True)

    name: str
    version: int
    branch: str | None = None
    uuids: InstanceOf[DatasetUuids] = DatasetUuids()
    #: Tells the branch from an earlier one of the same name, whose version numbers it repeats.
    branch_identifier: str | None = None


async def input_refs(pins: list[InputPin] | None, *, uuids: UuidReader) -> list[InputRef] | None:
    """`pins` resolved to canonical ids and uuids, or `None` when there are none."""
    refs = [
        InputRef(
            name=fga_ids.canonical_object_id(pin.segments),
            version=pin.version,
            branch=pin.branch,
            uuids=await uuids.table(pin.segments, uuid=pin.uuid),
            branch_identifier=await uuids.branch_identifier(pin.segments, pin.branch) if pin.branch is not None else None,
        )
        for pin in pins or []
    ]
    return refs or None


def run_inputs(run: RunContext | None, *, judged: Mapping[str, RunInput] | None) -> list[InputPin] | None:
    """The inputs a run names, as pins.

    `judged` holds, by table uuid, the inputs a door already resolved; `None` where no door did.
    """
    if run is None or not run.inputs:
        return None
    by_name = {tuple(entry.table): table_uuid for table_uuid, entry in (judged or {}).items()}
    return [InputPin(segments=list(entry.table), version=entry.version, branch=entry.branch, uuid=by_name.get(tuple(entry.table))) for entry in run.inputs]


def _input_dataset(ref: InputRef, *, namespace: str) -> InputDataset:
    lance = dataset_lance_facet(_PRODUCER, ref.uuids, ref=ref.branch, branch_identifier=(ref.branch_identifier or None) if ref.branch is not None else None)
    return InputDataset(namespace=namespace, name=ref.name, facets=facet_bag({"version": version_facet(_PRODUCER, ref.version), LANCE_FACET: lance}))


def _is_ddl(operation: str) -> bool:
    """Whether the operation changes the table's definition. An overwrite does not count: it commits rows."""
    state = lifecycle_state(operation)
    return state is not None and state != "OVERWRITE"


def _as_dataset_event(write: _Write, *, event_time: str) -> DatasetEvent:
    """The write as a `DatasetEvent`, which has no run.

    The author and `rask_lance` facets go on the dataset, because a notifier reads whom to tell from them.
    """
    facets = {
        **_output_facets_of(write),
        AUTHOR_FACET: author_facet(_PRODUCER, write.author) if write.author is not None else None,
        LANCE_FACET: _run_lance_of(write, uuids=write.uuids),
    }
    return DatasetEvent(
        event_time=event_time,
        producer=_PRODUCER,
        schema_url=DATASET_EVENT_SCHEMA_URL,
        dataset=StaticDataset(namespace=write.namespace, name=write.table_id, facets=facet_bag(facets)),
    )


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
    """The OpenLineage event of a catalog write, as wire JSON.

    It is a `DatasetEvent` for a change of the table's definition with no rows and no inputs, else a `RunEvent`.

    `table_id` is the canonical id, such as `alpha$bronze$images`, and `namespace` the catalog's dataset namespace
    (`lance-namespace://<host><prefix>`), which the inputs are named under too. `run_id` is this event's own id; the run
    the writer named is `run`, which becomes its parent. `EmitFields` says what the other optional arguments are.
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
    # A `DatasetEvent` has no inputs, and a follower reads writes of rows off runs only.
    if _is_ddl(operation) and not inputs and not commits_rows:
        return wire(_as_dataset_event(write, event_time=event_time))
    output = OutputDataset(
        namespace=namespace,
        name=table_id,
        facets=facet_bag({**_output_facets_of(write), LANCE_FACET: dataset_lance_facet(_PRODUCER, uuids or DatasetUuids())}),
    )
    event = RunEvent(
        event_type="COMPLETE",
        event_time=event_time,
        producer=_PRODUCER,
        schema_url=RUN_EVENT_SCHEMA_URL,
        run=Run(run_id=run_id, facets=facet_bag(_run_facets_of(write))),
        # The table is in the job's name, or one job `insert` would have every table as its output.
        job=Job(namespace=job_namespace, name=f"{operation}.{table_id}"),
        inputs=[_input_dataset(ref, namespace=namespace) for ref in (inputs or [])],
        outputs=[output],
    )
    return wire(event)


class _Write(BaseModel):
    """The arguments of `build_write_event` that both event shapes read."""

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


def _run_lance_of(write: _Write, *, uuids: DatasetUuids | None = None) -> RaskLanceFacet:
    """The `rask_lance` facet of the write.

    `uuids` is given when the facet goes on a dataset. The project is what a notifier finds a project's watchers by. The
    originator is the person a service wrote for, and grants nothing.
    """
    branch, branch_identifier, project, originator = write.branch, write.branch_identifier, write.project, write.originator
    # A main write names no ref, so a consumer tells a branch write by the ref being there. A project that is not
    # path-safe is left out: a corrected one could name another tenant, whose watchers would then be told.
    return lance_facet(
        _PRODUCER,
        operation=write.operation,
        version=write.version,
        ref=branch or None,
        branch_identifier=(branch_identifier or None) if branch else None,
        project=project if project and is_safe_project(project) else None,
        originator=originator if is_person_subject(originator) else None,
        uuids=uuids,
    )


def _run_facets_of(write: _Write) -> dict[str, BaseFacet | None]:
    run, author = write.run, write.author
    return {
        LANCE_FACET: _run_lance_of(write),
        "processing_engine": processing_engine_facet(_PRODUCER, name="lance", version=lance.__version__),
        "parent": parent_run_facet(_PRODUCER, run_id=str(run.run_id), job_namespace=run.job_namespace, job=run.job) if run is not None else None,
        AUTHOR_FACET: author_facet(_PRODUCER, author) if author is not None else None,
    }


def _output_facets_of(write: _Write) -> dict[str, BaseFacet | None]:
    """The facets of the table written, without its `rask_lance` facet."""
    namespace, version, operation, job_namespace = write.namespace, write.version, write.operation, write.job_namespace
    source_uri, schema_fields, catalog_impl, warehouse_uri = write.source_uri, write.schema_fields, write.catalog_impl, write.warehouse_uri
    renamed_from = write.renamed_from
    facets: dict[str, BaseFacet | None] = {}
    if version is not None:
        facets["version"] = version_facet(_PRODUCER, version)
    if source_uri:
        facets["dataSource"] = datasource_facet(_PRODUCER, source_uri)
        # An engine that reads the table by its location names it so; the symlink joins that engine's events to this table's.
        facets[SYMLINKS_FACET] = symlinks_facet(_PRODUCER, location=source_uri)
    facets["lifecycleStateChange"] = lifecycle_facet(_PRODUCER, operation, renamed_from=(namespace, renamed_from) if renamed_from is not None else None)
    if schema_fields:
        facets["schema"] = schema_facet(_PRODUCER, schema_fields)
    facets["catalog"] = catalog_facet(_PRODUCER, impl=catalog_impl, name=job_namespace, warehouse_uri=warehouse_uri)
    facets["datasetType"] = table_type_facet(_PRODUCER)
    return facets


#: Reads the project that owns the warehouse with this id. Never derive it from the id: `acme-bronze` may belong to project
#: `acme` or to project `acme-bronze`, and a wrong guess tells another tenant's watchers.
type ProjectResolver = Callable[[str], Awaitable[str | None]]


class WarehouseOwner(BaseModel):
    """The project that owns a warehouse, once read; `None` for the estate's own warehouse, which no project owns."""

    model_config = ConfigDict(frozen=True)

    project: str | None


class EmitFields(BaseModel):
    """What an emit may carry beside its required arguments. A wrapping emitter passes it on whole, so none is lost."""

    model_config = ConfigDict(frozen=True)

    #: When the commit was made; the time of the emit when unknown.
    event_time: str | None = None
    #: The table's storage location.
    source_uri: str | None = None
    schema_fields: SchemaFields | None = None
    #: The tables the write derives from.
    inputs: list[InstanceOf[InputRef]] | None = None
    #: The run the writer named.
    run: InstanceOf[RunContext] | None = None
    #: The person a service made this write for, when `author` is the service.
    originator: str | None = None
    #: The branch written; `None` for main, never `"main"`.
    branch: str | None = None
    #: Tells the branch from an earlier one of the same name, whose version numbers it repeats.
    branch_identifier: str | None = None
    #: Whether the commit added rows, which a create may.
    commits_rows: bool = False
    #: The uuid of the commit's Lance transaction, which the run id is derived from; `None` when it was not read.
    transaction_uuid: str | None = None
    uuids: InstanceOf[DatasetUuids] | None = None
    #: The canonical id a rename moved the table from.
    renamed_from: str | None = None
    #: Whether this request committed the version. When it did not, as in an ExistOk create of a table that stands, no
    #: provenance is recorded.
    committed: bool = True
    #: Who owns the table's warehouse; `None` has the emitter read it.
    owner: WarehouseOwner | None = None


NO_FIELDS: Final = EmitFields()


def provenance_commit(*, table_id: str, author: str | None, version: int | None, operation: str, fields: EmitFields) -> Commit | None:
    """The provenance record of an announced write.

    An input whose table has no uuid is left out.

    Returns:
        `None` when the write has no version or no table uuid, or this request did not commit the version.
    """
    table_uuid = fields.uuids.table_uuid if fields.uuids is not None else None
    if version is None or not table_uuid or not fields.committed:
        return None
    run = fields.run
    inputs = [
        CommitInput(uuid=uuid.UUID(ref.uuids.table_uuid), name=ref.name, version=ref.version, branch=ref.branch)
        for ref in fields.inputs or []
        if ref.uuids.table_uuid is not None
    ]
    return Commit(
        table_uuid=uuid.UUID(table_uuid),
        name=table_id,
        location=fields.source_uri,
        ref=fields.branch,
        incarnation=fields.branch_identifier,
        version=version,
        operation=operation,
        author=author,
        run_id=run.run_id if run is not None else None,
        job_namespace=run.job_namespace if run is not None else None,
        job=run.job if run is not None else None,
        committed_at=datetime.fromisoformat(fields.event_time) if fields.event_time else datetime.now(UTC),
        inputs=inputs,
    )


class UnsignedMarkerError(Exception):
    """An event with no author was asked to be sealed by a catalog that signs its events.

    It cannot be stored and sent later either, because only a stored event that is signed is ever sent.
    """


@runtime_checkable
class LineageEmitter(Protocol):
    """Announces the catalog's writes. The `emit_*` methods never raise for an event they could not send."""

    async def project_for(self, warehouse_id: str) -> str | None:
        """The project that owns the warehouse, or `None` when it cannot be read."""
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
        """The event `emit_write` would send, signed and in its envelope; `None` when emitting is off.

        Raises:
            UnsignedMarkerError: The catalog signs its events and this one names no author.
            SigningKeyUnavailableError: The catalog signs its events and does not hold its key.
            CanonError: The event has no canonical form to sign.
        """
        ...


class OriginatorBoundEmitter(BaseModel):
    """The app's emitter for one request. It adds the person a service writes for, and the owner of a warehouse the request read.

    An `originator` in the call's own fields wins. Never set it on the inner emitter: every request shares that one, so
    the event of another caller would name this person.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    inner: SkipValidation[LineageEmitter]
    originator: str | None
    #: The owner of a warehouse the request has read, or `None` for one it has not.
    owner_read: Callable[[str], WarehouseOwner | None] | None = None

    def _bind(self, fields: EmitFields, *, namespace: str) -> EmitFields:
        owner = self.owner_read(warehouse_of(namespace)) if fields.owner is None and self.owner_read is not None else fields.owner
        return fields.model_copy(update={"originator": fields.originator or self.originator, "owner": owner})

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
        await self.inner.emit_create(table_id=table_id, namespace=namespace, author=author, version=version, fields=self._bind(fields, namespace=namespace))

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
        await self.inner.emit_write(
            table_id=table_id, namespace=namespace, author=author, version=version, operation=operation, fields=self._bind(fields, namespace=namespace)
        )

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
            table_id=table_id, namespace=namespace, author=author, version=version, operation=operation, fields=self._bind(fields, namespace=namespace)
        )


class NoopEmitter(LineageEmitter):
    """The emitter of a catalog with lineage events turned off."""

    @override
    async def project_for(self, warehouse_id: str) -> str | None:
        return None

    @override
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

    @override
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

    @override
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


class BaseLineageEmitter:
    """Builds the events. A subclass sends one in `_send`, which must not raise, and signs and wraps one in `_sealed`."""

    _job_namespace: str
    #: The namespace every dataset of this catalog is named under. It has no default, which another catalog would share.
    _dataset_namespace: str
    _project_resolver: ProjectResolver | None = None
    #: What the event's `catalog` facet says of this catalog. Empty leaves the facet out.
    _catalog_impl: str = ""
    _warehouse_uri: str = ""
    #: Holds the key run ids are derived under; `None` derives them under the empty key.
    _commit_ids: CommitIds | None = None
    #: Counts the events that were not sent.
    _undelivered: Undelivered

    async def project_for(self, warehouse_id: str) -> str | None:
        """The project that owns the warehouse. A failed read is logged and answers `None`: then only the author is told."""
        if self._project_resolver is None or not warehouse_id:
            return None
        try:
            return await self._project_resolver(warehouse_id)
        except Exception as exc:  # noqa: BLE001 — the write has committed and must be answered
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
            # `catalog.api.signing_gate` refuses writes while the key is missing, so it was lost during this one. The commit
            # reconcile announces the write once the key is back.
            self._undelivered.withheld("derive")
            log.warning("lineage_emit_withheld_underived", extra={"operation": operation, "table": table_id, "error": str(exc)})
            return
        except ValidationError as exc:
            self._undelivered.withheld("unbuilt")
            log.error("lineage_emit_unbuilt", extra={"operation": operation, "table": table_id, "error": str(exc)[:300]}, exc_info=exc)
            return
        commit = provenance_commit(table_id=table_id, author=author, version=version, operation=operation, fields=fields)
        await self._send(event, operation=operation, table_id=table_id, commit=commit)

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
        return self._sealed(await self._built(table_id=table_id, namespace=namespace, author=author, version=version, operation=operation, fields=fields))

    async def _built(
        self,
        *,
        table_id: str,
        namespace: str,
        author: str | None,
        version: int | None,
        operation: str,
        fields: EmitFields,
    ) -> dict[str, Any]:
        """The OpenLineage event of a write, unsigned.

        Raises:
            SigningKeyUnavailableError: Its run id is derived under a key the catalog does not hold.
        """
        project = fields.owner.project if fields.owner is not None else await self.project_for(warehouse_of(namespace))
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
        """The event's run id.

        It is derived from the commit, or for a lifecycle marker from the time its door filed it, so an event sent twice
        names one run. Any other event gets a fresh id.

        Raises:
            SigningKeyUnavailableError: The catalog does not hold the key it derives ids under.
        """
        uuids = fields.uuids
        table_uuid = uuids.table_uuid if uuids is not None else None
        event_time = fields.event_time
        if version is None and table_uuid and event_time and operation in LIFECYCLE_MARKERS:
            return lifecycle_run_id((self._commit_ids or UnkeyedCommitIds()).key(), table_uuid=table_uuid, operation=operation, announced_at=event_time)
        if version is None or not table_uuid or not fields.transaction_uuid:
            # Without its transaction a version cannot be told from another commit that held its number, so no id is derived.
            # If the commit reconcile announces it again, that event has another run id (docs/COMMIT-EVENTS.md § Run ids
            # across releases).
            if version is not None and table_uuid:
                log.warning("run_id_not_derived", extra={"table_uuid": table_uuid, "version": version, "branch": fields.branch})
            return str(uuid.uuid7())
        key = (self._commit_ids or UnkeyedCommitIds()).key()
        return commit_run_id(
            key,
            table_uuid=table_uuid,
            branch=fields.branch,
            branch_identifier=fields.branch_identifier,
            version=version,
            transaction_uuid=fields.transaction_uuid,
        )

    async def _send(self, event: dict[str, Any], *, operation: str, table_id: str, commit: Commit | None) -> None:  # pragma: no cover — abstract
        raise NotImplementedError

    def _sealed(self, event: dict[str, Any]) -> CloudEvent:  # pragma: no cover — abstract
        raise NotImplementedError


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
    transaction_uuid: str | None = None,
) -> None:
    """Announce a committed write to the table `segments` names. `EmitFields` says what each optional argument is.

    `known` holds the table's uuids when the door resolved them before it acted. Pass it for a write that ends the table,
    or whose table may have been replaced since. Without it `uuids` reads them, by `source_uri` when that is given,
    because the name may belong to another table by now.
    """
    written = WrittenCommit(
        segments=segments,
        author=author,
        version=version,
        operation=operation,
        known=known,
        branch=branch,
        branch_identifier=branch_identifier,
        schema_fields=schema_fields,
        source_uri=source_uri,
        inputs=inputs,
        run=run,
        commits_rows=commits_rows,
        event_time=event_time,
        transaction_uuid=transaction_uuid,
    )
    call = await _write_call(written, uuids=uuids)
    await emitter.emit_write(table_id=call.table_id, namespace=call.namespace, author=author, version=version, operation=operation, fields=call.fields)


class WrittenCommit(BaseModel):
    """A committed write to announce, with the arguments of `emit_write_event`."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    segments: list[str]
    author: str | None
    version: int | None
    operation: str
    known: InstanceOf[DatasetUuids] | None = None
    branch: str | None = None
    branch_identifier: str | None = None
    schema_fields: SchemaFields | None = None
    source_uri: str | None = None
    inputs: list[InputPin] | None = None
    run: InstanceOf[RunContext] | None = None
    commits_rows: bool = False
    event_time: str | None = None
    transaction_uuid: str | None = None


class _WriteCall(BaseModel):
    model_config = ConfigDict(frozen=True)

    table_id: str
    namespace: str
    fields: EmitFields


async def _write_call(written: WrittenCommit, *, uuids: UuidReader) -> _WriteCall:
    """The emitter's arguments for `written`."""
    refs = await input_refs(written.inputs, uuids=uuids)
    segments = written.segments
    table_uuids = written.known if written.known is not None else await uuids.table(segments, location=written.source_uri)
    return _WriteCall(
        table_id=fga_ids.canonical_object_id(segments),
        namespace=fga_ids.parent_namespace_id(segments) or "",
        fields=EmitFields(
            source_uri=written.source_uri,
            schema_fields=written.schema_fields,
            inputs=refs,
            run=written.run,
            branch=written.branch,
            branch_identifier=written.branch_identifier,
            commits_rows=written.commits_rows,
            uuids=table_uuids,
            event_time=written.event_time,
            transaction_uuid=written.transaction_uuid,
        ),
    )


class SealedWrite(BaseModel):
    """A write's signed event, and its provenance record under that event's id (`None` as in `provenance_commit`)."""

    model_config = ConfigDict(frozen=True)

    envelope: InstanceOf[CloudEvent]
    commit: Commit | None = None


async def seal_write_event(emitter: LineageEmitter, written: WrittenCommit, *, uuids: UuidReader) -> SealedWrite | None:
    """The event `emit_write_event` would send for `written`, not sent; `None` when emitting is off.

    Raises:
        UnsignedMarkerError: The catalog signs its events and this one names no author.
        SigningKeyUnavailableError: The catalog signs its events and does not hold its key.
        CanonError: The event has no canonical form to sign.
    """
    call = await _write_call(written, uuids=uuids)
    envelope = await emitter.seal_write(
        table_id=call.table_id, namespace=call.namespace, author=written.author, version=written.version, operation=written.operation, fields=call.fields
    )
    if envelope is None:
        return None
    commit = provenance_commit(table_id=call.table_id, author=written.author, version=written.version, operation=written.operation, fields=call.fields)
    return SealedWrite(envelope=envelope, commit=commit.model_copy(update={"event_id": envelope.id}) if commit is not None else None)
