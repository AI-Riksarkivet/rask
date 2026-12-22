# 0191. A rename is one renamed dataset, and a commit names its writer's run as its parent (2026-11-03)

**Status:** accepted, amended by
[ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md): a commit's run is kept in the
catalog's own provenance rows.

## Context

OpenLineage gives both facts a standard field. `lifecycleStateChange` takes `RENAME` with a `previousIdentifier`, and the
`parent` run facet takes a run id, validated as a UUID, and its job as `{namespace, name}`. A pair of drop and create markers for
a rename, or a run id in a field of rask's own, is read by nobody but rask.

lance-namespace models `RenameTable` as a metadata operation and leaves the request's Context to the implementation
(`lance_docs/ns_catalog/spec.yaml` § Context), so a Context header of rask's own conforms.

## Decision

- **A rename is one dataset event** on the new name, operation `rename_table`. Its `lifecycleStateChange` is `RENAME`, with the
  old name as `previousIdentifier`. It carries the table's uuid and a symlink to its unchanged location. No drop marker is sent
  and no input is named, since a rename is not a job that ran.
- **A run's Context is its OpenLineage parent.** `x-rask-run-id` is a UUID, and a run also names `x-rask-job-namespace` and
  `x-rask-job`. A stock client's `version/create` carries the same three as the transaction properties `rask.run_id`,
  `rask.job_namespace` and `rask.job`. The three come together or not at all; a partial or non-UUID run is refused 400. The
  commit's announcement stamps the standard `parent` run facet from them.

## Consequences

- A graph tool that reads `previousIdentifier` follows a rename. One that does not shows the new name as a dataset of its own,
  whatever the event's shape, and joins the two by the table's uuid.
- Every writer that names a run sends a UUID run id and its job's namespace and name.
