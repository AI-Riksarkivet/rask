# 0234. A warehouse's byte quota is the platform store's, and a full store is answered 507 (2026-12-07)

**Status:** accepted. Settles what [ADR 0067](0067-the-three-mesh-headers-stay-in-the-spec-document-and-the.md) left open: where a
byte quota lives.

## Context

A byte quota per warehouse could be counted by the catalog or enforced by the store. Three things stand against the catalog:

- **The lakehouse counts no bytes** ([ADR 0198](0198-maintenance-is-driven-by-commits-and-a-clone-keeps-its-source-by-a-tag.md)). A quota needs a
  counter kept exact across every writer.
- **Most bytes never pass the catalog.** A client writes its data files on the credential the catalog vends and asks the catalog only
  to commit, so a count at the doors could refuse the commit and never the write.
- **A warehouse is one bucket, and the store enforces a quota on a bucket** where the bytes land, for every writer. The spec defines
  no quota.

RustFS refuses a write past a bucket's quota 400 `InvalidRequest`, "Bucket quota exceeded", and stores nothing (measured on 1.0.3).
Read as any other 4xx from the store, that is a crash in the catalog's log and a 500 to the caller.

## Decision

1. **The lakehouse sets and counts no quota.** A platform that wants a warehouse capped sets a hard quota on its bucket.
2. **A write the store refuses at its quota is answered 507**, with the spec's code 17, a detail naming the warehouse's store quota,
   and no `Retry-After`. It is logged once at WARN as `object_store_full`, with the store's own text in the log only. 507 is the status
   a quota refusal carries (RFC 4331 §6). The spec has no code for a full store, and 17 is the nearest: a valid, authorized request
   the service could not complete. Nothing about the caller's grants is at fault, so it is not 403.
3. **The failure is recognised by the store's words** (`lakehouse.storage.outage.reads_as_store_full`), wherever an outage is
   recognised. The words are RustFS's, as measured. A platform on another store adds that store's.

## Consequences

- A client writing through the catalog's doors reads 507 and a sentence it can act on. One writing on a vended credential reads the
  store's own refusal, which the catalog never sees.
- 507 counts in the error-ratio alert: a warehouse at its quota refuses every write until bytes go or the quota is raised.
- A drop frees nothing until its purge, and old versions free nothing until a cleanup. Whether the store accepts a delete on a bucket
  over its quota was not measured.
