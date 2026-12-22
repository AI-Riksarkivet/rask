# 0019. FEATURE-GAP §1 (serving) — blob serving is a governed proxy, not presigned URLs

**Status:** accepted, amended by [ADR 0094](0094-an-external-blob-base-is-authorized-per-table-and-per.md) (which external
pointers a table may hold is approved per base and warehouse, not by one switch).

**Decision.** A consumer with no storage credential, such as a browser or a notebook, reads blob bytes through the
catalog: `GET /management/v1/table/{id}/blobs?column=&row=[&version=]`, judged at the reader tier (`can_read_data`) as
`/query` is. It honours a `Range` request (RFC 9110): only the window asked for is read from storage and answered 206
with `Content-Range`, or 416 when no byte of it exists.

**Rationale.** A presigned URL answers without an authorization check until it expires, for exactly the bytes that matter
most. Range support is what keeps a proxy usable for a large blob: a viewer reads a window, not the object.
