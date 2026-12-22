# 0089. A warehouse in another object store is refused until its credential is consumed (LH-205, 2026-10-05)

**Status:** accepted.

**Problem.** The catalog signs for the estate's store. A warehouse record may name its own `endpoint`, but no request sets
a credential for it and nothing reads one. Opening such a warehouse would sign with the estate's identity toward a host a
project admin chose.

**Decision.** An endpoint other than the estate's is refused 400 at create, and a record that names one is refused 406 at
every operation that would reach its store. Deleting the record touches no store and stays open. The estate's endpoint is
`LANCE_S3_ENDPOINT`, compared after normalisation (`catalog.core.store_endpoint`): scheme and host case, a default port
and a trailing slash or dot are spelling, while userinfo, a query, a fragment or a bad port make it another store.

Lakekeeper draws the same line at the same door: it validates a warehouse's storage credential at create.

**What lifts it.** Consuming a warehouse's credential end to end, through Lance's per-base options
(`lance_docs/lance/guide/object_store.md`), read under the catalog's own login to the secret store.
