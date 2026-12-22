# 0198. Maintenance is driven by commits, and a clone keeps its source by a tag (2026-11-08)

**Status:** accepted, amended by
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (a clone's ending, a table's due record and the trash are
rows) and by [ADR 0238](0238-each-tables-orphan-check-deletes-the-residue-above-its-listing-floor.md) (an orphan check deletes the
residue above its listing floor and raises no floor). Every service is on the bus as the worker is
([ADR 0207](0207-the-lakehouse-runs-no-dapr-and-each-pod-asks-the-bus-for-a-session.md)).

## Context

The catalog sees every commit: a stock client commits through `version/create`
([ADR 0157](0157-stock-clients-commit-through-managed-versioning.md)) and no vend can write a final manifest. A sweep that walks
every table on a clock pays for the estate's size whatever changed, runs on one replica, and blocks what depends on its result
when it stops.

A shallow clone is a dataset of its own whose manifest names the source's files. The source records nothing of it
(`lance_docs/lance/format/table/transaction.md` § Clone), so the source's cleanup breaks the clone unless something retains what
it reads, "such as a source tag" (`lance_docs/lance/format/table/blob.md`).

## Decision

1. **A registered clone keeps its source by a Lance tag.** A clone enters the estate only through `RegisterTable`, whose door
   reads the base paths it names.
   - The door tags each source version the clone reads through, a source's own sources included, since a clone of a clone reads
     the first source's files where they are. It asks `can_read_data` and then `can_create_tag` on each, in the order the clone
     reads through them: a caller who may move a tag is not thereby a reader.
   - The clone's base record keeps the version and branch each source is pinned at, because the clone's own expiry removes the
     transaction that names them.
   - A clone never registered keeps its own tag through the tag door, as Lance's contract asks.
   - **Every door that ends a clone files the clone's ending before it removes the clone's row**, then releases the tags. What a
     stopped door left is finished by the catalog, on its own reads, when maintenance's hourly audit asks. It never releases a
     hold of a clone that stands. A registration at a location whose ending is unfinished is refused 409 code 14, because
     adopting the ending could delete the tags the new clone has just taken.
2. **Work is queued where the catalog already sees it.** A commit's announcement holds one follow-up for its table, five minutes
   out by default, so a burst makes one pass, and each pass schedules the table's next one.
   - The work is a JetStream work queue that any number of worker replicas consume, with one task per table at most.
   - A pass holds a claim on its table, renewed with its heartbeat, so two passes of one table never overlap. A replica whose
     heartbeats the bus stops answering ends itself before its lease runs out, because a pass is a thread nothing can stop.
   - An hourly audit, which opens no table, queues what lost its schedule. A daily scan walks storage and purges the trash. Each
     kind of task has a time bound of its own, since the audit and the scan grow with the estate and a pass does not.
3. **An overwrite in place is caught from the store's change notifications.** A write under a table brings its pass forward, and
   the pass checks every recorded file
   ([ADR 0184](0184-a-committed-file-overwritten-in-place-is-found-by-the-sweep.md)) against one listing. An event is a hint: the
   table's daily pass backs it up.
4. **The store's operator configures its bucket events**, as it configures versioning. A production install attests it, and the
   audit reports a governed bucket whose configuration is missing or unreadable. The answer proves the configuration, not the
   delivery.
5. **Maintenance is one process, the worker**, which talks to the bus itself and serves no API but its probes. It creates no
   stream or consumer; the chart's stream Job declares them.
6. **The times are NATS message schedules**: each table's next pass, a commit's follow-up, an orphan check, the audit and the
   scan.
7. **Each table's orphan check is a task of its own**, on an interval that starts at a day and doubles while the check finds
   nothing, up to `maintenance.orphanCheck.ceilingDays` (30). A table with branches, an unsupported feature flag or files through
   a base is excluded, since the check subtracts the main branch's references from a listing.
8. **The trash purge is gated by the drift report only.** An orphan file elsewhere says nothing about a trashed table's bytes,
   which the purge deletes only under the trashed location and never at one a live table holds.

## Consequences

- Maintenance's cost follows the estate's change and it scales out by replicas. What bounds it is how long a pass runs, never the
  queue. An idle table costs about one request an hour and one pass a day.
- A stopped replica blocks no compaction.
- A pass reads each retained version's manifest, because Lance's own count is what tells how much a cleanup would delete.
- A bus outage longer than the ack wait restarts each replica that was mid-pass.
- `MaintenanceQueueStalled` pages when tasks wait and nobody pulls, and `MaintenanceTaskAging` when one waits six hours. A task
  the stream drops at its maximum age is counted nowhere, and the audit queues its table again.
- A door that stalls past its lease while ending a clone can be overtaken by the finish.

## Considered options

- **Let a drop take the table's history hold:** a drop refused while maintenance cleans costs more than one cleanup under the
  table's own policy.
- **Derive the reclaimable count from a listing of `_versions/`:** it would replace Lance's own answer, which counts exactly what
  cleanup deletes.
- **A worker framework (FastStream, taskiq-nats):** neither binds an existing consumer nor sends the in-progress heartbeat.
