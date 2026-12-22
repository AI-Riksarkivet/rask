# 0196. An install from git converges under Argo CD, and a changed input converges on the next sync (2026-11-07)

**Status:** accepted. The release's own grants are converged by the catalog
([ADR 0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md)).

## Context

Argo CD is the one GitOps reconciler rask targets (owner). It renders the chart with `helm template`, so every sync is an install
at revision 1 and `lookup` answers nothing. Helm's `pre-upgrade` becomes PreSync, which runs before the sync applies anything, so
a hook there that waits for an object of the same release never finishes. Argo CD leaves hooks out of the state it compares.

## Decision

1. **Every bootstrap Job is an Argo CD hook in the phase it belongs to** (`lance.reconciledJob`): what the release needs runs in
   `Sync`, and what prunes the previous one in `PostSync`. Each is recreated by the next sync. No sync wave orders them, because a
   Job mounts secrets that come from a store the same release may seed, so a gate before those would hold the first sync. Each
   Job's own wait orders it.
2. **A changed hook input is a change Argo CD sees.** `<release>-bootstrap-inputs` is a tracked ConfigMap holding, per bootstrap
   template, a digest of its Jobs' specs.
3. **Every declared stream and durable consumer converges in place.** The stream Job creates each from its whole declared config
   or edits it to that config, and fails with the server's reason where the bus refuses the edit. Its retire phase removes each
   consumer carrying this release's mark that git no longer declares, once no pod of the previous revision is left to pull it.
4. **An autoscaled Deployment renders no `replicas`**, so the autoscaler owns the count.
5. **Git names every image an estate runs.** The dev estate's pins are committed (`deploy/values-live-pins.yaml`), a released
   chart pins its image by digest, and a real deployment is refused a first-party image at the `dev` tag.
6. **Each development credential is a generated Secret of its own**, created once and kept, so a credential added later is
   generated and the others are never generated again.

## Consequences

- An install from git under Argo CD reaches Ready with no hand step, and a changed value converges on the next sync. The GitOps
  lane installs Argo CD on an empty k3s and checks both.
- Every sync runs every bootstrap Job again. Each is idempotent, so a sync of an unchanged estate changes nothing.
- Production provisioning (the store's policies, the bus's permissions, the signing pairs) is applied by the platform's operator
  and attested in values. No reconciler of rask's does it: one that did would hold the platform store's admin credential, the bus
  account's signing key and write access to the secret store.
