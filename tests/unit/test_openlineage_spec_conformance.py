"""The OpenLineage spec-fidelity gate every emitter has to pass.

Our services build each event through the models `lakehouse.events.openlineage_models` generates from the OpenLineage
schemas, not through ``openlineage-python``: that client is a **dev-only** dependency, kept out of the service image
by its import gate (``.docker/import-gate.py --absent openlineage`` in ``.docker/rest-catalog.dockerfile``). Measured
2026-07-26, before this gate: validating the LIVE ``/events`` feed against
``https://openlineage.io/spec/2-0-2/OpenLineage.json`` failed 15 of 200 events, and three facet
``_schemaURL``s were a version behind the client.

So this module is the three halves of that gate:

* **Structure** — every builder's output is validated against the vendored official core schema
  (``spec/openlineage/openlineage.io/spec/2-0-2/OpenLineage.json``, the published 2-0-2 document our
  ``RUN_EVENT_SCHEMA_URL`` names, which the models are generated from). Vendored so the gate is offline and pinned:
  it tests the version we claim to emit, not whatever openlineage.io serves today.
* **Facet versions** — every ``_schemaURL`` constant is asserted EQUAL to the corresponding official
  ``facet_v2`` class's ``_get_schema()``. Bumping ``openlineage-python`` reddens CI the moment a
  facet's published version moves.
* **Signed bytes** — each kind of event a builder writes is pinned by the digest of its RFC 8785 bytes, the bytes its
  signature covers, as the hand-built builders at 723b38fab wrote them for these inputs (measured 2026-12-13): building
  through the models changed none of them, and a regenerated model that changes them reddens here.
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

#: A UUID-shaped run id — the spec's ``Run.runId`` carries ``format: uuid`` and a graph backend may reject anything
#: else, so every builder that takes an injected id must be fed (and asserted on) a real UUID.
_RUN_ID = "3f2504e0-4f89-11d3-9a0c-0305e82c3301"
_EVENT_TIME = "2026-07-26T09:00:00+00:00"


def _errors_against(definition: str, instance: object) -> list[str]:
    """Validation errors for ``instance`` against ``#/$defs/<definition>`` of the vendored core spec.

    ``format_checker`` is what makes ``runId``'s ``format: uuid`` and ``producer``'s ``format: uri``
    actually assert — jsonschema treats formats as annotations otherwise, which is precisely how a
    ``runId`` of ``"promote-1260245"`` passed unnoticed in the live feed.
    """
    root = {"$ref": f"#/$defs/{definition}", "$defs": _SPEC["$defs"], "$id": _SPEC["$id"]}
    validator = Draft202012Validator(root, format_checker=FormatChecker())
    return [f"{e.json_path}: {e.message}" for e in sorted(validator.iter_errors(instance), key=lambda e: e.json_path)]


def _assert_conforms(event: dict[str, Any]) -> None:
    """Validate against the definition this event's SHAPE claims to be.

    A DDL change is a `DatasetEvent` ([[LIN-004]]) and the spec's definition for one carries
    `"not": {"required": ["job", "run"]}` — so checking it against the right `$defs` entry is not a
    softer test, it is a stricter one: the schema itself refuses the members the phantom was made of.
    """
    definition = "DatasetEvent" if "dataset" in event else "RunEvent"
    errors = _errors_against(definition, event) + rask_facet_errors(event)
    assert not errors, f"as {definition}:\n" + "\n".join(errors)


def _signed_bytes_digest(event: dict[str, Any]) -> str:
    return hashlib.sha256(canon_2(event)).hexdigest()


@pytest.fixture(autouse=True)
def _engine_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine version a catalog event names, held at the one its digest was measured with, so a pylance bump moves no digest."""
    monkeypatch.setattr(lance, "__version__", "15.0.0")


# Three `_schemaURL` constants have no official class to compare against and are not listed below: rask's own lance,
# author and signature facets, published under `spec/facets/rask/` at a version of their own. Their bodies are judged
# against those schemas by `rask_facet_errors` in every builder's test here, and the signature facet by the signing
# seam's own tests.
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
    # ASSERTS the version-drift guard. Each constant must equal what openlineage-python's own class
    # stamps; when the client is bumped and a facet's published version moves, this reddens instead of
    # letting us emit a stale _schemaURL. It caught SchemaDatasetFacet at 1-1-1 (client: 1-2-0) and
    # DatasourceDatasetFacet + ErrorMessageRunFacet at 1-0-0 (client: 1-0-1) — the 1-0-0 documents
    # $ref the retired 1-0-2 core spec while our envelope declares 2-0-2.
    assert constant == official._get_schema()


#: The catalog's dataset namespace, its endpoint ([[LH-553]]).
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
    # One dataset in a graph backend for the catalog's event and an engine's naming the table's location: the
    # symlink is the identifier OpenLineage's clients name an S3 location by (`s3://<bucket>`, the key).
    output = event["outputs"][0]
    assert (output["namespace"], output["name"], output["facets"]["symlinks"]["identifiers"]) == (
        _DATASETS,
        "alpha$raw$images",
        [{"namespace": "s3://lakehouse", "name": "raw/images", "type": "LOCATION"}],
    )
    assert [(i["namespace"], i["name"]) for i in event["inputs"]] == [(_DATASETS, "alpha$raw$drop")]
    # The writer's run rides the standard `parent` facet, whose `_schemaURL` is the model's default: the version the
    # client stamps, so a facet version the client moves reddens here.
    assert event["run"]["facets"]["parent"]["_schemaURL"] == facet_v2.parent_run.ParentRunFacet._get_schema()


@pytest.mark.parametrize("operation", [catalog_emit.DROP_TABLE])
def test_catalog_versionless_write_event_conforms(operation: str) -> None:
    # ASSERTS the versionless branch (drop/deregister omit the version facet) is still a valid RunEvent —
    # an omitted optional facet must not take the required envelope with it.
    event = catalog_emit.build_write_event(
        table_id="alpha$raw$images",
        namespace=_DATASETS,
        author=None,
        version=None,
        operation=operation,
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
