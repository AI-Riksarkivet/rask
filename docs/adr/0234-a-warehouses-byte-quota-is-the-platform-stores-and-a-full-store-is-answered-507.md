# 0234. A warehouse's byte quota is the platform store's, and a full store is answered 507 (2026-12-07)

**Status:** accepted. Source: the owner's decisions of 2026-11-26 ("The store's quota; not planned", on #171 LH-074)
and of 2026-12-07 ("507 Insufficient Storage"), the second taken on a measurement of RustFS 1.0.3. Settles what
[ADR 0067](0067-the-three-mesh-headers-stay-in-the-spec-document-and-the.md) left open (where a byte quota would live
if one landed).

## Context

LH-074 asked for a byte quota per warehouse, enforced by the catalog. Three things stand against building it:

- **The lakehouse counts no bytes.** ADR 0198 removed the stored per-table results and the per-bucket storage totals
  the row built on; a quota would bring back a counter the catalog must keep exact across every writer.
- **Most bytes never pass the catalog.** A client writes its data files to the store on the credential the catalog
  vends and asks the catalog only to commit. A count taken at the catalog's doors sees those bytes after they are
  written, so it could refuse the commit and never the write.
- **A warehouse is one bucket, and the store already enforces a quota on a bucket** where the bytes land, for every
  writer, with no window. The spec defines none: `quota`, `max_bytes`, `storage limit` and `capacity` appear nowhere in
  `lance_docs/` (ADR 0067), and Lakekeeper, Polaris and Gravitino define none either.

Measured 2026-12-07 on RustFS 1.0.3 (a throwaway server through Dagger, a bucket with a 1 MiB hard quota set at the
admin API's `PUT /rustfs/admin/v3/quota/<bucket>`):

- A `PutObject` past the quota is refused 400, code `InvalidRequest`, message "Bucket quota exceeded. Current usage:
  N bytes, limit: M bytes". The refused object is not stored.
- A store booted seconds before refuses every write to the bucket 503, code `ServiceUnavailable`, "Bucket quota check
  temporarily unavailable, please retry", until its scanner has the bucket's usage: RustFS fails closed
  (`rustfs/src/app/object/shared.rs` at 1.0.3). The catalog already reads that as an outage and answers its 503.
- pylance 15.0.0 raises it as an `OSError` whose text carries the store's status line and body (`LanceError(IO): single
  PUT of … failed … Server returned non-2xx status code: 400 Bad Request: … Bucket quota exceeded …`).
- The catalog answered such a failure 500 with code 18 and logged it at ERROR with a traceback, as a crash: its
  store-failure reading recognises an outage (no answer, a 5xx, a 429, a `RequestTimeout`) and leaves every other 4xx
  the fault it arrived as.

Judged by the four facts, a quota at the store meets all four: it is declared where the platform declares its buckets
(GitOps), it is the platform's service doing its own job (cloud native), it changes nothing about how a table is read
or written (Lance-idiomatic), and the store refuses what was not granted, for every credential (zero trust). A count in
the catalog would break the last: a writer on a vended credential could exceed it.

## Decision

1. **The lakehouse sets and counts no quota.** A platform that wants a warehouse capped sets a hard quota on its
   bucket. No door, record, metric or chart value of the lakehouse names one.
2. **A write the store refuses at its quota is answered 507**, with the spec's code 17, a detail naming the
   warehouse's store quota, and no `Retry-After` (`lakehouse.problems.ns_errors.store_full`). It is recorded once at
   WARN as `object_store_full`, with the store's own text in the log only, and never as a crash. 507 is the status a
   quota refusal carries (RFC 4331 §6); the spec lists `5XX` among every operation's responses and has no code for a
   full store, so the answer carries 17, the nearest it has: a valid, authorized request the service could not
   complete. Nothing about the caller's grants is at fault, which is why it is not 403.
3. **The failure is recognised by the store's words** (`lakehouse.storage.outage.reads_as_store_full`), read on the
   failure and each cause beneath it, wherever an outage is recognised: the app factory's layer, the domain handler
   for a door that reported the write as its own 500, and the last handler. The words recognised are the ones
   measured, RustFS's. A platform on another store adds that store's, measured.

## Consequences

- A client that writes through the catalog's own doors (`InsertIntoTable`, `MergeInsertIntoTable`, `CreateTable` with
  rows) to a full warehouse reads 507 and a sentence it can act on. A client writing on a vended credential reads the
  store's own refusal, which the catalog never sees.
- 507 is a 5xx, so the error-ratio rule in `deploy/alerting/rules.yml` counts it. A warehouse at its quota refuses
  every write through the doors until bytes are removed or the quota is raised, and an operator should hear of that;
  the record to read is `object_store_full`.
- Reclaiming bytes stays maintenance's and the trash's: a drop frees nothing until its purge, and old versions free
  nothing until a cleanup. Whether the store accepts a delete on a bucket over its quota was not measured.
- Held by `tests/integration/test_one_lance_service_assembly.py` (the answer, for both apps, bare and as a door's
  cause) and, on a real RustFS in the `rustfs-provisioning` lane, by
  `tests/e2e-py/test_a_bucket_at_its_quota_refuses_a_write_in_words_the_lakehouse_reads.py` (the store's words).
