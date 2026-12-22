# 0045. The lakehouse cloud-native cutover (2026-09-03/04)

**Status:** accepted, amended by [ADR 0198](0198-maintenance-is-driven-by-commits-and-a-clone-keeps-its-source-by-a-tag.md)
(maintenance's work is enqueued at the commit, not found by listing buckets),
[ADR 0162](0162-the-lakehouse-builds-nothing-maintenance-decides.md) (compaction runs as the user's own job) and
[ADR 0197](0197-maintenance-writes-only-under-a-vend-and-no-workload-holds-a-store-key.md) (no workload holds a store
key, so maintenance's scoped store user is gone).

The lakehouse does no unbounded work in a request handler and signs no write with a root object-store key. Two decisions
that follow from it stand here.

**Compaction uses Lance's own distributed protocol, not a hand-built rewrite.** `Compaction.plan`,
`CompactionTask.execute` and `Compaction.commit` pass JSON between them, so the work splits by credential along the
protocol's own line: plan and commit touch metadata only, and execute moves the bytes under a vended credential. The
alternative, a `LanceOperation.Rewrite` built from `write_fragments` output, is impossible on these tables: they carry
stable row ids, and Lance refuses it with `All fragments must have row ids`.

**A vended credential uses the `aws_`-prefixed storage-option spellings.** With the bare spellings, object_store blends
the options with any `AWS_*` variables in the environment and signs with a pair that belongs to neither identity.
Measured with identical options and an identical read: allowed with no `AWS_*` variable set, `403 SignatureDoesNotMatch`
with one, allowed again under the prefixed spellings. No test process carries an ambient `AWS_*` environment, so the
spelling that fails in a pod passes every unit test.
