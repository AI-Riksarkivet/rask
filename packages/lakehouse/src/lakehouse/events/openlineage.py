"""The facets a lakehouse emitter builds its lineage events from, and the JSON an event is signed as.

The models are generated (`scripts/openlineage_models.sh`) from OpenLineage 2-0-2, the standard facets at the versions
their `_schemaURL` names, and rask's own facets. They keep every time, URI and uuid as the text its producer wrote,
because the signature covers that text.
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

RUN_EVENT_SCHEMA_URL = "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent"

SCHEMA_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-2-0/SchemaDatasetFacet.json#/$defs/SchemaDatasetFacet"

VERSION_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-0-1/DatasetVersionDatasetFacet.json#/$defs/DatasetVersionDatasetFacet"

DATASOURCE_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-0-1/DatasourceDatasetFacet.json#/$defs/DatasourceDatasetFacet"

ERROR_MESSAGE_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-0-1/ErrorMessageRunFacet.json#/$defs/ErrorMessageRunFacet"

#: The UUID namespace run ids are derived under. Changing the URL gives every run a new id.
_RUN_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://github.com/Borg93/lance-ns")


def run_id_for(seed: str) -> str:
    """The run id of `seed`, a UUID as OpenLineage requires, and the same one each time.

    A redelivered event therefore names the run it named before.
    """
    return str(uuid.uuid5(_RUN_ID_NAMESPACE, seed))


def wire(model: BaseModel) -> dict[str, Any]:
    """`model` as the JSON object that is signed and sent: members under their wire names, unset ones left out."""
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


def facet_bag(facets: Mapping[str, BaseFacet | None]) -> dict[str, dict[str, Any]]:
    """A run's or a dataset's facets by key, as JSON; a facet that is `None` is left out.

    They are handed on as JSON because an event model types a facet only as its base class.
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
    """A `rask_lance` facet carrying what its producer knows."""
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
    """The `rask_lance` facet of a dataset (its ref, its incarnation and its uuids), or `None` when it would name nothing."""
    facet = lance_facet(producer, ref=ref, branch_identifier=branch_identifier, uuids=uuids)
    return facet if wire(facet).keys() - {"_producer", "_schemaURL"} else None


def author_facet(producer: str, subject: str) -> RaskAuthorFacet:
    """The `rask_author` facet naming `subject`, a principal key."""
    return RaskAuthorFacet(producer=producer, schema_url=AUTHOR_FACET_SCHEMA_URL, name=subject, sub=subject)


def version_facet(producer: str, version: int) -> DatasetVersionDatasetFacet:
    """The standard `version` facet naming the Lance version a dataset was read or written at."""
    return DatasetVersionDatasetFacet(producer=producer, schema_url=VERSION_FACET_SCHEMA_URL, dataset_version=str(version))


def datasource_facet(producer: str, uri: str) -> DatasourceDatasetFacet:
    """The standard `dataSource` facet naming a dataset's storage `uri`."""
    return DatasourceDatasetFacet(producer=producer, schema_url=DATASOURCE_FACET_SCHEMA_URL, name=uri, uri=uri)


def error_message_facet(producer: str, message: str, *, retryable: bool | None = None) -> ErrorMessageRunFacet:
    """The standard `errorMessage` facet of a failed run.

    `retryable` is a member of rask's own, left out when `None`.
    """
    extra = {} if retryable is None else {"retryable": retryable}
    return ErrorMessageRunFacet.model_validate(
        {"_producer": producer, "_schemaURL": ERROR_MESSAGE_FACET_SCHEMA_URL, "message": message, "programmingLanguage": "PYTHON", **extra}
    )


def parent_run_facet(producer: str, *, run_id: str, job_namespace: str, job: str) -> ParentRunFacet:
    """The standard `parent` facet naming the run and job this run belongs to."""
    return ParentRunFacet(
        producer=producer,
        schema_url=PARENT_RUN_FACET_SCHEMA_URL,
        run=ParentRunFacetRun(run_id=run_id),
        job=ParentRunFacetJob(namespace=job_namespace, name=job),
    )


#: The most columns a schema facet lists, so that a very wide table's event stays under the bus's size limit.
FACET_MAX_FIELDS = 512


def schema_facet(producer: str, fields: Sequence[Mapping[str, Any]]) -> SchemaDatasetFacet:
    """The standard `schema` facet, each field a `{"name", "type"}`.

    Fields past `FACET_MAX_FIELDS` are dropped and logged. The facet itself does not say so.
    """
    items = list(fields)
    if len(items) > FACET_MAX_FIELDS:
        log.warning(
            "schema_facet_truncated",
            extra={"fields": len(items), "cap": FACET_MAX_FIELDS},
        )
        items = items[:FACET_MAX_FIELDS]
    return SchemaDatasetFacet.model_validate({"_producer": producer, "_schemaURL": SCHEMA_FACET_SCHEMA_URL, "fields": items})


LIFECYCLE_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-0-1/LifecycleStateChangeDatasetFacet.json#/$defs/LifecycleStateChangeDatasetFacet"

#: Each DDL operation in OpenLineage's lifecycle vocabulary, keyed in lower case. An operation that only writes or removes
#: rows is left out, since the vocabulary has no value for it and `OVERWRITE` would say the table was replaced.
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
    """OpenLineage's lifecycle value for `operation` in any case, or `None` when it is not DDL.

    An operation missing from the map gets `None` too, so add every new DDL operation there.
    """
    return _LIFECYCLE_BY_OPERATION.get(operation.lower())


def lifecycle_facet(producer: str, operation: str, *, renamed_from: tuple[str, str] | None = None) -> LifecycleStateChangeDatasetFacet | None:
    """The standard `lifecycleStateChange` facet of `operation`, or `None` when it is not DDL.

    `renamed_from` is the `(namespace, name)` a rename moved the dataset from.

    Raises:
        ValueError: `renamed_from` is given for an operation that is not a rename.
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


PROCESSING_ENGINE_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-1-1/ProcessingEngineRunFacet.json#/$defs/ProcessingEngineRunFacet"


def processing_engine_facet(producer: str, *, name: str, version: str) -> ProcessingEngineRunFacet:
    """The standard `processing_engine` facet naming the engine that wrote the data, and its version."""
    return ProcessingEngineRunFacet(producer=producer, schema_url=PROCESSING_ENGINE_FACET_SCHEMA_URL, name=name, version=version)


CATALOG_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-1-0/CatalogDatasetFacet.json#/$defs/CatalogDatasetFacet"

#: The facet's storage framework. The catalog stores Lance tables and no other format.
CATALOG_FRAMEWORK: Final = "lance"


def catalog_facet(producer: str, *, impl: str, name: str, warehouse_uri: str = "") -> CatalogDatasetFacet | None:
    """The standard `catalog` facet, or `None` when `impl` or `name` is empty.

    `impl` is the Lance Namespace implementation (`dir`, `rest`), the spec's `type`. `name` is the lineage job namespace,
    which names the catalog in a graph backend.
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


DATASET_TYPE_FACET_SCHEMA_URL = "https://openlineage.io/spec/facets/1-0-1/DatasetTypeDatasetFacet.json#/$defs/DatasetTypeDatasetFacet"

#: The spec's value for a table, the one kind of dataset the catalog serves.
_DATASET_TYPE_TABLE: Final = "TABLE"


def table_type_facet(producer: str) -> DatasetTypeDatasetFacet:
    """The standard `datasetType` facet of a governed table."""
    return DatasetTypeDatasetFacet(producer=producer, schema_url=DATASET_TYPE_FACET_SCHEMA_URL, dataset_type=_DATASET_TYPE_TABLE)


#: The namespace the catalog's tables are named under when the deployment sets none. Every deployment should set its own
#: public host, or two of them name their tables alike in one graph backend.
DEFAULT_DATASET_NAMESPACE: Final = f"{CATALOG_DATASET_SCHEME}://localhost/api/catalog"


def require_dataset_namespace(value: str) -> str:
    """`value` when it is a catalog's dataset namespace.

    Raises:
        ValueError: It is not. Lineage would read every table named under it as an outside source.
    """
    if not is_catalog_dataset_namespace(value) or value == f"{CATALOG_DATASET_SCHEME}://":
        raise ValueError(f"a dataset namespace is {CATALOG_DATASET_SCHEME}://<host><prefix>, not {value!r}")
    return value


SYMLINKS_FACET: Final = "symlinks"
SYMLINKS_FACET_SCHEMA_URL: Final = "https://openlineage.io/spec/facets/1-0-1/SymlinksDatasetFacet.json#/$defs/SymlinksDatasetFacet"

#: The identifier type OpenLineage's own clients give a storage location.
_SYMLINK_TYPE_LOCATION: Final = "LOCATION"


def symlinks_facet(producer: str, *, location: str) -> SymlinksDatasetFacet:
    """The standard `symlinks` facet naming a table's storage `location`.

    An engine that reads the table by its location names it so, and a graph backend then holds the two as one dataset.
    """
    namespace, name = location_identifier(location)
    return SymlinksDatasetFacet(
        producer=producer,
        schema_url=SYMLINKS_FACET_SCHEMA_URL,
        identifiers=[SymlinksDatasetFacetIdentifier(namespace=namespace, name=name, type=_SYMLINK_TYPE_LOCATION)],
    )


#: The producer named in a signature facet.
PRODUCER: Final = "urn:rask:lakehouse"

PARENT_RUN_FACET_SCHEMA_URL: Final = "https://openlineage.io/spec/facets/1-2-0/ParentRunFacet.json#/$defs/ParentRunFacet"


#: The run states that end a run. A run emits at most one of them.
TERMINAL_STATES: Final = frozenset({"COMPLETE", "ABORT", "FAIL"})


#: The `schemaURL` of a `DatasetEvent`, a dataset change that no job performed.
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
