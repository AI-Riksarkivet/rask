"""The facets every lakehouse lineage emitter builds its events from, and the one way an event becomes the JSON it signs.

Every event and facet is a model of `lakehouse.events.openlineage_models`, which `scripts/openlineage_models.sh`
generates from the OpenLineage 2-0-2 core, the standard facets at the versions their ``_schemaURL`` names, and rask's
own facets (`spec/lakehouse-events.json`), so a builder that names a member the spec does not, or leaves out one it
requires, fails where it builds rather than reaching a reader. The schemas are copies (`spec/openlineage/`), and the
models are generated with each format read as an annotation, so a time, a URI or a uuid stays the text its producer
wrote: the bytes a signature covers are the producer's.

``openlineage-python`` stays a dev-only dependency, which the lakehouse image's import gate refuses
(``.docker/import-gate.py --absent openlineage``). Its facet classes are what each ``_schemaURL`` below is asserted equal
to (``tests/unit/test_openlineage_spec_conformance.py``), so a facet version the client moves reddens there.

What a READER of the events needs (rask's own facet keys and schemas, the uuids a dataset carries, an event's identity)
is `lakehouse.events.lineage_events`, which the lakehouse's readers share; the builders here are its emitters' and build on it.
A client reads the same events by their published contract (`docs/COMMIT-EVENTS.md`), importing neither.
"""

import logging
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Final

from pydantic import BaseModel

from lakehouse.events.lineage_events import AUTHOR_FACET_SCHEMA_URL, LANCE_FACET_SCHEMA_URL, DatasetUuids
from lakehouse.events.openlineage_models import (
    BaseFacet,
    CatalogDatasetFacet,
    DatasetTypeDatasetFacet,
    DatasetVersionDatasetFacet,
    DatasourceDatasetFacet,
    ErrorMessageRunFacet,
    LifecycleStateChangeDatasetFacet,
    LifecycleStateChangeDatasetFacetPreviousIdentifier,
    ParentRunFacet,
    ParentRunFacetJob,
    ParentRunFacetRun,
    ProcessingEngineRunFacet,
    RaskAuthorFacet,
    RaskLanceFacet,
    SchemaDatasetFacet,
    SymlinksDatasetFacet,
    SymlinksDatasetFacetIdentifier,
)
from lakehouse.naming import CATALOG_DATASET_SCHEME, is_catalog_dataset_namespace, location_identifier


log = logging.getLogger(__name__)

#: The top-level ``schemaURL`` every OpenLineage ``RunEvent`` must carry (spec: ``RunEvent.schemaURL``).
RUN_EVENT_SCHEMA_URL = "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent"

#: Standard ``SchemaDatasetFacet`` schema URL — the produced dataset's columns (name + a concise,
#: blob/vector-aware type via ``catalog.core.schema_facet.facet_fields``). Shared here so every emitter (catalog,
#: maintenance) stamps the SAME spec version; a per-emitter copy would silently drift when one bumps it.
SCHEMA_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-2-0/SchemaDatasetFacet.json#/$defs/SchemaDatasetFacet"

#: Standard ``DatasetVersionDatasetFacet`` schema URL — the Lance version stamped on inputs/outputs (the
#: version each lineage edge records, training pins). Single-homed for the same no-drift reason.
VERSION_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-0-1/DatasetVersionDatasetFacet.json#/$defs/DatasetVersionDatasetFacet"

#: Standard ``DatasourceDatasetFacet`` schema URL — the physical storage URI on outputs (where a graph backend
#: the lineage feed is forwarded to records the dataset lives).
DATASOURCE_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-0-1/DatasourceDatasetFacet.json#/$defs/DatasourceDatasetFacet"

#: Standard ``ErrorMessageRunFacet`` schema URL — the FAIL emitters' error payload (maintenance).
ERROR_MESSAGE_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-0-1/ErrorMessageRunFacet.json#/$defs/ErrorMessageRunFacet"

#: Fixed namespace for lance-ns name-based run ids (``uuid5`` of the project URL under ``NAMESPACE_URL``
#: — a constant, so the derivation is documented but not recomputed per call).
_RUN_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://github.com/Borg93/lance-ns")


def run_id_for(seed: str) -> str:
    """A spec-valid UUID ``runId`` that is STABLE for ``seed`` (e.g. ``"<operation>-<token>"``).

    OpenLineage requires ``runId`` to be a UUID (Marquez rejects anything else), but the catalog's
    announcements and maintenance's per-dataset FAIL run need DETERMINISTIC ids so an at-least-once redelivery
    lands on the same feed key instead of duplicating the run. ``uuid5`` gives both: the same seed always
    yields the same UUID. Keep the human-readable seed as a run facet / job name for correlation —
    never as the ``runId`` itself.
    """
    return str(uuid.uuid5(_RUN_ID_NAMESPACE, seed))


def wire(model: BaseModel) -> dict[str, Any]:
    """``model`` as the JSON object an event is signed over and the bus carries: each member under its wire name, and a
    member the builder left out absent rather than ``null``."""
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


def facet_bag(facets: Mapping[str, BaseFacet | None]) -> dict[str, dict[str, Any]]:
    """A run's or a dataset's facets, by key, as the JSON an event model holds them in; a facet that is ``None`` is left out.

    Each facet is built as its own model and handed on as its JSON, because the spec types a bag's members only as a
    run or a dataset facet, which every member here extends with the members its own schema names.
    """
    return {key: wire(facet) for key, facet in facets.items() if facet is not None}


def lance_facet(
    producer: str,
    *,
    operation: str | None = None,
    version: int | None = None,
    ref: str | None = None,
    branch_identifier: str | None = None,
    project: str | None = None,
    originator: str | None = None,
    uuids: DatasetUuids | None = None,
) -> RaskLanceFacet:
    """A ``rask_lance`` facet (`lakehouse.events.lineage_events.LANCE_FACET`) carrying what its producer knows, with the
    ``_producer`` and the ``_schemaURL`` every facet needs."""
    return RaskLanceFacet(
        producer=producer,
        schema_url=LANCE_FACET_SCHEMA_URL,
        operation=operation,
        version=version,
        ref=ref,
        branch_identifier=branch_identifier,
        project=project,
        originator=originator,
        table_uuid=uuids.table_uuid if uuids is not None and uuids.table_uuid else None,
        namespace_uuid=uuids.namespace_uuid if uuids is not None and uuids.namespace_uuid else None,
    )


def dataset_lance_facet(producer: str, uuids: DatasetUuids, *, ref: str | None = None, branch_identifier: str | None = None) -> RaskLanceFacet | None:
    """The ``rask_lance`` facet a dataset carries: the ref it was read on, its incarnation, and the uuids of its table and
    namespace; ``None`` where it would name none of them (`lakehouse.events.lineage_events.with_dataset_uuids`)."""
    facet = lance_facet(producer, ref=ref, branch_identifier=branch_identifier, uuids=uuids)
    return facet if wire(facet).keys() - {"_producer", "_schemaURL"} else None


def author_facet(producer: str, subject: str) -> RaskAuthorFacet:
    """The ``rask_author`` facet (`lakehouse.events.lineage_events.AUTHOR_FACET`) naming ``subject``, a principal key, as both
    its ``sub`` and its ``name``."""
    return RaskAuthorFacet(producer=producer, schema_url=AUTHOR_FACET_SCHEMA_URL, name=subject, sub=subject)


def version_facet(producer: str, version: int) -> DatasetVersionDatasetFacet:
    """The standard ``version`` facet naming the Lance version a dataset was read or written at."""
    return DatasetVersionDatasetFacet(producer=producer, schema_url=VERSION_FACET_SCHEMA_URL, dataset_version=str(version))


def datasource_facet(producer: str, uri: str) -> DatasourceDatasetFacet:
    """The standard ``dataSource`` facet naming a dataset's physical storage ``uri``, as its name and its uri."""
    return DatasourceDatasetFacet(producer=producer, schema_url=DATASOURCE_FACET_SCHEMA_URL, name=uri, uri=uri)


def error_message_facet(producer: str, message: str, *, retryable: bool | None = None) -> ErrorMessageRunFacet:
    """The standard ``errorMessage`` facet of a failed Python run, with ``retryable`` beside it when the producer can say
    (a facet admits members its schema does not name)."""
    extra = {} if retryable is None else {"retryable": retryable}
    return ErrorMessageRunFacet.model_validate(
        {"_producer": producer, "_schemaURL": ERROR_MESSAGE_FACET_SCHEMA_URL, "message": message, "programmingLanguage": "PYTHON", **extra}
    )


def parent_run_facet(producer: str, *, run_id: str, job_namespace: str, job: str) -> ParentRunFacet:
    """The standard ``parent`` run facet naming the run and job a run answers to."""
    return ParentRunFacet(
        producer=producer,
        schema_url=PARENT_RUN_FACET_SCHEMA_URL,
        run=ParentRunFacetRun(run_id=run_id),
        job=ParentRunFacetJob(namespace=job_namespace, name=job),
    )


#: Metadata-bloat cap on the schema facet (§9 P2, 2026-07-11): a thousands-of-columns table makes
#: the FACET ITSELF large (metadata bloat, not data bloat) and pushes the whole event toward the
#: bus payload ceiling the claim-check guard enforces. 512 fields ≈ tens of KiB worst-case — far
#: under the 64 KiB publish warning for the facet's share. Consumers needing the FULL schema of a
#: wider table read it from storage (the manifest IS the schema), never from the event.
FACET_MAX_FIELDS = 512


def schema_facet(producer: str, fields: Sequence[Mapping[str, Any]]) -> SchemaDatasetFacet:
    """The standard ``SchemaDatasetFacet`` for an output dataset's column schema, each field a ``{"name", "type"}``.

    The one builder of this facet, so the ``_schemaURL`` spec version the catalog stamps onto an output
    dataset is written in one place (#24).
    Caps at ``FACET_MAX_FIELDS`` (loudly): the facet stays spec-true (a shorter ``fields`` list is
    still a valid SchemaDatasetFacet), and the full schema remains readable from storage.
    """
    items = list(fields)
    if len(items) > FACET_MAX_FIELDS:
        log.warning(
            "schema_facet_truncated",
            extra={"fields": len(items), "cap": FACET_MAX_FIELDS},
        )
        items = items[:FACET_MAX_FIELDS]
    return SchemaDatasetFacet.model_validate({"_producer": producer, "_schemaURL": SCHEMA_FACET_SCHEMA_URL, "fields": items})


#: Standard ``LifecycleStateChangeDatasetFacet`` schema URL — what a DDL operation did to the dataset's
#: EXISTENCE or SHAPE, in the spec's own vocabulary.
#:
#: WHY THE STANDARD FACET AND NOT ONLY ``rask_lance.operation``. The estate stamps a rask-private operation
#: name (``CREATE_TABLE``, ``DROP_COLUMNS``, …) inside the custom ``rask_lance`` run facet, and no consumer
#: that is not rask can read it — so to any OpenLineage-native reader a create, a drop and an alter are
#: the same event with a different opaque string. This is the field they DO read. Both are emitted: the
#: rask name is more specific than the enum admits, and collapsing to the enum alone would lose it.
LIFECYCLE_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-0-1/LifecycleStateChangeDatasetFacet.json#/$defs/LifecycleStateChangeDatasetFacet"

#: rask's DDL vocabulary mapped onto the spec's six values (ALTER/CREATE/DROP/OVERWRITE/RENAME/TRUNCATE).
#:
#: KEYED LOWERCASE, AND LOOKED UP LOWERCASE, because the estate emits both spellings and the wire form
#: is the lower one. Measured on the deployed feed 2026-09-19 over the last 500 events: `create_table`
#: 111, `drop_table` 39, `add_columns` 7, `update_schema_metadata` 6, `declare_table` 2,
#: `create_table_version` 2 — while the constants in the source read `CREATE_TABLE`, `DROP_TABLE` and
#: so on. A map built from the source literals matched ONE of them, which is how the first version of
#: this shipped a facet that never appeared on a real write.
#:
#: A DATA operation is deliberately absent rather than forced into a value. The enum has no member
#: meaning "wrote rows", so `insert`, `delete`, `merge_insert`, `update`, `compaction`, `transform`
#: and `training` get nothing — mapping them to `OVERWRITE` would tell a
#: reader the table was replaced. Their row-level story is the output statistics and version facets
#: that already ride the same event. `overwrite_table` is the one write that DID replace the table's
#: contents (a create or an insert in Overwrite mode over an existing table, [[LH-242]]), so it says so.
_LIFECYCLE_BY_OPERATION: Final[frozendict[str, str]] = frozendict(
    {
        "create_table": "CREATE",
        "declare_table": "CREATE",
        "register_table": "CREATE",
        "drop_table": "DROP",
        "deregister_table": "DROP",
        "add_columns": "ALTER",
        "alter_columns": "ALTER",
        "drop_columns": "ALTER",
        "create_index": "ALTER",
        "drop_index": "ALTER",
        "update_schema_metadata": "ALTER",
        "rename_table": "RENAME",
        "overwrite_table": "OVERWRITE",
    }
)


def lifecycle_state(operation: str) -> str | None:
    """The spec lifecycle value for ``operation``, or ``None`` when it is not DDL.

    Split out of :func:`lifecycle_facet` because the same question — did this change the table's
    DEFINITION rather than its rows — also decides whether the catalog emits a ``DatasetEvent``. Two
    lists would be two places for a new operation to be forgotten, and the one that keeps emitting a
    run mints a phantom run nobody sees until they count. ``OVERWRITE`` always wrote rows and a ``CREATE`` may
    have, so the catalog keeps those writes runs (``catalog.core.lineage_emit.build_write_event``).
    """
    return _LIFECYCLE_BY_OPERATION.get(operation.lower())


def lifecycle_facet(producer: str, operation: str, *, renamed_from: tuple[str, str] | None = None) -> LifecycleStateChangeDatasetFacet | None:
    """The standard ``lifecycleStateChange`` facet for ``operation``, or ``None`` when it is not DDL.

    Returning ``None`` rather than guessing is the point: an operation this map does not name is one the
    estate has added without deciding what it does to the dataset, and a wrong value here is worse than
    an absent one — a reader acts on ``DROP``.

    ``renamed_from`` is the ``(namespace, name)`` a ``RENAME`` moved the dataset from, the spec's ``previousIdentifier``:
    one dataset under a new name, not a dataset deleted and another created ([[LH-554]]).

    Raises:
        ValueError: ``renamed_from`` is given for an operation that is not a rename.
    """
    state = lifecycle_state(operation)
    if renamed_from is not None and state != "RENAME":
        raise ValueError(f"only a rename names the identifier it moved from, not {operation!r}")
    if not state:
        return None
    previous = LifecycleStateChangeDatasetFacetPreviousIdentifier(namespace=renamed_from[0], name=renamed_from[1]) if renamed_from is not None else None
    return LifecycleStateChangeDatasetFacet.model_validate(
        {"_producer": producer, "_schemaURL": LIFECYCLE_FACET_SCHEMA_URL, "lifecycleStateChange": state, "previousIdentifier": previous}
    )


#: Standard ``ProcessingEngineRunFacet`` schema URL — WHICH ENGINE produced the run.
#:
#: A lakehouse that means it is multi-engine has to say which engine wrote a table, and rask already
#: has more than one write path: the catalog commits through pylance in-process, a user's pipeline
#: writes through its own engine, and a query engine is a stated direction. Without this facet every one of
#: them is an anonymous producer, and the question "what wrote this, and can I reproduce it" has no
#: answer in the commit feed or a graph backend a follower forwards it to. ``version`` is the only REQUIRED field in the spec.
PROCESSING_ENGINE_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-1-1/ProcessingEngineRunFacet.json#/$defs/ProcessingEngineRunFacet"


def processing_engine_facet(producer: str, *, name: str, version: str) -> ProcessingEngineRunFacet:
    """The standard ``processing_engine`` run facet naming the engine and its version."""
    return ProcessingEngineRunFacet(producer=producer, schema_url=PROCESSING_ENGINE_FACET_SCHEMA_URL, name=name, version=version)


#: Standard ``CatalogDatasetFacet`` schema URL — WHICH CATALOG governs this dataset.
#:
#: A lakehouse that publishes lineage to a shared consumer has to say whose catalog a dataset belongs
#: to; without it, two estates writing `db$events` are indistinguishable in one graph backend.
CATALOG_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-1-0/CatalogDatasetFacet.json#/$defs/CatalogDatasetFacet"

#: The storage framework, and it is a CONSTANT rather than a parameter because the estate's format is
#: closed: the catalog stores Lance tables and no other format, ever (a create naming another is
#: refused 400 at the door). A configurable value here would advertise a flexibility that does not
#: exist and that the architecture deliberately forgoes.
CATALOG_FRAMEWORK: Final = "lance"


def catalog_facet(producer: str, *, impl: str, name: str, warehouse_uri: str = "") -> CatalogDatasetFacet | None:
    """The standard ``catalog`` facet, or ``None`` when the catalog cannot identify itself.

    ``impl`` is the Lance Namespace implementation (``dir``, ``rest``, …) — the spec's ``type``, i.e. HOW the
    catalog is reached. ``name`` is the
    catalog's identity in a graph backend, which this estate already fixes as the lineage job namespace, so
    the facet and the events it rides on cannot disagree about who is speaking.

    **``metadataUri`` IS DELIBERATELY ABSENT, and the omission carries the architecture.** The spec's
    example is a JDBC string, the address of a catalog that holds the commit pointer in a database;
    Lance puts the CAS in the object store, which is why this estate needs no relational DB at all.
    There is no metadata endpoint to name, and inventing one — the REST door, say — would describe a
    component that is not where the commits live.

    ``None`` when either required field is empty: a facet whose `type` or `name` is blank is worse than
    no facet, because a consumer joins on those.
    """
    if not impl or not name:
        return None
    return CatalogDatasetFacet(
        producer=producer,
        schema_url=CATALOG_FACET_SCHEMA_URL,
        framework=CATALOG_FRAMEWORK,
        type=impl,
        name=name,
        warehouse_uri=warehouse_uri or None,
    )


#: Standard ``DatasetTypeDatasetFacet`` schema URL — WHAT KIND of thing this dataset is.
DATASET_TYPE_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-0-1/DatasetTypeDatasetFacet.json#/$defs/DatasetTypeDatasetFacet"

#: The value a governed dataset claims: a Lance TABLE. The enum also admits FILE, VIEW, TOPIC, STREAM, MODEL and
#: JOB_OUTPUT — none of which the catalog serves, so none is emitted.
_DATASET_TYPE_TABLE: Final = "TABLE"


def table_type_facet(producer: str) -> DatasetTypeDatasetFacet:
    """The standard ``datasetType`` payload a governed dataset carries: ``TABLE``.

    ``subType`` is not emitted. The spec's examples (MATERIALIZED, EXTERNAL, TEMPORARY) describe
    properties of a TABLE this estate does not have: nothing here is materialised from a query,
    nothing is temporary, and nothing the catalog governs is external.
    """
    return DatasetTypeDatasetFacet(producer=producer, schema_url=DATASET_TYPE_FACET_SCHEMA_URL, dataset_type=_DATASET_TYPE_TABLE)


#: The dataset namespace a lakehouse emitter names the catalog's tables under when its deployment names none: the chart
#: renders each estate's own (`rask.lineageDatasetNamespace`, the catalog's public host), so two estates' tables are two
#: datasets in one graph backend ([[LH-553]]).
DEFAULT_DATASET_NAMESPACE: Final = f"{CATALOG_DATASET_SCHEME}://localhost/api/catalog"


def require_dataset_namespace(value: str) -> str:
    """``value`` when it is a catalog's dataset namespace (:func:`lakehouse.naming.is_catalog_dataset_namespace`).

    Raises:
        ValueError: It is not, so lineage would read every table the emitter names as an outside source.
    """
    if not is_catalog_dataset_namespace(value) or value == f"{CATALOG_DATASET_SCHEME}://":
        raise ValueError(f"a dataset namespace is {CATALOG_DATASET_SCHEME}://<host><prefix>, not {value!r}")
    return value


#: Standard ``SymlinksDatasetFacet``: the other identifiers one dataset is named by
#: (https://openlineage.io/docs/spec/facets/dataset-facets/symlinks).
SYMLINKS_FACET: Final = "symlinks"
SYMLINKS_FACET_SCHEMA_URL: Final = "https://openlineage.io/spec/facets/1-0-1/SymlinksDatasetFacet.json#/$defs/SymlinksDatasetFacet"

#: The identifier type a storage location is named under, as OpenLineage's own clients name it
#: (``DatasetIdentifier.SymlinkType.LOCATION``, client/java ``io.openlineage.client.utils``).
_SYMLINK_TYPE_LOCATION: Final = "LOCATION"


def symlinks_facet(producer: str, *, location: str) -> SymlinksDatasetFacet:
    """The standard ``symlinks`` payload naming a table's storage ``location`` as the identifier an engine reading it by
    location sends (:func:`lakehouse.naming.location_identifier`), so a graph backend holds the two as one dataset
    ([[LH-553]]). The dataset itself keeps the catalog's name, as OpenLineage's S3 Tables handler keeps the catalog's
    table and links its bucket (``S3TablesCatalogTypeHandler``), because the catalog's name is the one its grants and
    its commit feed are read by."""
    namespace, name = location_identifier(location)
    return SymlinksDatasetFacet(
        producer=producer,
        schema_url=SYMLINKS_FACET_SCHEMA_URL,
        identifiers=[SymlinksDatasetFacetIdentifier(namespace=namespace, name=name, type=_SYMLINK_TYPE_LOCATION)],
    )


#: This library, as the producer the signing seam names: a URN, so the producer is named without a host or an owner.
PRODUCER: Final = "urn:rask:lakehouse"

#: Standard ``ParentRunFacet`` schema URL — the run a write's own tooling answers to (:func:`parent_run_facet`).
PARENT_RUN_FACET_SCHEMA_URL: Final = "https://openlineage.io/spec/facets/1-2-0/ParentRunFacet.json#/$defs/ParentRunFacet"


#: The terminal OpenLineage run states (``eventType``): a run emits at most one of them, and ``START``, ``RUNNING`` and
#: ``OTHER`` end nothing.
TERMINAL_STATES: Final = frozenset({"COMPLETE", "ABORT", "FAIL"})


#: OpenLineage's spec URL for a `DatasetEvent` — a dataset change that no job performed.
DATASET_EVENT_SCHEMA_URL: Final = "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/DatasetEvent"


__all__ = [
    "CATALOG_FACET_SCHEMA_URL",
    "CATALOG_FRAMEWORK",
    "DATASET_EVENT_SCHEMA_URL",
    "DATASET_TYPE_FACET_SCHEMA_URL",
    "DATASOURCE_FACET_SCHEMA_URL",
    "DEFAULT_DATASET_NAMESPACE",
    "ERROR_MESSAGE_FACET_SCHEMA_URL",
    "FACET_MAX_FIELDS",
    "LIFECYCLE_FACET_SCHEMA_URL",
    "PARENT_RUN_FACET_SCHEMA_URL",
    "PROCESSING_ENGINE_FACET_SCHEMA_URL",
    "PRODUCER",
    "RUN_EVENT_SCHEMA_URL",
    "SCHEMA_FACET_SCHEMA_URL",
    "SYMLINKS_FACET",
    "SYMLINKS_FACET_SCHEMA_URL",
    "TERMINAL_STATES",
    "VERSION_FACET_SCHEMA_URL",
    "author_facet",
    "catalog_facet",
    "dataset_lance_facet",
    "datasource_facet",
    "error_message_facet",
    "facet_bag",
    "lance_facet",
    "lifecycle_facet",
    "lifecycle_state",
    "parent_run_facet",
    "processing_engine_facet",
    "require_dataset_namespace",
    "run_id_for",
    "schema_facet",
    "symlinks_facet",
    "table_type_facet",
    "version_facet",
    "wire",
]
