# 0184. A committed file overwritten in place is found by maintenance (2026-10-30)

**Status:** accepted, amended by
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (a commit's files are rows of `rask.committed_files`) and by
[ADR 0198](0198-maintenance-is-driven-by-commits-and-a-clone-keeps-its-source-by-a-tag.md) (a table's own pass re-reads them,
rather than a sweep of the estate).

## Context

A writer's credential may put any object under the paths a commit needs, and a session policy cannot refuse a put over an
existing key. Overwriting a committed data file with one of another size breaks every read, and one of the same size is served
silently.

- Lance requires a published payload to stay immutable and verifies none (`lance_docs/lance/format/table/blob.md`). The manifest
  records sizes and no hash.
- Prevention needs the writer's cooperation. S3 refuses a put naming `If-None-Match: *` over an existing key, and a policy can
  require the header, but stock pylance sends it only on manifests, so requiring it would refuse every stock write.
- Bucket versioning keeps the old version restorable and does not refuse the overwrite.

## Decision

1. **Every catalog commit records what it adds:** each data file, blob sidecar, deletion file, index file and the transaction
   file under the table's root, with the ETag and size the store answers. `version/create` and a door's stamped commit record
   before the finalize. The create door's write of a new table and an unkeyed append commit through Lance's own call and record just after the
   version lands. A failure there is counted and warns (`CommittedFilesUnrecorded`) rather than being answered, since the write
   landed.
2. **Each pass of a table reads every recorded file again.** One the store holds otherwise, or no longer holds while a retained
   version of any ref names it, is counted and pages (`CommittedFileOverwritten`). Lance mints every file name once and cleanup
   deletes only what no retained version references, so no legitimate writer causes either.
3. **A record is forgotten only once no retained version names its files and the store holds none of them.** Absence alone
   forgets nothing, since a file deleted and put again would read as reclaimed and then as new.
4. **No vend reaches a record.** The catalog alone writes them. Maintenance's database role may delete one and insert none.
5. **The platform store keeps object versions,** with a noncurrent-version expiry longer than it takes to answer the page. rask
   names the requirement and checks no store for it.
6. **Prevention is upstream's.** Once Lance writes every file with `If-None-Match: *`, a store policy requiring the header makes
   the overwrite impossible, and this check proves that it is.

## Consequences

- Each commit costs a HEAD per added file, and each pass a HEAD per recorded file.
- **Not covered:** a registered table's files written before its first commit through the catalog; the window between the
  catalog's own write of a file and its read; a file no commit names, which nothing reads; a file named through a base, where no
  vend puts.
- A multipart object's ETag is a change marker, not a content hash. The development store's buckets are unversioned, so a tamper
  there is found and not restorable.
