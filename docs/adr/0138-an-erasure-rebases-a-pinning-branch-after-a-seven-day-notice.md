# 0138. An erasure releases a pinning branch or tag after a seven-day notice (2026-10-10)

**Status:** accepted, amended by [ADR 0163](0163-an-erasure-is-an-obligation-a-job-fulfils-and-the-catalog-verifies.md)
(a verification sends the notice, once every head is clean) and by
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (the pending release is a row).

## Context

In Lance a branch is a shallow clone inside the table with a ref recording its fork point
(`lance_docs/lance/format/table/branch_tag.md`). Cleanup never deletes files a branch still references, and a tagged
version is exempt from it until the tag is deleted (`lance_docs/lance/guide/tags_and_branches.md`). So when a subject is
erased from main, a branch whose parent version, or a tag whose version, still holds the subject keeps it readable, and
the people who would have to act on it are not told.

## Decision

- **Notify first.** An erasure that finds a pinning branch or tag emits a targeted control event to the requester and the
  table's owners, naming the ref and the deadline.
- **Then release, always.** When the grace period ends, a pinning tag is deleted, and a pinning branch is deleted and
  recreated at main's clean head. A branch has no update operation
  (`lance_docs/ns_catalog/namespace/operations/index.md`), so delete and recreate is its only release.
- **Descendants go with it.** Lance refuses to delete a branch another was forked from. The notice names every
  descendant; at the deadline the subtree is deleted leaf first and recreated top down. The descendants' own commits are
  lost, and their owners have the same grace period to copy work out.
- **The grace period is 7 days by default**, a catalog chart value. GDPR asks for erasure without undue delay and within
  a month, and a week leaves margin. The erasure report and the notice both show the deadline.
- **No override.** No door cancels or extends the release: an erasure that can be blocked is not an erasure. Deletion
  protection does not guard tag or branch deletes ([ADR 0150](0150-protection-guards-deletion-not-history-reclaim.md)),
  so a protected table is released too.

A tag could be moved to the clean head instead, which keeps its name. The owner chose deletion.

## Consequences

The erased bytes leave storage only after all of the following, and the erasure report states that bound, not only the
grace period:

- every pin is released;
- compaction rewrites the fragments that held the subject, since a delete is a deletion file over an unchanged data file
  (`lance_docs/lance/format/table/index.md`);
- every index over an erased column is dropped or rebuilt after the delete. Compaction does not rewrite every index on a
  table with stable row ids (measured on pylance 14.0.3: a BITMAP segment keeps the subject's key). The job drops an
  index before it compacts, because on a branch that inherited a BTREE index the compaction commits an index no reader
  can open;
- the delete's own version is superseded and cleaned up, since its transaction file and manifest carry the predicate.

Until cleanup runs, restoring a retained earlier version brings the rows back, so restore stays a high-privilege door.

Bytes outside the branch and tag model need their own handling. Lance never reclaims an external-URI blob, so an erasure
over one deletes the object itself or reports it as a residual, and a shallow clone shares its source's files, so an
erasure accounts for every clone of the table.
