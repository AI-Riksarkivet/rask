# 0168. The development and CI object store is RustFS; MinIO leaves the repo (2026-10-18)

**Status:** accepted, amended by [ADR 0170](0170-the-catalogs-store-identity-is-its-serviceaccount.md) and
[ADR 0197](0197-maintenance-writes-only-under-a-vend-and-no-workload-holds-a-store-key.md) (the store trusts the cluster's
ServiceAccount issuer, and no workload holds a store user or key) and by
[ADR 0196](0196-an-install-from-git-converges-under-argo-cd.md) (the provisioning hook converges under Argo CD).

Owner: "migrate completely to RustFS and remove all MinIO stuff everywhere".

## Context

- **MinIO's community edition is archived** and ships as source only, with no 2026 security fixes. The version rask ran
  carries GHSA-jjjj-jwhf-8rgr, which lets a session with a restricted policy mint a service account holding its parent's
  full privileges. rask hands session credentials to any authenticated client, which is the advisory's shape.
- **RustFS is GA** and enforces what rask needs, measured on 1.0.3: a session cannot read outside its prefix, write on a
  read session or widen its parent; `If-None-Match: *` and `If-Match` answer 412 with one winner among racing writers; and
  Lance creates and appends through a vended session (`docs/audits/2026-10-18/rustfs-zero-trust.md`).

## Decision

1. **The development store is RustFS, from a local fixture chart** (`deploy/fixtures/rustfs`): one replica of the upstream
   image, pinned by digest, exposing S3 only. The root pair reaches the server as files, never through the environment.
2. **The product chart's store block is vendor-neutral.** `objectStore.*` names whatever S3 the deployment uses: the
   fixture in development, the platform's store in production.
3. **One hook drives RustFS's admin API from rask's own image** (`object-store-provisioning`). It makes the platform
   buckets and writes the policy each ServiceAccount's token is granted, removes what git no longer declares, and exits
   non-zero on a policy the store refuses.
4. **Every CI lane runs RustFS.**

## Considered options

- **The official RustFS Helm chart.** It passes the root credential only through the environment, with no value to change
  that, and always publishes the console port.
- **The RustFS operator.** A pre-release that would add a resource set to keep in step for a one-replica fixture.
- **Keeping MinIO.** Its only recorded advantage was a scoped user's `AssumeRole`, which RustFS answers.

## Consequences

- **The root secret signs STS tokens.** Anyone holding it can forge any session token, and rotating it invalidates every
  outstanding credential. It reaches the store, the development secret store that seeds it and the provisioning hook,
  never a service.
- **Production names the platform's S3.** A real deployment refuses the development store and an empty
  `objectStore.externalEndpoint`. rask provisions nothing there; its operator creates rask's buckets and policies against
  the requirements in the audit above and in `.claude/skills/rask-rustfs`.
- **A policy cannot require a conditional write.** RustFS refuses one naming `s3:if-none-match`, so a write credential can
  overwrite an object in place
  ([ADR 0184](0184-a-committed-file-overwritten-in-place-is-found-by-the-sweep.md)).
- Conditional writes across the nodes of a multi-node store are unmeasured.
