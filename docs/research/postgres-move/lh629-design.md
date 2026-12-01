# LH-629 (#880): the commit feed is a catalog door

Design for the second row of the lineage spec (#878, ADR 0231). Written 2026-11-30 against `main` at `6737197aa`.
It copies the control events poll (ADR 0216) and builds on the rows of #879 (`lh628-design.md`).

## What the row must hold

1. A pipeline or the console follows new commits through the catalog: a cursor, a bounded page, `reset` when the
   stream no longer holds what follows the cursor. Any replica answers any cursor.
2. Each event is judged per table at the read. An account holding the estate's event-feed relation reads every event.
3. An event is served as it was signed: the CloudEvents envelope with the OpenLineage event inside, unchanged.
4. The commit reconciler decides whether a version was announced from the catalog's own rows and reads no Lance table.
5. Everything that reads lineage's `/events` moves, and lineage's feed doors are deleted. No dual path.

## The door

`GET /management/v1/commit-events`, in the catalog, beside the control poll (`/management/v1/events`).

| Parameter | Meaning |
| --- | --- |
| `since` | the last cursor the caller stored. Omitted, the page is the newest `limit` messages (a new follower's baseline). `0` reads from the oldest message the stream still holds, which is how a follower reads everything retained |
| `limit` | 1 to 500, default 100: the most stream messages one call reads |
| `table` | a table id; only events naming that table's uuid |
| `namespace` | a namespace id; only events naming a table in that namespace (its uuid) |

Answer `CommitEvents`: `events` (each `seq`, the stream's sequence, and `event`, the envelope as published), `cursor`,
`reset`. The caller passes `cursor` back as `since`. `reset` is the stream's own gap (`StreamPage.gap`): retention
removed what followed the cursor, or the stream was made again.

**One page is one read of the stream.** `Bus.read("LINEAGE", topic, after=since, limit=limit)`: one request for the
subject's last message and one a message after the cursor, at most `limit`. The cursor moves to the last message
read, served or not, so a page that served nothing still moves it, and a filtered follower of a quiet table costs the
same as any other. A caller at the head costs one request. The catalog's bus user already holds
`$JS.API.STREAM.MSG.GET.LINEAGE` (its publish read-back), which is all the read needs; no grant is added.

**What a message must be to be served**, in this order:

1. It parses as a structured CloudEvent whose `data` is an OpenLineage run or dataset event. Otherwise it is passed
   over.
2. Its signature verifies under the signature doors' rule (`lakehouse.events.signature_doors`, the rule lineage's intake
   and maintenance's lane already apply), against the published keys of the signers the estate lists. A refused event
   is passed over; one whose signers' keys cannot be read yet ends the page before it, so it is served once they can
   be, as the control poll does.
3. The caller may see it. The tables an event names are every `rask_lance.tableUuid` on its outputs, its inputs and its
   `dataset` (`lakehouse.events.lineage_events.dataset_uuids`). The caller is served the event when it holds
   `can_get_metadata` on every one of them, asked in one batch a page over the page's distinct uuids. An event naming
   no table is served to nobody but the event-feed account. This is the rule lineage's feed applies today. An event in
   which any dataset (an output, an input, `dataset`) carries no table uuid is served only to the event-feed account,
   since no grant can be asked about that dataset, and is counted under its own outcome (`unidentified`).
4. It matches the filters. `table` and `namespace` are resolved once a request to a uuid through the request's
   `Resolver` (a name the caller may not see is refused as any absent name is); an event matches when a table it names
   has that table uuid, or that `namespaceUuid`.

**What the event-feed account is served.** Whole events, as every reader is: the output's schema facet and its
storage location among them. Lineage's projection door served that account a cut of each event (the run, its state,
the author and lance facets, the output names). ADR 0231 gives the account to a client's lineage tool, which needs the
OpenLineage event whole, so the cut is not kept; `docs/COMMIT-EVENTS.md`, the model's comment on `event_reader` and ADR
0231 say that granting `event_reader` now discloses every table's schema and location on the estate.

**Who asks.** Any authenticated caller: the per-event rule above is the whole decision, and a caller holding nothing
is answered pages of no events. A caller holding `can_read_event_feed` on the estate root (the estate's owner, and an
account granted `event_reader`) is served every event that passes 1 and 2, with no per-table judging; the filters
still apply. The door asks that relation once a request. With authorization off every event is served.

**Audit.** A page that served an event or reset writes one audit record (the action the control poll uses, with the
door's name, the count served and `reset`); an empty page writes none.

**When the feed cannot be read.** A bus that does not answer is 503 code 17 with `Retry-After`, counted on
`catalog.commit_feed.unreadable`; alert `CatalogCommitFeedUnreadable` (`increase(...[15m]) > 0` for 15 m, warning)
with its promtool test. Pages served and events served, passed over (by reason: unparseable, refused) and hidden are
counted on `catalog.commit_feed.events` by outcome.

## The reconciler reads the catalog's rows

`FeedReading`, `_feed_location` and the read of `lance_catalog$provenance$events` are deleted. A version of an
announced operation counts as announced when `rask.provenance` holds its row (table uuid, ref, incarnation, version):
that row is written in the transaction that owes the event (`OwedPublisher.owe`), by the path that publishes with no
row by design (`direct`), and by this reconciler's own re-announcement. One query a table read gives the pass every
recorded `(ref, incarnation, version)` of that table committed inside the horizon; `scan_ref` asks that set where it
asked the feed. Everything else in the judgement stays: the grace, the horizon (a version older than it is not
announced again), the recorded author, the marks, the pending entries, the counters.

What this changes:

- The reconciler runs whether or not a provenance namespace or a lineage service exists (the `skipped` branch for a
  missing feed goes).
- A commit whose event was published with no row (the database failed right after the commit) has no `provenance` row,
  so the pass announces it again: it writes the owed row and the provenance, which closes #879's stated gap. The stream
  then holds that event twice under one id when the first publish is outside the duplicate window. A follower already
  sees at-least-once delivery and identifies an event by its id; `docs/COMMIT-EVENTS.md` says so.
- A row whose event was refused counts as announced: the refusal is the refused-events door's and its alert's, not a
  version to announce again every tick.
- The render's check that the horizon is shorter than the feed's retention compares it with `nats.streamMaxAgeSeconds`.

## #879's three defects, fixed here

1. **A commit's link names the inputs its door declared.** The door hands the uuids its `Resolver` judged
   (`write_doors.declared_inputs`) to the announcement, and `provenance_commit` builds the commit's inputs from them, so
   an input renamed or dropped between the judgement and the read after the commit is still linked. The reconciler,
   which has only names from the version's transaction properties, keeps resolving by name.
2. **The version-provenance lookup** answers a branch in the incarnation it has now: the door reads the branch's live
   identifier off the table's own branch listing (`''` on main), off the event loop, and the lookup is one read by the
   full key `(table_uuid, ref, incarnation, version)`. A branch created again with no commit yet answers no version of
   the dead incarnation, and a branch the table does not list is the spec's typed branch-not-found.
3. **A provenance write that fails where an event is published with no row** is counted
   (`catalog.provenance.unrecorded`), not only logged.

## What goes, and what moves

- **Deleted in lineage:** `GET /events`, `GET /events/projection`, their models, `require_event_feed_reader`, the
  dataset filter where nothing else uses it, their tests, the chart route path `/api/lineage/events`. Lineage keeps its
  intake, its Lance tables, its forwarder and its parked-delivery doors until #881.
- **Console:** the home page's recent commits, the workbench's events panel and the live pulse read the catalog's door
  through the catalog's generated types. A row's type, time, job, author and outputs are read from the envelope. The
  lineage client keeps only the parked-delivery calls.
- **Live suites and scripts:** `tests/e2e-py/byo_scenario.py` (`feed_start`, `follow`, `read_forward`),
  `correctness.py` and every module that GETs lineage's `/events`; `scripts/governance_demo.py`; the Makefile's
  readiness probe.
- **Not in the feed any more:** an event a producer posts to lineage's HTTP intake and lineage never publishes. The
  catalog serves what is on the commit topic. ADR 0231 removes that intake in #881.
- **Documents:** `docs/COMMIT-EVENTS.md` (the call, the cursor rule, what you can see, delivery, the event-feed
  account), `docs/API.md`, `docs/LINEAGE.md`, the runbooks, the three skills that name the feed.

## Changes, in order

Each is built with failing tests first, reviewed, deployed and read back before the next starts.

1. **The door and the reconciler.** The feed door with its counters, alert and OpenAPI; the reconciler on the catalog's
   rows; the three defects. Lineage's feed still answers; nothing reads the new door yet.
2. **Everything moves.** The console, the live suites, the scripts and the documents read the catalog's door; lineage's
   feed doors and their route are deleted. The workbench is told before this deploys and after.

## Tests

One seam: the catalog's doors over HTTP on a real Postgres, a real OpenFGA and moto, with the real `BusEmitter` on a
`BusDouble` (whose `read` already implements the stream's page and gap). The stream's own behaviour is the `nats_auth`
lane's: it gains a read of the LINEAGE stream by sequence as the `catalog` user.

| Clause | Test |
| --- | --- |
| a commit is served to a reader of its table, run and inputs and parent facet unchanged | one flow: a declared write, read at the feed, the envelope compared with what the bus took |
| no grant, not served; a revoked grant at the next read | two readers, then a revoke |
| filters; a page that served nothing moves the cursor | table and namespace filters over interleaved commits |
| `reset` past retention | `BusDouble.expire_through` |
| any replica answers any cursor | two apps on one bus, as the control poll's test |
| the event-feed account reads every event | an `event_reader` and an event naming a table it holds nothing on |
| a forged event is passed over; unreadable keys end the page | as the control poll's test, on the commit topic |
| a lost announcement is announced once, decided without the provenance namespace | `test_a_commit_whose_announcement_was_lost_is_announced_once.py`, run with no lineage app and no provenance namespace |
| the alert fires | promtool |
| the three defects | a rename between judgement and record (staged at the door's emit); a recreated branch's version; the counter |
| the console's views update from the catalog's door | the console's Playwright suite, its mock upstream moved |

## The four facts

GitOps: no new object, value or grant; the stream and its retention are the chart's. Cloud native: no new workload;
the feed and the lineage reads scale with catalog replicas, apart from nothing else, since any replica answers.
Lance-namespace/table-idiomatic: the feed serves the catalog's own announcements of Lance commits. Zero trust: every
event is verified and judged per table at the read, a revoked grant takes effect at the next read, and the read-all
relation is one named rung on the estate root.
