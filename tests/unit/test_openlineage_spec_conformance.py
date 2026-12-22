"""The lineage events of the catalog and of maintenance follow the OpenLineage 2-0-2 schema, of which `spec/` holds a copy.

Each kind of event is also compared with a digest of the bytes that are signed. When one differs, a generated model or a
builder changed what is sent.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

import lance
import pytest
from jsonschema import Draft202012Validator, FormatChecker
from openlineage.client import facet_v2

from catalog.core import lineage_emit as catalog_emit
from catalog.core.run_context import RunContext
from lakehouse.events import openlineage as ol
from lakehouse.events.signing import canon_2
from maintenance.core import lineage_emit as compaction_emit
from tests.unit.rask_facets import rask_facet_errors


_SPEC_PATH = Path(__file__).resolve().parents[2] / "spec" / "openlineage" / "openlineage.io" / "spec" / "2-0-2" / "OpenLineage.json"
_SPEC: dict[str, Any] = json.loads(_SPEC_PATH.read_text())

#: OpenLineage requires a run id to be a UUID.
_RUN_ID = "3f2504e0-4f89-11d3-9a0c-0305e82c3301"
_EVENT_TIME = "2026-07-26T09:00:00+00:00"


def _errors_against(definition: str, instance: object) -> list[str]:
    """What is wrong with `instance` by the schema's definition `definition`.

    jsonschema checks formats, such as the UUID of `runId`, only when it is given a `format_checker`.
    """
    root = {"$ref": f"#/$defs/{definition}", "$defs": _SPEC["$defs"], "$id": _SPEC["$id"]}
    validator = Draft202012Validator(root, format_checker=FormatChecker())
    return [f"{e.json_path}: {e.message}" for e in sorted(validator.iter_errors(instance), key=lambda e: e.json_path)]


def _assert_conforms(event: dict[str, Any]) -> None:
    """Check the event and its facets. One with a `dataset` is a `DatasetEvent`, and any other a `RunEvent`."""
    definition = "DatasetEvent" if "dataset" in event else "RunEvent"
    errors = _errors_against(definition, event) + rask_facet_errors(event)
    assert not errors, f"as {definition}:\n" + "\n".join(errors)


def _signed_bytes_digest(event: dict[str, Any]) -> str:
    return hashlib.sha256(canon_2(event)).hexdigest()


@pytest.fixture(autouse=True)
def _engine_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """An event names the version of pylance. It is fixed here, so that an upgrade does not change the digests."""
    monkeypatch.setattr(lance, "__version__", "15.0.0")


# The three facets in `spec/facets/rask/` are left out, because OpenLineage's client does not have them.
@pytest.mark.parametrize(
    ("constant", "official"),
    [
        (ol.SCHEMA_FACET_SCHEMA_URL, facet_v2.schema_dataset.SchemaDatasetFacet),
        (ol.SYMLINKS_FACET_SCHEMA_URL, facet_v2.symlinks_dataset.SymlinksDatasetFacet),
        (ol.VERSION_FACET_SCHEMA_URL, facet_v2.dataset_version_dataset.DatasetVersionDatasetFacet),
        (ol.DATASOURCE_FACET_SCHEMA_URL, facet_v2.datasource_dataset.DatasourceDatasetFacet),
        (ol.ERROR_MESSAGE_FACET_SCHEMA_URL, facet_v2.error_message_run.ErrorMessageRunFacet),
        (ol.LIFECYCLE_FACET_SCHEMA_URL, facet_v2.lifecycle_state_change_dataset.LifecycleStateChangeDatasetFacet),
        (ol.PROCESSING_ENGINE_FACET_SCHEMA_URL, facet_v2.processing_engine_run.ProcessingEngineRunFacet),
        (ol.CATALOG_FACET_SCHEMA_URL, facet_v2.catalog_dataset.CatalogDatasetFacet),
        (ol.DATASET_TYPE_FACET_SCHEMA_URL, facet_v2.dataset_type_dataset.DatasetTypeDatasetFacet),
        (ol.PARENT_RUN_FACET_SCHEMA_URL, facet_v2.parent_run.ParentRunFacet),
    ],
)
def test_facet_schema_url_matches_the_official_client(constant: str, official: Any) -> None:
    """This fails after an upgrade of `openlineage-python` that brings a newer version of a facet."""
    assert constant == official._get_schema()


#: The namespace of the catalog's datasets, which is its address.
_DATASETS = "lance-namespace://rask.example.org/api/catalog"


def test_catalog_write_event_conforms_and_names_the_table_by_the_catalog_and_its_location() -> None:
    event = catalog_emit.build_write_event(
        table_id="alpha$raw$images",
        namespace=_DATASETS,
        author="alice",
        version=3,
        operation=catalog_emit.CREATE_TABLE,
        run_id=_RUN_ID,
        event_time=_EVENT_TIME,
        job_namespace="lance-catalog",
        source_uri="s3://lakehouse/raw/images",
        schema_fields=[{"name": "id", "type": "int64"}, {"name": "payload", "type": "blob"}],
        inputs=[catalog_emit.InputRef(name="alpha$raw$drop", version=7, branch="review")],
        run=RunContext(run_id="0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07", job_namespace="pipelines", job="ingest"),
    )
    _assert_conforms(event)
    assert _signed_bytes_digest(event) == "3e1c55ace7742559abbce658ef3b8db47c4a80f07697cfc59462f1cd57706005"
    # An engine names the table by its S3 location. The symlink says that both names are one table.
    output = event["outputs"][0]
    assert (output["namespace"], output["name"], output["facets"]["symlinks"]["identifiers"]) == (
        _DATASETS,
        "alpha$raw$images",
        [{"namespace": "s3://lakehouse", "name": "raw/images", "type": "LOCATION"}],
    )
    assert [(i["namespace"], i["name"]) for i in event["inputs"]] == [(_DATASETS, "alpha$raw$drop")]
    assert event["run"]["facets"]["parent"]["_schemaURL"] == facet_v2.parent_run.ParentRunFacet._get_schema()


def test_catalog_versionless_write_event_conforms() -> None:
    """A drop has no version, so its event has no version facet."""
    event = catalog_emit.build_write_event(
        table_id="alpha$raw$images",
        namespace=_DATASETS,
        author=None,
        version=None,
        operation=catalog_emit.DROP_TABLE,
        run_id=_RUN_ID,
        event_time=_EVENT_TIME,
        job_namespace="lance-catalog",
    )
    _assert_conforms(event)
    assert _signed_bytes_digest(event) == "afa609bc583b3c8ddc0a8e1cb32f8412690a78aef542dfc3d2bd7be4584306ff"


def test_maintenance_events_conform_and_name_the_table_as_the_catalog_does() -> None:
    ok = compaction_emit.build_maintenance_event(
        table_id="alpha$raw$images",
        namespace=_DATASETS,
        job_namespace="lance-compaction",
        location="s3://lakehouse/raw/images",
        run_id=_RUN_ID,
        event_time=_EVENT_TIME,
    )
    _assert_conforms(ok)
    assert _signed_bytes_digest(ok) == "bf7ccde2b735dba956ada8335557e29d831481bebd06cb869a80bac2d22e3170"
    output = ok["outputs"][0]
    assert (output["namespace"], output["facets"]["symlinks"]["identifiers"]) == (
        _DATASETS,
        [{"namespace": "s3://lakehouse", "name": "raw/images", "type": "LOCATION"}],
    )
    failed = compaction_emit.build_maintenance_fail_event(
        table_id="alpha$raw$images",
        namespace=_DATASETS,
        job_namespace="lance-compaction",
        run_id=_RUN_ID,
        event_time=_EVENT_TIME,
        error="commit conflict, retry limit exceeded",
    )
    _assert_conforms(failed)
    assert _signed_bytes_digest(failed) == "3d54c893c83fc7c8e0f3c45319c7aa1797d570d75da4a6ea23ce0117bd80f3b8"
