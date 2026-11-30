# LH-624 (#873): the design of events owed

Written 2026-11-29, before any code, from a map of every place the catalog owes an event today. Decided in ADR 0230 §7
and ADR 0231. This note is the row's working design; what it settles is recorded in ADR 0230's amendment when the row
closes.

## What existed before this row

Three mechanisms, each on the object store:

- **Two outboxes** on the object store, one for control events and one for lineage's. An event is staged after its
  change, published, then dropped; a stage that fails degrades to a plain publish. A relay drains each.
- **Announcement intents** (ADR 0205). About 25 doors file an intent before their change, with evidence a finish can
  judge the change by. Maintenance's hourly audit calls the catalog's finish door, which sends what landed.
- **About 35 control emits with neither**: sent after the change, lost if the process dies in between.

A data commit's announcement has a fourth backstop, the commit reconciler, which this row does not change.

## The table

`rask.events_owed`, one row per event:

| Column | Meaning |
| --- | --- |
| `event_id` (text, `COLLATE "C"`, primary key) | The envelope's id: the message id the stream deduplicates on. |
| `seq` (bigint identity) | Order of writing; the relay's read order. |
| `topic` (text, checked) | `control` or `lineage`. |
| `body` (text) | The signed envelope exactly as it is published. Text, never `jsonb`: a signature covers bytes. |
| `state` (text, checked) | `intended`, `owed`, `sent`, `refused`. |
| `filing` (uuid, null) | Groups the events one door filed for one change. |
| `evidence` (jsonb, null) | What a judge reads to tell whether an `intended` change landed. |
| `owed_at`, `settled_at` (timestamptz) | When it was written; when it was sent or refused. |
| `refusal` (text, null) | Why the bus refused it for good. |

Indexes: the primary key; a partial index on `seq` where `state = 'owed'`; one on `owed_at` where `state = 'intended'`;
one on `seq` where `state = 'refused'` (the refused events door pages by it); one on `settled_at` where `state = 'sent'`
(the prune). Each matches its reader's predicate exactly. Only the catalog's role holds a grant on the table.

## Three kinds of change

1. **The change is a row** (principals, roles, contracts, maintenance policies, projects, warehouses). The event is
   inserted `owed` in the same transaction. The change and its event commit together or not at all: an event that cannot
   be written (the key unresolved past the signing gate, an event its model refuses) fails the transaction.
2. **The change is in OpenFGA or the object store and the door can be judged** (every door that filed an announcement
   intent on the object store). A declared grant is of this kind: its ledger row is written before its tuple, and the
   event announces the tuple. The door inserts its events `intended`, with evidence, and commits before the change. After
   the change it marks them `owed`. A door that dies in between leaves `intended` rows; the relay judges each past its
   lease by its evidence and marks it `owed` or deletes it. A door whose change is also a row (an offboarding, a role's
   end, a project's create and delete, a warehouse's delete) marks its filed event owed inside that change's transaction,
   with the content the change actually had (a warehouse delete's counts), under the filed id.
3. **The change is in OpenFGA or the object store and the door files nothing today** (tags, branches, labels, protection,
   erasure, a data commit). The event is inserted `owed` right after the change. A death between the change and the
   insert loses the event. With the database away the door publishes the event once and holds no copy of it. Each of
   these joins kind 1 when its record becomes a row (#867 to #872); a data commit keeps the commit reconciler.

## Sending

- **The door sends at once.** After its transaction commits, the door publishes the row and marks it `sent`. A failure
  here is not an error of the request: the row stays `owed`.
- **The relay is the backstop**, one catalog timer (`catalog-events-relay`), run by one replica a window, rendered
  whatever `controlEmit` says. It judges `intended` rows past their lease, at most 200 filings a tick and resuming past
  the last one it read, so a filing it leaves holds back none behind it; then it publishes what that marked owed and the
  `owed` rows older than a few seconds in `seq` order, and marks each. It logs a tick only when the tick did something. It holds no transaction across a bus call. A row is never chosen by a cursor, so a row that commits late is
  not skipped: the relay reads by state.
- **Twice is harmless.** The publish carries the row's `event_id` as its message id, and the stream stores one message
  an id within its duplicate window (120 s). The relay runs every few seconds, so a resend falls inside it while the
  database answers. A sent row whose mark the database did not take, while the database stays away longer than the
  window, is published again outside it: a reader keys on `event_id`.
- **One id, one row, one body.** A write under an id a row holds keeps that row, and what any door or the relay
  publishes under the id is the row's own body.
- **No order per object.** An event whose door publish failed is relayed after a later event that published at once,
  so a reader orders an object's events by their own content, not by arrival.
- **Signed when written.** The body is signed with the catalog's key when the row is written, and the door and the
  relay publish the stored envelope through one function. A row cannot be turned into a signed event by whoever can
  insert one.
- **Refused for good.** An event the bus can never take (too large, a body that does not verify as the catalog's own
  signed control or lineage event, or an id the stream holds for another event) is marked `refused` with the reason, kept, counted and listed, and the pass goes on.
- **Sent rows are kept** for a set number of days, then pruned by the same timer.

## Doors and signals

- `GET /management/v1/events-owed/refused` lists refused rows; `POST .../{event_id}/retry` marks one `owed` again;
  `DELETE .../{event_id}` ends one an operator will not send. They ask the estate rungs the parked-event doors ask.
- The finish door and maintenance's call to it go: the relay does that work inside the catalog.
- Gauges: rows `owed`, the oldest one's age, the oldest `intended` row's age, rows `refused`. One alert pages on the
  oldest owed row (critical, as the row's issue asks that an alert page on it); one warns on a refused row; one warns on
  an `intended` row standing past 30 minutes (`CatalogEventsIntendedPastLease`); one warns on a filing deleted unread
  (`CatalogEventsFilingDeletedUnread`, one is enough). Counters carry the filings the relay
  left (`catalog.events_owed.filings_left`, by `at_work` or `failed`) and deleted unread
  (`catalog.events_owed.filings_unreadable`).

## What this row does not do

- It does not make a data commit and its event atomic: a Lance commit is the object store's (ADR 0230 §3).
- It does not move maintenance's own emits, which stay on the lineage outbox until #881 and #874.
- It does not change who reads events, or any event's content: `docs/COMMIT-EVENTS.md` holds as written.

## Order of work

1. The table, the sending seam, the relay, the refused doors and the signals; kind 1 doors made atomic; the control
   outbox and its relay deleted.
2. Kind 2: announcement intents become `intended` rows; the object-store intents, the finish door and maintenance's
   call deleted.
3. The lineage lane: the catalog's commit announcements and lifecycle markers go through rows; the catalog stops
   staging to the lineage outbox.

Each is deployed and read back before the next.

## Change 2 as built

- **What a row files.** The `evidence` column holds an `announcement_intents.Filed`: the door, the object its change is
  made on (`target`), what makes it one event with another filing's (`identity`), the evidence the judge reads, and, for
  a retiring table's `Unregistered` evidence, the store's clock read as the door filed, which a trash record the store
  stamped since is ordered against (the store's clock on both sides, never the database's).
- **One change, one event across requests.** A door reads the rows standing `intended` on its object first. Settle
  first, then file: each filing there past its lease is judged and settled (marked owed and sent, or deleted) before
  the door writes a row, so a row it files never meets one a dead door left. It files an announcement of the same
  identity under the earlier row's id (a marker at the earlier `eventTime`, which its id derives from). On a conflict
  with a row still `intended` (its door inside its lease) the door's write makes the row its own: its filing id, its
  evidence, its body, and `owed_at = now()`, a lease of its own, so the relay judges it on this door's clock. On a
  conflict with a row `owed`, `sent` or `refused` it writes nothing: that event is owed already. Marking owed is by
  event id and state, so whichever of two doors makes the change first marks the one row owed; a filing's exit
  deletes only rows that still carry its own filing id and whose send the door never tried, so a door still alive
  cannot delete a row a retry took over, and a row whose mark failed stays for the relay to judge.
- **The lineage lane's lifecycle markers ride the filing in this change**, rows of topic `lineage` beside the control
  event, published by the door through `owed_control.OwedPublisher` and by the relay, which verifies each as the
  catalog's own signed lineage event. A data commit's announcement and the reconciler's stay on the lineage outbox until
  change 3.
- **A marker the catalog would send unsigned is never filed.** Where the catalog signs, a marker naming no author goes
  out unsigned, as it always did, once its change is made; the relay publishes only a row it verifies as the catalog's
  own, so no such marker becomes a row (`lineage_emit.UnsignedMarkerError`).
- **The relay's period is positive.** With no relay a stopped door's filing is never judged, its announcement never
  sent, and a trash release on its object refused for good, so the catalog refuses a period of 0 at its start.
- **The filing's transaction is not the request's commit** (`Database.filing()`): it applies nothing of the change, so a
  request deadline passing after it still answers 503, and an unknown commit outcome is the outage.
- **No new index.** The door's marks and the relay's reads of a filing filter on `state = 'intended'`, which the partial
  index on `owed_at` already serves; intended rows are only those of doors in flight or stopped.
- **Properties this keeps or states.** (a) A door still at work past the lease when the relay judges its change
  landed has its event sent with the content it planned, not what it finally did, as a finish sent it. (b) A marker or
  control event that cannot be signed refuses the change before it is made (503 code 17), where it was withheld after
  the change. (c) `CatalogEventsIntendedPastLease` can warn for a healthy cascade that runs past about 40 minutes, since
  its filing stands intended while it works and the relay leaves a drop's filing while its fence stands.
- **Deleted:** `_announcement_intents/` (not read; `docs/OPERATORS.md` says what an upgrade leaves there), the finish door
  and its audit action, maintenance's call to it, and the two filing alerts, replaced by `CatalogEventsIntendedPastLease`
  and `CatalogEventsFilingDeletedUnread`.

## Checked against the Postgres references

- **Indexing:** partial-index predicates equal the readers' filters; key text compares by code point; no GIN for scalar
  equality.
- **Connections:** no transaction is held across a bus call; the pools' `idle_in_transaction_session_timeout` and
  `statement_timeout` cover the new statements; no second connection is taken inside a transaction.
- **Query performance:** the relay's read is bounded by `LIMIT` and an index on its predicate; sent rows are pruned so
  the table stays small.
