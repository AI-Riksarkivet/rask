# `spec/openlineage/` — where these files came from

These are copies of the OpenLineage JSON Schemas the lakehouse's lineage events name, laid out under the host and path
of the URL each was taken from, so `scripts/openlineage_models.sh` resolves every `https://openlineage.io/spec/...`
reference here and never reads the network (`--http-local-ref-path spec/openlineage`). The models in
`packages/lakehouse/src/lakehouse/events/openlineage_models.py` are generated from them, and the offline conformance
gate (`tests/unit/test_openlineage_spec_conformance.py`) validates every event against the core.

Each URL names an immutable version, so a copy changes only when an event names another version: the new document is
taken at its own URL, the `_schemaURL` constant in `lakehouse.events.openlineage` moves with it, and the models are
regenerated (`make openlineage-models`).

| File | Source | Version | Fetched |
| --- | --- | --- | --- |
| `openlineage.io/spec/2-0-2/OpenLineage.json` | <https://openlineage.io/spec/2-0-2/OpenLineage.json> | 2-0-2 | 2026-07-27 (d97d8e2dd, then `tests/data/openlineage-2-0-2.json`); its whitespace differs from the served document, its JSON is the same (compared with sorted keys, 2026-12-13) |
| `openlineage.io/spec/facets/1-1-0/CatalogDatasetFacet.json` | <https://openlineage.io/spec/facets/1-1-0/CatalogDatasetFacet.json> | 1-1-0 | 2026-12-13 |
| `openlineage.io/spec/facets/1-0-1/DatasetTypeDatasetFacet.json` | <https://openlineage.io/spec/facets/1-0-1/DatasetTypeDatasetFacet.json> | 1-0-1 | 2026-12-13 |
| `openlineage.io/spec/facets/1-0-1/DatasetVersionDatasetFacet.json` | <https://openlineage.io/spec/facets/1-0-1/DatasetVersionDatasetFacet.json> | 1-0-1 | 2026-12-13 |
| `openlineage.io/spec/facets/1-0-1/DatasourceDatasetFacet.json` | <https://openlineage.io/spec/facets/1-0-1/DatasourceDatasetFacet.json> | 1-0-1 | 2026-12-13 |
| `openlineage.io/spec/facets/1-0-1/ErrorMessageRunFacet.json` | <https://openlineage.io/spec/facets/1-0-1/ErrorMessageRunFacet.json> | 1-0-1 | 2026-12-13 |
| `openlineage.io/spec/facets/1-0-1/LifecycleStateChangeDatasetFacet.json` | <https://openlineage.io/spec/facets/1-0-1/LifecycleStateChangeDatasetFacet.json> | 1-0-1 | 2026-12-13 |
| `openlineage.io/spec/facets/1-0-1/SymlinksDatasetFacet.json` | <https://openlineage.io/spec/facets/1-0-1/SymlinksDatasetFacet.json> | 1-0-1 | 2026-12-13 |
| `openlineage.io/spec/facets/1-1-1/ProcessingEngineRunFacet.json` | <https://openlineage.io/spec/facets/1-1-1/ProcessingEngineRunFacet.json> | 1-1-1 | 2026-12-13 |
| `openlineage.io/spec/facets/1-2-0/ParentRunFacet.json` | <https://openlineage.io/spec/facets/1-2-0/ParentRunFacet.json> | 1-2-0 | 2026-12-13 |
| `openlineage.io/spec/facets/1-2-0/SchemaDatasetFacet.json` | <https://openlineage.io/spec/facets/1-2-0/SchemaDatasetFacet.json> | 1-2-0 | 2026-12-13 |

The facet documents are byte copies of what each URL served on the day fetched. rask's own facet schemas are not here:
they are rask's, under `spec/facets/rask/`, published at the tag each `_schemaURL` names.
