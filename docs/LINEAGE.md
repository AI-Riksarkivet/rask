# Lineage: what a table was built from

The **provenance axis** from [`ARCHITECTURE.md`](ARCHITECTURE.md) §9. The catalog is the one record of provenance
([ADR 0231](adr/0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md)): every commit it
announces leaves a row of its run, job, author, table, ref and version, and of each input table at its version, in the
catalog's own database. The catalog answers lineage from those rows and serves the commit feed; a lineage graph tool,
with column lineage, job history and its own views, is a client's, and follows the feed.

```
a pipeline ── CreateTable / InsertIntoTable / MergeInsertIntoTable / version/create ──▶ catalog
                                                       │  rows: rask.provenance, rask.provenance_links,
                                                       │        rask.provenance_declared, rask.provenance_tables
                                                       ├─▶ upstream · downstream · provenance doors
                                                       └─▶ lineage.events.v1 (stream LINEAGE) ──▶ GET /management/v1/commit-events
                                                                                                   └─▶ a client's lineage tool
```

## How it complements OpenFGA and Lance

| Question | System |
|---|---|
| **who** may read/write/commit | OpenFGA (`can_*` on `table:<uuid>`, the uuid each event's `rask_lance` facet names) |
| **what / when** changed | Lance versions + tags (immutable, time-travel) |
| **how / from where / by whom** | the catalog's provenance rows, its three lineage doors and its commit feed; the full graph in a client's own lineage tool |

## Where the record comes from

A writer names its run and its inputs on the commit itself, as `rask.*` transaction properties (ADR 0156); where the
run rule is on, a write that adds data must name them or is refused ([`WRITE-GOVERNANCE.md`](WRITE-GOVERNANCE.md)).
The catalog checks that each named input is a table the writer may read, declares each input as a row before the commit
can land (`rask.provenance_declared`, the record an erasure walks), and writes the commit's own row and its links in the
transaction that owes the commit's event (`rask.provenance`, `rask.provenance_links`, `rask.provenance_tables`). A
commit therefore has its event and its provenance, or neither. A declared input is kept for good: no commit, door or
reconcile pass deletes one. The writes are in
`catalog.services.provenance`, and [ADR 0231](adr/0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md) decides them.

A table is recorded under the uuid the catalog minted for it, so a rename does not split its lineage, and its current
name is read from the table's row at each answer; a table that no longer stands is answered under the name it was
last recorded with, as `standing: false`. A link is recorded only when a commit declared its input: a source outside
the catalog's tables is not a table and is not linked.

## The doors

All under the catalog's `/management/v1/table/{id}/`, all `GET`, each asking `can_get_metadata` on the named table, as
a describe does. Every other table an answer names is judged on its own uuid with the same relation: a table the reader
may not see is left out with every link that touches it, and the answer says `complete: false`.

| Door | Answers |
|---|---|
| `upstream?depth=` | what the table was written from, within `depth` links (1 to 20, default 20) |
| `downstream?depth=` | what was written from the table, within `depth` links |
| `provenance?version=&branch=` | the run behind one version, or behind the last commit that changed rows or columns when `version` is left out: operation, author, time, run and job, and each input at its version and branch |

A project's own commits, newest first, are at `GET /management/v1/projects/{id}/commits`, read from the same rows and judged the
same way, a page at a time. A table belongs to the project of the warehouse its name starts with, a dropped
table included until its drop is released, which revokes every grant on it. A table whose drop was released, or that was
deregistered or removed with its warehouse, is not listed and does not make a page incomplete.

A walk answers at most 500 tables; `complete` is also false when it stopped at the depth asked or at 500 tables with
more beyond. A table reached only through a table the reader may not see carries `via_hidden: true` and no depth, and
nothing of the hidden table is disclosed. The walk asks one query per level and stops when the answer is full. A single
recursive query was measured at 879.7 ms and 51,406 rows walked for a full answer over 8,000 tables (2026-11-30,
PostgreSQL 16.13), because its work grows with every reachable table whatever the limit. The console's table page draws the `upstream` and `downstream` answers on its
Lineage tab, as the signed-in reader is answered, with a dashed edge to a `via_hidden` table and a line saying when an
answer is incomplete. The catalog's erasure verification walks the same rows, every declared input
among them, to the last table (ADR 0178, ADR 0183).

## The commit feed

`GET /management/v1/commit-events` reads the commit topic's stream (`lineage.events.v1`, stream `LINEAGE`) by sequence:
a cursor the caller passes back as `since`, pages of at most 500 messages, and `reset` when retention removed what
followed the cursor. Each event is verified as signed (below) and served to a reader who holds `can_get_metadata` on
every table it names; the estate's event-feed account (`event_reader`, `can_read_event_feed` on the estate root) is
served every event whole, which discloses every table's schema and storage location on the estate. Each catalog replica
serves at most two pages at once (`catalog.commitFeed.maxConcurrentPages`) and answers 429 with `Retry-After` past
that, and a page for a reader judged per table ends before the event that would make it name more than 50 tables; a bus the catalog cannot read is 503. The full contract, the event's fields and the cursor rule:
[`COMMIT-EVENTS.md`](COMMIT-EVENTS.md).

Maintenance writes each of its run reports (`expire_versions`, COMPLETE or FAIL) as a row the catalog owes the bus, and
the catalog's relay publishes it on the same topic: a report no row holds is lost and counted
(`MaintenanceLineageEventsLost` warns, and pages no one), and the run itself is recorded on `lance.audit`. Nothing in the lakehouse reads those reports.

## Bring your own lineage tool

A lineage graph tool (any OpenLineage backend) is a client of the lakehouse: its engines report to it directly, and it
reads the catalog's commit events by following the feed with an account of its own, the event-feed account when it must
read every table's commits. The lakehouse holds no credential to it and delivers nothing into it.

## OpenLineage facets

The catalog and maintenance build each `RunEvent` by hand and keep it spec-true through one shared helper
(`lakehouse.events.openlineage`): a UUID `runId`, the top-level `schemaURL`, and `_producer`/`_schemaURL` on every facet,
so an OpenLineage backend ingests a feed event unchanged. The facets rask adds:

| Facet | Kind | Carries |
|---|---|---|
| `rask_author` (custom), `ownership` | run / job | the verified author of the commit |
| `rask_lance` (custom) | run / dataset | the catalog operation, the run's write ref, the ref an input was read on, each table's uuid |
| `version` | dataset | the Lance version on each side of a link |
| `errorMessage` | run | the failure of a failed run |
| `rask_signature` (custom) | run / dataset | the producer's signature (below) |

## Signed events (the `rask_signature` facet)

The bus's permission table says which user may publish on a topic, not who wrote a given event, so the author an event
stamps is a claim until a signature proves it. Every producer that publishes to `lineage.events.v1` signs each event
with its own Ed25519 key. The signature rides inside the event, in the `rask_signature` facet of `run.facets` (or
`dataset.facets` for a catalog change), over the canonical bytes of the whole event that its `canon` names (RFC 8785
under `canon` 2; how any client verifies one: [COMMIT-EVENTS.md](COMMIT-EVENTS.md) § Verifying a signature). The facet names the signer
(`identity`), its key (`kid`) and, for a delegation, `onBehalfOf`. A verifier holds public keys only, so it can admit or
refuse an event and cannot forge one (`packages/lakehouse/src/lakehouse/events/signing.py` owns the format).

- **Who signs.** The identities the chart lists in `RASK_EVENT_SIGNERS` (`lance.signingIdentities`): the catalog and
  maintenance. A signer is its own author. The one exception is
  the catalog, the sole entry in `RASK_EVENT_DELEGATORS`, which signs for the person it authenticated.
- **Control events.** A `CatalogControlEvent` on `catalog.control.v1` is a flat envelope with no facet bag, so the same
  facet rides as its top-level `rask_signature` member, and the signed bytes are the canonical bytes of the whole envelope with only
  `rask_signature.signature` removed. The envelope's `actor` plays the author: a `user:` actor, the OpenFGA user of a
  caller the catalog authenticated, verifies only under a delegation (`onBehalfOf` equal to the whole actor) declared by
  a delegator, and an absent or non-`user:` actor is a service acting for itself, signed with no delegation. The
  emitting service signs the event before it is written as a row the catalog owes the bus: the catalog in
  `catalog.services.owed_control`, maintenance in `lakehouse.events.control_emit`, each signer injected. Who signs which action is
  `lakehouse.events.control_events.control_signer_role`: the catalog signs every action it emits, for the person it
  authenticated; maintenance signs `table_purged` and `namespace_purged` as itself. No action is exempt: the lane carries only the
  lakehouse's own signed events, and a client tool publishes nothing on it (ADR 0171). A signer whose key
  is unresolved publishes and owes nothing unsigned, and reports itself not ready. The catalog withholds a control event
  it emits after its change in that window and counts it under
  `catalog_control_emit_failed_total{lance_catalog_reason="unsigned"}`: the event is lost, not delayed. A purge is not ended in that window: maintenance signs its event
  before it asks the catalog to end the record, so the record waits for the key. The catalog's relay of events owed signs nothing: it publishes an
  owed row as it was written, in the envelope derived from it, only when it verifies as signed by the
  role its event names (the catalog, or maintenance for its own) against the keys that signer publishes, whatever
  `signing.doors` says, and marks anything else refused, kept with its reason
  (`catalog_events_owed_refused`, WARN `event_owed_refused`), so a row another writer put there never becomes a
  catalog-signed event. An event the bus can never carry (past the size the publish seam admits) is refused the same way,
  since left owed it would be tried on every tick; the refused events door lists both and asks for one again
  (`/management/v1/events-owed`). A row published again goes under the same `event_id`, which the stream and every
  subscriber deduplicate on.
- **Who verifies.** The catalog's commit feed, the catalog's control lane (which feeds `GET /management/v1/events`), the
  maintenance worker's write-event lane and a notifier a client builds verify the same signatures, in the mode
  `RASK_SIGNATURE_DOORS` names (chart `signing.doors`: off, observe or enforce), with the same settings
  (`lakehouse.events.signature_doors`). A commit event verifies against `RASK_EVENT_SIGNERS` and
  `RASK_EVENT_DELEGATORS`. A control event verifies against the identities `RASK_CONTROL_SIGNER_ROLES` lists for the
  role its action names. Only an event the door would act on is verified. Enforcing, a refusal is passed over and
  drives nothing: the commit feed counts it on `catalog.commit_feed.events` under outcome `refused`, and the lanes in
  `<service>_signature_refused_total` by door and reason; every one of those lane series exists at 0 from the door's
  registration, so a flat 0 is the healthy reading and a single refusal pages
  ([RUNBOOK-oncall.md](runbooks/RUNBOOK-oncall.md#a-bus-door-refusing-events)). A key list that cannot be read is an
  outage, not a verdict: the lanes retry, and the feed ends its page before that event and serves it once the keys can be
  read. Observing, the door acts as before and counts what enforcing would refuse in
  `<service>_signature_would_refuse_total`.
- **What is refused.** An event with no facet (`unsigned`), a malformed facet or an unsupported `alg` or `canon`, an
  identity outside `RASK_EVENT_SIGNERS` (`signer`), a signer that is not the stamped author and declares no delegation
  (`author`), a delegation from a non-delegator (`delegation`) or for another subject (`author`), a `kid` its signer does
  not publish (`kid`), and bytes that do not verify (`signature`, `uncanonical`, `encoding`). A refusal is final, so
  nothing retries it.
- **The previous-key window.** Each identity publishes `signing-public-<identity>` with its current key first and at
  most one previous key. An event signed just before a rotation verifies while the previous key is listed, and a
  verifier reads a list from the secret store under its own login and caches a successful read for 60 s
  (`lakehouse.events.published_keys`). Provisioning, rotation and loss of the keys: [OPERATORS.md](OPERATORS.md) § 6.

## Code shape

- `catalog.services.provenance`: every statement on the provenance rows (the declare before a commit, the write with
  the owed event, the walks).
- `catalog/api/v1/endpoints/table_lineage.py`: the `upstream`, `downstream` and `provenance` doors, and a project's `commits`.
- `catalog/api/v1/endpoints/commit_events.py`: the commit feed.
- `catalog/core/lineage_emit.py` and `maintenance/core/lineage_emit.py`: the producers' events;
  `lakehouse.events.openlineage` and `lakehouse.events.lineage_events`: their shared builders and readers.
