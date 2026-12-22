# 0100. An erasure is verified on bytes: index segments, held surfaces and the branch copy cap (LH-263, 2026-10-05)

**Status:** accepted, amended by [ADR 0163](0163-an-erasure-is-an-obligation-a-job-fulfils-and-the-catalog-verifies.md) (the
user's job deletes, compacts and rebuilds indexes, so the rewrite and the branch copy cap this record set are gone; the
catalog verifies).

**Problem.** An erasure can read clean while the subject is still on storage. A filter finds no row, and yet an index
segment keeps the subject's key through compaction and version cleanup, an external blob survives the delete, and a row
written through a MemWAL shard sits in `_mem_wal/`.

**Decision.** An erasure is complete only when the bytes are proved clean.

- **An index segment is proved by provenance.** A clean read of the data proves nothing about a segment, because
  compaction moves a segment onto the rewritten fragments and keeps the deleted row's key, and merging segments carries it
  on. A segment counts as clean only when a retained commit built it fresh over data that reads clean. A version that keeps
  any other segment is a residual, named with what keeps it.
- **Deleted rows count.** A data file holding the subject behind a deletion vector still holds the subject.
- **What lies outside the table's own files is reported and never touched.** External payloads, data files under a data
  base and MemWAL objects are named as `held` surfaces, and the erasure is not complete while they stand. They are read
  from every retained version of every ref before anything is reclaimed, since a subject is usually deleted before it is
  erased.

**Cost.** A segment whose creating commit has been reclaimed has no provenance left to read, so its version stays a residual
even if it never held the subject. A payload that only an already reclaimed version pointed at is beyond what the table
records.
