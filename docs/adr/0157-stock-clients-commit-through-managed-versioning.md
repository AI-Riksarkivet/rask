# 0157. Stock clients commit through managed versioning (2026-10-12)

**Status:** accepted, amended by [ADR 0164](0164-a-stock-client-commits-on-a-branch-through-create-table-version.md) (the
write credential reaches every branch, and the Deny on a final manifest name holds at any depth) and
[ADR 0211](0211-labels-a-project-defines-replace-tiers-and-the-run-rule-stands-alone.md) (the provenance rule holds under
the run rule, not in a tier).

## Context

When `DescribeTable` and `DeclareTable` answer `managed_versioning=true`, a stock pylance or lancedb client commits every
operation through `POST /v1/table/{id}/version/create` (the spec's `CreateTableVersion`): create, append, delete, merge,
update, schema changes, restore and compaction. A refused commit is not bypassed: the table stays at its version, and the
staged files are left as orphans. The request names only the staged manifest, and the transaction properties travel inside
it. Tag writes under `_refs/` and `cleanup_old_versions` go straight to storage and never reach the namespace, so what
keeps them governed is the credential.

## Decision

- **The catalog serves `CreateTableVersion` and advertises `managed_versioning=true`.** It judges each staged manifest and
  then does the put-if-not-exists itself, so the compare-and-set stays in the object store. No manifest is rewritten.
- **A write credential cannot finalize a version or move a tag.** The write tier's session policy allows puts of data,
  transaction, deletion and index files and of staged manifests (`_versions/*.manifest-<uuid>`). It grants nothing under
  `_refs/`, and it carries an explicit Deny on final manifest names: an Allow on `_versions/*.manifest-*` alone also
  matches `<n>.manifest-<uuid>.manifest`, which pylance reads as a final manifest, and one planted there leaves the table
  unopenable.
- **Provenance is read off the commit.** Under the run rule, a commit whose staged manifest names no `rask.run_id` and
  `rask.inputs` is refused, and `can_read_data` is asked on each input.

## Consequences

- The session policy must fit 2,048 characters, and every sanctioned data base adds to it.
- No session policy closes an overwrite: `PutObject` replaces an existing key, so a write credential can put over a
  committed data, transaction, deletion or index file.
  [ADR 0184](0184-a-committed-file-overwritten-in-place-is-found-by-the-sweep.md) detects it.
- Projects are the catalog's, served at `/management/v1/projects`. There is no control-plane service.
