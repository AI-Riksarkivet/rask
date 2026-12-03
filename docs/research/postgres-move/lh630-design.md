# LH-630 (#881): the feed made cheap and bounded, the lineage service removed, a table's lineage drawn

Design for the last row of the lineage spec (#878, ADR 0231). Written 2026-12-01 against `main` at `4aadfbadc`. It
takes the owner's additions to the row (`via_hidden`, 2026-11-30; the feed's cost and the five small fixes, 2026-12-01)
and the measurements recorded on #881.

## Change 1: the feed is cheap and bounded

Measured (#881, 2026-12-01): a page of 500 costs 577 ms offline, of which reading the stream one message at a time is
408 ms (501 round trips, a quarter of it decoding on the event loop), signature checks 124 ms and the OpenFGA batch
about 160 ms more for a judged reader; eight followers paging 500 each slowed a commit by 60% and an unrelated read
from 37 ms to 2.2 s, and a second replica did not bound them.

1. **One batched read a page.** `Bus.read` asks the stream for the page in one batched direct get
   (`$JS.API.DIRECT.GET.<stream>` with `{"seq", "next_by_subj", "batch"}`, answered as one message per stored message
   with `Nats-Sequence`, `Nats-Num-Pending` and `Nats-Last-Sequence` headers and ended by a `204 EOB` status; measured
   on nats-server 2.15.2: 500 messages in 10 ms against 403 ms). The page's first sequence, its gap and its end are
   read from those headers, so `StreamPage` and `reset` keep their meaning. The control poll and the follow use the
   same read. The catalog's bus user is granted `$JS.API.DIRECT.GET.LINEAGE` (and `.CATALOG_CONTROL` where it follows
   that stream), the same streams it already reads with `MSG.GET`; the grant it no longer uses is withdrawn. A direct get
   may be answered by a stream replica that lags the leader by the last few messages: a page then ends early, and the
   next page reads them; nothing is skipped, since the cursor is the last sequence read.
2. **Each event is verified once per replica.** A bounded cache (by event id and the SHA-256 of its signature) keeps
   the verdict of an event that verified or was refused; an event whose signer's keys could not be read is not cached,
   so it is judged again once they can be. Bounded to the stream's size at the chart's retention order of magnitude
   (a setting, default 10,000 entries).
3. **The filter runs first.** A `table` or `namespace` filter is applied to what a message names before its signature
   is checked and before OpenFGA is asked, so a follower of a quiet table pays only for the read.
4. **A seat limit.** The feed takes a seat in the catalog's load shed, a limit of its own (`catalog.commitFeed.maxConcurrentPages`,
   default 4), separate from the bulk writes' seats; a page past it answers 429 with `Retry-After` and is counted.
5. **The five fixes.** A catalog with no bus answers the feed 503 code 17 (it cannot say where a stream is); a page
   that answers `reset` is counted under its own outcome; an event that does not parse or is refused is counted once
   a replica (on its first verdict, as the cache holds it), not once a follower; `docs/COMMIT-EVENTS.md` says that a
   caller holding no grant still sees the cursor move; OpenFGA's CPU request in the chart is raised so a burst of
   batch checks is not refused at its deadline (measured: 52 batches answered `deadline_exceeded` at a 50m request).
6. **`via_hidden`** (owner, 2026-11-30). In the upstream and downstream answers, a table reached only through a table
   the reader may not see carries `via_hidden: true`; nothing of the hidden table (uuid, name, count) is disclosed. Such
   a table carries no `depth` (`null`), since its depth would count the hidden tables between; one also reached through
   visible tables is not marked and keeps the depth of that path.

Closes when: the same live measurement repeated (a page of 500 at about a third of its cost; a commit and an unrelated
read beside eight followers near their lone times, the followers past the limit refused 429), and the five fixes and
`via_hidden` each pinned by a test.

## Change 2: the lakehouse runs no lineage service

Everything that exists only for it is deleted (#881's list). Two parts need a decision, made here:

- **Maintenance's own events are sent once** (owner, 2026-12-03: "Send once, count a loss"). Maintenance publishes
  each run report (`expire_versions`, COMPLETE or FAIL) once, signed as today. A report the bus does not take is lost,
  counted on a counter of maintenance's own, with an alert, and logged; the run itself stays recorded on `lance.audit`
  and its failures keep paging on the maintenance metrics. The object-store outbox goes whole: `lakehouse.events.outbox`
  and its metrics, the `_lineage_outbox` prefix, its alerts, maintenance's store statements for it and its setting.
  Why not resend: nothing inside the lakehouse reads these reports (maintenance's own lane passes over
  `expire_versions`, provenance records only the catalog's commits, and the reconciler covers Lance versions, of which
  an expiry announces none), so a store of their own, a relay and three alerts kept a guarantee no reader used. It is
  how maintenance already announces a purge. The reference catalogs send no event for a background job (one keeps the
  outcome as a row served per table) or send once and never resend (`lh630-plan-vs-references.md` § 6 to § 8). ADR
  0230 §7's "events are not sent best effort" stays true of what it was written for: the catalog's commit and
  governance events, which are rows it owes.
- **The provenance namespace.** Its boot task, writers, policy, signing-gate exemption, `is_unannounced` rule and every
  setting naming it go. An estate created before this change keeps the namespace's rows and tables as data nobody
  reads; they are test data and are dropped by hand on the dev estate after the deploy, through the catalog's doors.

Also deleted: lineage's estate roles in the declaration (`decider`, `governance_prober`), the Marquez fixture and image,
lineage's OpenAPI document and the console's lineage client and parked-deliveries panel, the chart's lineage parts, and
every test, document, skill, alert and dashboard that names them. The removal test: `scripts/lakehouse_names_no_client.py`,
`make lint-imports`, the vulture gate.

## Change 3: a table's lineage on its page

A `lineage` tab on the table's page draws its upstream and downstream from the catalog's doors with the console's
graph views (`lib/flow`: `layout`, `GraphCanvas`), each step labelled with its commit's job, run and time, a table that no
longer stands drawn as such, a table reached through a hidden one drawn with a broken edge (`via_hidden`), and a line
saying the picture is incomplete when `complete` is false. Walked in a browser on the deployed app.

## The four facts

GitOps: the seat limit, the cache size and OpenFGA's resources are chart values; maintenance's repair rides its
existing schedule. Cloud native: one workload fewer (lineage) and one fixture fewer (Marquez); no new workload.
Lance-namespace/table-idiomatic: the provenance namespace, the last Lance tables the lakehouse wrote for itself, goes.
Zero trust: one service account, bus user, store policy and secret fewer; the catalog's new bus grant reads the same two
streams it already reads; every lineage answer is still judged per table.
