# Research behind the Postgres move (ADR 0230)

What the move of the catalog's governance records to the platform's Postgres was decided on (ADR 0230, spec #859,
tickets #860-#875). Each ticket's "Reference answers" section cites these files. Read on 2026-11-26 and 2026-11-27.

| File | What it holds |
|---|---|
| `lakekeeper-postgres-study.md` | Lakekeeper's Postgres layer read from its source at main `2ee5516c`: schema conventions, ids, name and location uniqueness, rename and move, transactions, migrations, connections and credentials, outages, workers, idempotency, listing, caches, tests, and what its authors call unsolved. |
| `lakekeeper.md` | How Lakekeeper keeps each piece of state, compared piece by piece with rask's. |
| `polaris-gravitino-unity.md` | The same questions answered from Polaris, Gravitino and Unity Catalog. |
| `lance-docs-study.md` | What `lance_docs/` says about a catalog server's own store, the directory catalog and `__manifest`, with measurements on pylance 14.0.3. |
| `record-facts.md` | Every record kind the catalog keeps on its control root: who writes it, who reads it, how often. |
| `gap-measurements.md` | Measurements: the name registry's cost to 30,000 tables, concurrent creates, the store requests one commit makes, a Postgres for the tests without docker, short-lived database credentials. |
| `lh613-built-vs-references.md` | The built principals tracer (#862, commit `48bd35aa0`) read point by point against Lakekeeper main `fee1729b` and Polaris main `396dd238` on 2026-11-28: one gap (a commit whose outcome is unknown answered as a retryable outage, fixed since) and the notes later rows take up. |
| `lh614-built-vs-references.md` | The expiring database credential (#863: issue, delivery, renewal, revocation, the migration's own credential, server bounds, alerts, roles) read point by point against Lakekeeper main `b31a79c4` and Polaris main `a0a1f138` on 2026-11-29: one gap, TLS to the platform's Postgres that nothing verified, fixed in change 4. |
| `lh624-design.md` | The design of events owed (#873): the table `rask.events_owed`, the three kinds of change, sending and the relay, what changes 2 and 3 built, the measured cost and pool sizing |
| `lh624-built-vs-references.md` | Events owed as built (#873: where an event is recorded, delivery, the relay, late commits, duplicates, ordering, judging a change after a crash, undeliverable events, signing, retention, signals, a cancelled request) read point by point against Lakekeeper main `0b7ab284` and Polaris main `e71bde14`, 2026-11-30: two the same, ten different on purpose, and one gap, closed in `d778bff6a` (the relay stopped its whole pass when one lane's publish failed) |
| `lh628-design.md` | The design of provenance as rows (#879, ADR 0231): the four tables of revision 0008, the declaration before a commit and the write with the owed event, the reconciler's part, the walks, the three lineage doors, what is deleted, the two changes and their tests |
| `lh628-built-vs-references.md` | Provenance as built (#879: where the record lives, when it is written, its shape, the walk, authorization of an answer, renames and drops, branches, retention, erasure, what a writer sends, indexes, signals) read point by point against Lakekeeper `1141d285`, Polaris `f0379a09`, Marquez `180f37b2` and Unity Catalog `80b1c5e1`, 2026-11-30: four the same, eight different on purpose, no gap, and seven observations for later rows |
| `lh629-design.md` | The design of the commit feed as a catalog door (#880, ADR 0231): `GET /management/v1/commit-events` read from the commit topic's stream by sequence, what a message must be to be served, the event-feed account, the reconciler deciding from `rask.provenance`, #879's three defects, what moves and what is deleted, the two changes and their tests |
| `lh629-built-vs-references.md` | The commit feed as built (#880: how a client follows changes, the envelope, delivery, ordering and the cursor, authorization, verification, filters, scaling of the read path, retention, disclosure, signals, the broker) read point by point against Lakekeeper `1141d285`, Polaris `07c03dcf`, Unity Catalog `7a3c269b` and Gravitino `68038d33`, 2026-12-01: three the same, eight different on purpose, one gap (the feed's reads are not bounded apart from the write path), and eight observations |
| `lh630-design.md` | The design of #881: the commit feed made cheap and bounded (batched stream reads, one verification a replica, the filter first, a seat limit, five small fixes, `via_hidden`), the lineage service removed (maintenance drains its own outbox; the provenance namespace goes), and a table's lineage drawn on its page |

These are research notes: they compare rask with other catalogs and name them, which code never does (CLAUDE.md). A
design is justified from `lance_docs/`, never from what another catalog chose.
