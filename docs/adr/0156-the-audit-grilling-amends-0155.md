# 0156. Provenance travels in the spec's Context, and one judge decides every write (2026-10-12)

**Status:** accepted, overridden in part. The tag gate (C1) is gone and the platform names no column (C9):
[ADR 0212](0212-publication-goes-and-a-tables-data-contract-is-checked-on-every-commit.md). The judge reads the run rule
and not a tier (C8): [ADR 0211](0211-labels-a-project-defines-replace-tiers-and-the-run-rule-stands-alone.md). The
maintain tier and rewrites (C4, C6) are [ADR 0162](0162-the-lakehouse-builds-nothing-maintenance-decides.md),
[ADR 0163](0163-an-erasure-is-an-obligation-a-job-fulfils-and-the-catalog-verifies.md) and
[ADR 0204](0204-maintenances-commits-are-the-catalogs-and-its-vend-puts-nothing.md). The commit feed (C7) is the catalog's
door: [ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md).

The labels C1 to C9 are kept because code and other records cite them.

## Context

The spec has no field for Lance transaction properties, so provenance needs a channel every client can use. The spec
defines a governed commit, `CreateTableVersion` with `managed_versioning`, which `lance_docs` describes as the hook for
commit validation. Every option was judged by zero trust, cloud native and Lance-idiomatic.

## Decision

- **C2, provenance travels in the spec `Context`** (`header.*` request headers) on every governed write door: the run id,
  the job, and the inputs, each a table, ref and version. The catalog alone stamps them as reserved `rask.*` transaction
  properties, requires `can_read_data` on each named input, and records the link. There is no other channel. Where the
  run rule holds, an operation that cannot carry them is refused unless a catalog door builds the transaction itself.
- **C3, bring-your-own commits go through `CreateTableVersion`.** The spec doors vend the tier the caller's grants
  allow, and there is no bespoke commit door ([ADR 0157](0157-stock-clients-commit-through-managed-versioning.md)).
- **C5, authentication.** Any token verified against the cluster's service-account issuer is a subject
  (`kubernetes~system:serviceaccount:<ns>:<sa>`), and OpenFGA alone authorizes. Writers outside Kubernetes sign in at the
  identity provider with client credentials
  ([ADR 0181](0181-a-dex-client-signed-in-for-itself-is-a-machine-principal.md)).
- **C8, one judge.** Every write door asks one judge (`catalog.core.write_judge`): the rung the route declares, then the
  namespace's run rule. Every non-read route on a table reaches it, with authorization off too.
- **C9, no required column.** A governed row needs no column of the platform's.
- **The edge is the platform's**, routing each `/api/*` prefix straight to its service, which authenticates every request
  itself ([ADR 0165](0165-the-edge-is-the-platforms-gateway-api.md)).
- **`/v1` holds only the spec's operations.** rask's own routes are under `/management/v1`.
