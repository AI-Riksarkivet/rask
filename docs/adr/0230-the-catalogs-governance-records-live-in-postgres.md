# 0230. The catalog's governance records live in Postgres (2026-11-26)

**Status:** accepted. Source: the 2026-11-26 review of all code, the comparison the owner asked for
(`docs/architecture/catalog-design-comparison-findings.md`), and three studies made the same day: rask's own records
read kind by kind, Lakekeeper's Postgres layer read from source, and `lance_docs/` read in full with measurements on
pylance 14.0.3. Owner, 2026-11-26: "Move them into Postgres"; "the move now and not after phase 1"; the names of tables
and namespaces stay in `__manifest`; psycopg; the secret store issues the database credential. Amends ADR 0228 (the
sentence "rask's services do not open a database connection at all") and withdraws the premise ADR 0045 and ADR 0107
state as "this estate needs no relational DB" for the catalog's own records; what those records say about a table's
commit stands.

## Context


The catalog keeps some thirty kinds of record of its own beside the tables it governs: the project and warehouse
registries, roles and principals, location and bucket claims, protection, trash, policies, contracts, labels, erasure
obligations, clone endings, idempotency keys, timer claims, announcement intents and more. Each is a JSON object under
the control root on the object store, written with a conditional put where a race was once measured
(`lakehouse.storage.conditional_records`) and with a plain put elsewhere (`lakehouse.records.record_store`).

The object store gives one atomic step: one conditional put of one object. Every change that touches two records, or a
record and something else, is therefore a sequence, and rask hand-builds what holds a sequence together: claims with
leases timed on the store's clock, fences, intents, turns, take-backs, and sweeps that finish what a crash cut.

Measured on `main` at 78b773220:

- That arbitration is about 19,200 of 92,836 production lines (20.7%).
- No request path of the catalog is one transaction.
- Of the 26 production defects the review found, 16 are in that code, and 8 of its 11 serious ones: a conditional
  write whose answer is lost read as a lost race, a take-back written without a condition, a delete with no condition
  at all (the estate demands only `If-None-Match: *` and `If-Match` on PutObject of a store, ADR 0172), a listing one
  bad record aborts.
- The store's listing is the only index: every "list all X" is a LIST of a prefix and one GET a record.

What the specification says: catalog-side state is "Business logic properties stored and managed by the namespace
implementation outside Lance context" (`lance_docs/ns_catalog/spec.yaml`). Lance defines no principal, role, grant,
trash or policy, and so no home for their records. What Lance does own, a table's versions, it commits with one atomic
write to the object store, which is why a Lance catalog needs no database for a commit; upstream removed its own
per-commit records from a Lance table because the registry "cannot sustain per-commit version-write TPS" (lance#7222).

Every catalog compared (Lakekeeper, Polaris, Gravitino, Unity Catalog) keeps its own state in one transactional store.
Lakekeeper writes a drop, its soft-delete mark and its clean-up task in one transaction and picks tasks with
`FOR UPDATE SKIP LOCKED`; its authorizer's tuples and its events stay outside that transaction, as rask's will.

## Decision

1. **Twenty kinds of governance record become rows in a Postgres database, and a request that changes several of them
   changes them in one transaction**: location claims, base records and data-directory claims, bucket claims, the
   project and warehouse registries, roles, principals, declared grants, protection, trash, branch trash, maintenance
   policies, cadence stamps and the due list, data contracts, labels, erasure obligations and releases, clone endings,
   idempotency keys, timer claims, and the announcement intents with both outboxes. Protection and trash are columns of
   one row a governed object, keyed by its uuid (ADR 0173); a bucket claim is a unique column of its warehouse's row.
   *Amended 2026-11-29 ([[LH-617]]):* the project and warehouse registries, the bucket claims and the declared grants
   are rows (`rask.projects`, `rask.warehouses`, `rask.declared_grants`, revision 0005). A warehouse's row holds its
   bucket under a unique constraint, a deleted row included, so a bucket backs one warehouse, of one project or of two,
   and of two creates naming one bucket or one id at once the database admits one: the other is refused 409 (code 2)
   and leaves no row, tuple or catalog row. Its root is its bucket's, `s3://<bucket>`, derived and never stored. A
   delete that keeps the bucket's bytes keeps the row with `deleted_at` set: the warehouse is absent at every door, its
   bucket stays claimed, a create of the same id, project and bucket brings it back, and the purge of its bytes removes
   the row. A warehouse names its project by a foreign key and its create holds the project's row `FOR SHARE` until it
   commits, so no project is deleted from under a warehouse: the delete refuses 409 naming each, kept ones included.
   A warehouse's delete marks the row it read (`deleting_by`) before its first destructive step, so a create of the id
   is refused 409 (code 14) until the delete has ended it, and the delete's end acts only on the row it marked: that
   row's grants and the row end in one transaction holding it, after the bytes when it purges them. A project's or a
   warehouse's mark is the delete's compare of what it judged: it lands only while the row is the one the delete read,
   unchanged in its protection and in git's declaration of it, so a delete whose object was protected or declared in git
   after its checks changes nothing and answers 409 (code 14). A marked row takes no door's change (status,
   protection) and no tick's adoption: each answers 409 (code 14), so nothing is left marked under git's declaration,
   where neither the delete's re-issue nor a tick could finish it. Both listings page
   by `(created_at, id)` (`limit`, `page_token`) and read one page of rows. Residual, carried to #869 (owner,
   2026-11-29): two deletes of one warehouse or project at once are not exclusive, since the mark names no attempt;
   once one ends and a create makes the object again, the other's steps before its end (its catalog row's drop, its
   purge) act on the new one. A delete that runs alone, and the finishing of one that crashed, are #869's.
   *Amended 2026-11-29 ([[LH-617]] reopened, from the Postgres foundation review's F1):* every key and ordering column of
   the catalog's records is declared `COLLATE "C"` (revision 0006): a listing pages by a key and names are ordered by code
   point, as Python orders them, while a database created with a language's collation (the fixture's `en_US.utf8`, a
   platform cluster's default) ordered `a-ac` after `aab`, so a paged root listing skipped a warehouse. Declared on the
   columns, the order holds whatever the database's own collation and each key's index still serves it. The suite's
   Postgres runs on ICU's en-US with punctuation ignored at its first level, as such a database orders, so an order that
   holds only under C fails offline.
   *Amended 2026-12-04 ([[LH-619]]):* branch trash is rows (`rask.hidden_branches`, revision 0013), one a hidden branch,
   each a child of its table's `rask.governed_objects` row under `ON DELETE CASCADE`, so the table's ending deletes them
   in the statement that deletes its row; an undrop and a withdrawn drop therefore return that row to a live object's
   rather than deleting it. A hide, a restore and a purge each write their step on the row (`owed_step`) before they
   touch the store and clear it or delete the row after; the branch-trash timer completes or undoes a step a request
   left owed past its lease, and finds the branches past their deadline by an index whose predicate is its filter. The
   purge, the timer's settle and an erasure's or deregister's purge of every hidden branch hold the table's history
   for hidden-branch work, which excludes every other holder (§4), since that hold is what excludes the ref writes of a
   branch create, delete and restore, and a reclaim's listing of the refs. A table's ending deletes every hold with its
   row.
   *Amended 2026-12-04 ([[LH-620]] change 2, `docs/research/postgres-move/lh620-design.md`):* the location claims and
   the data-directory claims are rows (revision 0015). A table's row in `rask.governed_objects` holds its location
   (`claimed_path`, unique, so a place has one row), the name `__manifest` holds it under, whether the catalog laid it out
   and a revision; a data directory a table registered is a row of `rask.data_directories`. A location that is another
   row's, or contains or lies beneath one or a data directory, is refused, and of two such claims at once the database
   admits one. Every change of a table's name (a create, a declare, a register, a rename, a deregister, a destroying
   drop) owes its step on the row before its first `__manifest` call and clears it, or ends the row, in a second
   statement after its last; the step lands only on the row at the revision the door's resolution read with nothing
   else owed, so of two such changes at once one proceeds and the other answers 409 (code 14). No transaction is held
   across a store call. The catalog's timer `catalog-owed-steps` settles a step a request left owed past its lease on
   what `__manifest` shows (`catalog.api.name_steps`), and the 15-minute lease on the object store's clock is gone.
   Revision 0015 deletes every table's row (decision 13).
   *Amended 2026-12-05 ([[LH-620]] change 3):* base records are rows (revision 0016): `rask.base_records`, one per
   location, and its `rask.base_entries`, one per sanctioned base. A record is keyed by the location's decoded path, not
   by the table's row, because a deregister ends the row and leaves the bytes with their record, from which a clone
   registered there again reads the version it pins. A create or register claims its entries in one transaction (the
   record written where absent, an entry held at another pin replaced whole) and a failed write undoes exactly what that
   claim changed; a table's end releases the clone tags the record names and then deletes the record, its entries by
   cascade, unless another table's row holds the location, whose record it then is. A record the database does not
   answer for refuses the door 503. The control root's `_bases/` prefix, its maintenance grant and its backup are gone,
   and nothing is migrated (decision 13).
   *Amended 2026-12-05 ([[LH-621]]):* clone endings are rows (revision 0017): `rask.clone_endings`, keyed by the digest
   of the clone's location and the filing request's token, the pair the finish door addresses, with typed columns and
   CHECKs, so no ending a listing reads can fail it. A drop, a deregister and a warehouse cascade write the ending in the
   transaction of their mark on the clone's row, so a refused mark files none; a registration writes it before its first
   tag. The finish judges a filing's age on the database's clock, takes the ending over in one conditional `UPDATE`
   (its token and the instant), so of two finishes one acts and one cut part-way is taken over once a request's lease
   has passed, and deletes it last while it still holds it. Maintenance holds no grant on it: it asks the finish door.
   The `_clone_endings/` prefix and its backup are gone, and nothing is migrated (decision 13).
   *Amended 2026-12-05 ([[LH-622]]):* labels are rows (revision 0018). `rask.label_definitions` is a child of its
   project's row, unique by (project, name); `rask.labels` is a child of the object's row in `rask.governed_objects` and
   of its definition's row, and names the definition's project and the object's kind, so a project's labelled objects
   are a keyset read of its own rows (index `labels_listing`). The object's end, the definition's delete and the
   project's delete each remove the labels by cascade in their own transaction. The `_labels/` and
   `_label_definitions/` prefixes and their backup are gone, and nothing is migrated (decision 13).
   *Amended 2026-12-05 ([[LH-622]]):* erasure obligations and their releases are rows (revision 0019).
   `rask.erasure_obligations` is no object row's child, since an obligation is the record of a request and outlives its
   table; `follows` is a foreign key to the obligation followed, and the obligations following one are a recursive walk
   down it. A verification settles its obligation under the row's lock, and when it releases one with a residual pinned
   it writes the release (`rask.erasure_releases`, keyed by the obligation) and owes each person's notice in the same
   transaction, so an obligation is never released with its release unrecorded or its people untold. The release tick
   reads what is due by `due_at`, takes a release over in one conditional `UPDATE` (its token and the instant on the
   database's clock, taken over once a request's lease has passed) that answers the row it took, plans from that row,
   records the plan, advances and deletes it only while it holds it, and changes the refs outside any transaction. The listing is a keyset read by deadline. Maintenance holds no grant
   on either. The `_erasure_obligations/` and `_erasure_releases/` prefixes and their backup are gone, and nothing is
   migrated (decision 13).
   *Amended 2026-12-05 ([[LH-623]] change 1):* timer claims are rows (revision 0020), and a timer runs on one replica at
   a time. `rask.timer_windows` holds one row a timer: the window it last claimed, named by when the window began on the
   database's clock, and the pod that claimed it. A replica runs a window's tick only while it holds the timer's session
   advisory lock (`pg_try_advisory_lock` on the key's 64-bit hash, taken at once or not at all) and only after its one
   conditional upsert of the row lands, which refuses a window the row already holds unless the row is dated more than a
   period past the database's clock. The lock is taken on a login of its own outside the pool, in autocommit, because
   the tick's own work takes the pool's connections and an idle lock must hold back no vacuum; it ends with the login,
   so a replica that dies holds nothing once the server's keepalives find its client gone (about a minute), and no lease
   or reclaim exists. The holder asks its lock's session every period, at most every five seconds, and cancels its tick
   once the session ended; the lock's login is exempt from a server's idle-session limit. A turn that finds the lock held
   reports the window the row last recorded, so a tick that hangs ages its timer into `LakehouseTimerStopped`. A pooler
   in front of the database must hand the catalog session connections. The timer moved from the library into the catalog, its one user (ADR 0224 point 2), and
   `_timers/` is gone.
   *Amended 2026-12-05 ([[LH-623]] change 2):* `Idempotency-Key`s are rows (revision 0021): `rask.idempotency_keys`, keyed
   by the caller's scope and the key. A claim is one transaction: the row is inserted, or the row there is locked
   (`FOR UPDATE`) and judged, so of two attempts of one key exactly one holds it across replicas. An attempt holds the
   key for a lease on the database's clock (60 s) that its request renews every 20 s while it runs and ends at once when
   it ends in a fault, so a resend after a 5xx is judged at once and one after a pod died waits a lease at most; a
   refusal gives the key back, except a takeover refused because the lost attempt's outcome cannot be told and an attempt
   under a key whose row records a planned commit: their lease ends instead, so the next resend is judged the same and
   another request under the key is refused. A row write records each version it plans before it commits it
   (`planned_versions`) and lands as exactly that version, so a takeover reads only the versions its key's attempts
   planned for a commit carrying the key and, when an attempt it took over from commits under it, loses that version's
   race and finds the commit on its next look; a superseded attempt can record no plan, so it commits nothing. The
   catalog's own timer `catalog-idempotency-expiry` deletes the rows past their lifetime in bounded batches, never one an
   attempt holds. `_idempotency/`, maintenance's call to reclaim it and the door it called
   (`POST /management/v1/idempotency-keys/reclaim`) are gone.
2. **The names of tables and namespaces stay in `__manifest`**, Lance's Directory Catalog. `lance_docs/` describes two
   catalog shapes and leaves a REST server's own store open ("The server is responsible for storing and organizing
   namespace metadata", `ns_catalog/namespace/supported-catalogs/lance-rest.md`); rask keeps the first for names. The
   directory namespace of pylance 14.0.3 has no rename (measured: `NotImplementedError`), so a rename stays a
   deregister and a register, guarded by the location claim, now a row, and finished after a crash from a row that says
   it is owed. The tables are shaped so a name column could join the object's row later.
   *Amended 2026-12-04 ([[LH-620]] change 2):* a rename's step on the table's row records its destination and where the
   table inherits from beside it, and the timer finishes a rename whose destination resolves to the location, withdraws
   one whose source does, and registers the destination where neither does (the source again where another table took
   the destination since), moving or putting back the table's parent and child edges as the request would have.
3. **A table's commit stays where Lance puts it.** The manifest's put-if-absent at its canonical path is the commit
   point (`lance_docs/lance/format/table/transaction.md`, External Manifest Store), which is what the catalog's
   finalize does today (ADR 0157). Table data, versions, tags and branches do not move.
4. **The six records about a commit stay on the object store in this move** (declared inputs, the commit's author, the
   pending notes and marks, file identities, the commit turn, the history fence) and are a second phase. Lance's own
   design for coordinating commits beside the object store is a key-value store that reserves each version with a
   put-if-not-exists; a row a table version is that store, and the second phase is judged against it after the commit
   path is measured.
   *Amended 2026-12-13 ([[LH-639]] slices 1 and 2):* the second phase moves the records, not the commit. Each kind is a
   table of its own with its own key and lifetime, a child of its table's row in `rask.governed_objects` under
   `ON DELETE CASCADE`, so a table's ending deletes them with its row; a version row holding them all was not chosen,
   since an author is keyed by transaction and version, a filing precedes both, and a file record is shared by a retried
   attempt's later version. Revision 0037: a commit's author (`rask.commit_authors`, its key the create-if-absent, a
   transaction typed `uuid`), a door's filing of a commit it is about to make (`rask.commit_pending`, lapsed on the
   database's clock) and the commit reconciler's marks (`rask.commit_marks`, raised with `GREATEST`; a mark above its
   ref's head is dropped and the ref read again within the horizon, since a clamp to the head would confirm a version no
   pass judged; a supported restore puts the store and the database back together, so only a store restored alone leaves
   one); a register reads its heads first and writes their marks in its row's
   transaction. Revision 0038: the files a commit added (`rask.committed_files`, one row a file), which maintenance
   reads in one query and forgets on its own role (`SELECT, DELETE`, never `INSERT`); its copy of the records
   (`_maintenance_files/`) is deleted, not moved, and with it its only write under its own store identity and the
   committed-file statement of a maintain vend. A row is written only while its table's row stands (`FOR KEY SHARE`),
   else the door answers 409 code 14. Nothing is migrated (owner, 2026-12-13): the records on the store are discarded.
   The control-root backup keeps naming the retired prefixes until it goes. A write refused as read-only (SQLSTATE
   25006) is answered 503, as the outage it is. The commit turn stays on the store for now.
   *Amended 2026-12-14 ([[LH-639]] slice 3):* a hold of a table's history is a row (revision 0039,
   `rask.history_holds`, one row a hold, a child of the table's row under `ON DELETE CASCADE`), taken by the catalog and
   by maintenance on their own roles (owner, 2026-12-13: maintenance takes, renews and releases its holds, `SELECT,
   INSERT, UPDATE, DELETE`). A take is one short transaction behind an advisory lock named by the table: it deletes the
   table's holds past their end, judges the rest by kind and inserts its own, stamped and ended on the database's clock
   (15 minutes, renewed every five while its work runs). A take after the table's row is gone fails the foreign key and
   is refused, so a table's ending leaves no hold and admits none after. The fence records on the store are discarded,
   and with them the history statement of a maintain vend, which now puts nothing on the control root. The revision is
   deployed in a read-only window, since a pod of the previous image would hold the history on the store while the new
   one holds it in the database.
   *Amended 2026-12-14 ([[LH-639]] slice 4):* a ref's commit turn is a row (revision 0040, `rask.commit_turns`, one row
   per table and ref, `''` for main, a child of the table's row under `ON DELETE CASCADE`), the catalog's alone. A take is
   one upsert that overwrites only a turn lapsed on the database's clock (`clock_timestamp()`), so the database picks
   the winner of two replicas' takes; a release deletes by token; a turn never released lapses after its 30 s and the
   next take overwrites it, with no sweep. A waiter does not read the row per waiter: a process's waiters of one ref share
   one watch, which reads the row in a short read-only transaction and sleeps between reads (20 ms doubling to 250 ms,
   never past the turn's end), holding no pooled connection while it sleeps; the process's own takes and releases wake
   it, another replica's are seen at its next read. A thread waits in one of four seats and, past them, reads the row once
   and is refused while it is held. The turns on the store are discarded, and with them the last record about a commit on
   the control root. The revision is deployed inside a read-only window (open it, deploy, close it), since a pod of the
   previous image keeps turns on the store and a pod of this image keeps rows, and during a rollout outside the window one
   ref's turn would be granted on both sides at once.
5. **Provenance stays as it is**: lineage's feed and edge list are Lance tables (ADR 0158).
6. **Authorization stays in OpenFGA and events on NATS JetStream.** A request spans the database, Lance, the
   authorizer and the bus, so the order of those steps is designed, by one rule: a failure leaves a grant missing or a
   file unreferenced, never a grant too many. A tuple that gives access is written before the commit and taken back on
   failure; a tuple that removes access on a move is written before the commit; tuples of a dropped object go after
   it; bytes are deleted by a task, never in the request. A commit whose outcome is unknown is an error of its own, and
   nothing is cleaned up after one.
   *Amended 2026-12-04 ([[LH-618]], owner):* a destroying drop's table keeps its tuples until maintenance's task
   releases it, since DescribeTransaction is asked on them and the drop answers a `transaction_id`; the release revokes
   them and tells each grantee. The warehouse delete's `?purge_bucket=true` empties its bucket in the request and
   answers `objects_purged`: the one delete left in a request. A warehouse delete that keeps its bucket is refused 409
   while a destroyed table's bytes wait there for the purge, since maintenance reads no deleted warehouse's bucket.
   *Amended 2026-11-29 ([[LH-617]]):* a project's or a warehouse's create takes its id's advisory lock first, so creates
   of one id are ordered (`catalog.services.granted_creates`). A grant that fails is taken back while the transaction
   still holds the id, before a create waiting on it has written anything; a commit the database refuses is taken back
   under the id's lock, and only while no row of the id stands, so no failed create takes back the grants of one that
   committed since. A create of a project that stands holds its row `FOR SHARE`, so a delete starting meanwhile takes
   the grant it writes with the rest.
7. **An event owed is a row written in the transaction of the change it announces**, relayed to the bus and marked
   sent. Events are not sent best effort after the commit: provenance is built from them, maintenance is driven by
   them, and Phase 1's fourth criterion is that they are correct.
   *Amended 2026-12-03 (ADR 0231, [[LH-630]]):* this holds for the events the catalog owes (its commit announcements,
   lineage markers and control events). Maintenance's run reports, which nothing in the lakehouse reads, are sent once
   and a lost one is counted.
   *Amended 2026-11-30 ([[LH-624]], `docs/research/postgres-move/lh624-design.md`):* the table is `rask.events_owed`,
   and which of three kinds a change is decides how its event gets there. A change that is itself a row writes its
   event in the same transaction. A change made in OpenFGA or the object store by a door that can be judged writes its
   events `intended`, with the evidence a judge reads, before the change, and marks them owed after; the catalog's relay
   judges what a stopped door left past its lease (ADR 0205's rule, kept as amended there). Any other change, a data
   commit among them, writes its event right after it, and a Lance commit's event stays covered by the commit
   reconciler, since the manifest's put-if-absent is the commit point (§3). The door publishes its row and the relay
   timer sends what stays owed; a row carries the envelope as the catalog signed it, and the relay publishes only a row
   that verifies as the catalog's own. An event the bus can never take is kept, listed and retried or ended at
   `/management/v1/events-owed`. The catalog's pool is sized for the writes it admits at once
   (`catalog.maxConcurrentWrites` + 4), since each commit now uses it. Measured 2026-11-30 on the suite's Postgres and
   moto, 16 writers, 200 commits: a commit's request took a median of 533 to 858 ms through the object-store outbox and
   225 to 441 ms through rows.
8. **The database is the platform's** (ADR 0228 stands): one cluster may serve OpenFGA's database and the catalog's,
   each with a role of its own. The chart renders none and names it by host; development gets it from the `postgres`
   fixture. Each service's credential comes from the secret store, is short-lived, and reaches the process as a file,
   never through the environment; connections are recycled within the credential's life.
   *Amended 2026-12-12 ([[XC-243]]):* the server is the newest Postgres major, 19 (the fixture's `postgres:19.0`, on
   which the offline suite and every lane run); older majors are untested, and 16 is the floor, since the issuer's grant
   options `INHERIT` and `SET`, `createrole_self_grant`, and `CREATEROLE` bounded to the roles a role administers (D2)
   arrived in 16.
   *Amended 2026-11-28 ([[LH-614]]):* the mechanism. (D1) The store's database secrets engine
   (`postgres.catalog.credentials.mount`) issues each consumer a login role of its own, one engine role a consumer
   (`<release>-catalog`, `-migrator`, `-maintenance`), from the statements in `chart/files/database-credential.json`:
   `CREATE ROLE ... LOGIN PASSWORD ... VALID UNTIL <lease end> IN ROLE <base>`, and at revocation the role's sessions
   ended and the role dropped. `default_ttl` = `max_ttl` (an hour): no lease is renewed. (D2) The engine logs in as an
   issuer role, `LOGIN CREATEROLE` with `ADMIN` on the three base roles but neither `INHERIT` nor `SET`, no
   `createrole_self_grant`, and `pg_signal_backend` for the revocation to end the role's sessions (measured on postgres
   16.13 and OpenBao 2.2.0: with neither that nor a membership in the issued role the revocation is refused and the role
   and its session survive; with it the issuer's own login is refused schema `rask` and `SET ROLE`). The base roles are
   `NOLOGIN` with no password, and PUBLIC's `CONNECT` on the server's other databases is revoked, so a credential reaches
   only the catalog's database. The issuer's password is the one database secret, held by the store, which a platform
   rotates so only the store knows it.
   (D3) The file stays: `<release>-database-catalog` and `<release>-database-migrator` are ExternalSecrets fed by ESO's
   `VaultDynamicSecret` generator, which logs in to the store as the consumer's own ServiceAccount (the migration Job's
   is `<release>-sa-catalog-migrate`, of its own) through a store role of its own per consumer
   (`<release>-database-<consumer>`), which alone grants that consumer's `creds` path and whose tokens live as long as
   the credential: the store revokes a lease when the token that read it expires (measured live on rev 150, where a
   900 s login token ended each 3600 s credential after 900 s). (D4) Nothing is renewed: ESO issues a new credential every `credentials.refreshSeconds`, the kubelet updates
   the files, the pool reads them at each new connection and replaces a connection after `pool.recycleSeconds`, and the
   render refuses `recycleSeconds + refreshSeconds + 120 + catalog.requestDeadlineSeconds >= ttlSeconds` (120 s for the
   kubelet, then the longest a request may run). Every connection acts as its base role (`-c role=`), so a dropped credential owns nothing, and a connect the
   server refuses for authentication is the catalog's 503 until the next credential arrives.
   *Amended 2026-11-29 ([[LH-616]]):* maintenance is the third consumer. Its credential `<release>-database-maintenance`
   is read by ESO as `<release>-sa-maintenance` through the store role `<release>-database-maintenance`, its pod waits for
   the schema as a catalog pod does (`python -m catalog.schema wait`, as `rask_maintenance`, which holds `SELECT` on
   `alembic_version`), and it reads the maintenance policies, on which the revision that makes the table grants its role
   `SELECT` and nothing else. Its readiness reports the database and gates on nothing, and a pass whose policy read the
   database does not answer decides nothing and is tried again. The catalog's database code moved into the library
   (`lakehouse.database`, ADR 0224) for it.
   *Amended 2026-11-29 ([[LH-614]], its review):* the issuer holds no signal right, and a revocation ends every
   session it can. The store's engine runs a statement set in one transaction (OpenBao 2.2.0's postgres plugin), and
   Postgres takes no lock on a role at login, so a drop refuses no login until it commits and no ordering inside the set
   closes that window. The engine therefore drops the role and then calls `rask_revocation.end_sessions_of_dropped_roles()`,
   at every revocation and every issue: a function owned by the ender (`rask_session_ender`, `NOLOGIN`, the one holder
   of `pg_signal_backend`), executable by the issuer alone, taking no argument, that ends the sessions on the catalog's
   database whose login role no longer exists. The revoked credential's sessions end in its revocation, and one that
   logged in during it is ended by the next issue or revocation of any consumer (at most `refreshSeconds` later). The
   issuer can no longer end any other session on a shared server. Every connection requires SCRAM
   (`require_auth=scram-sha-256`), so a credential is shown only to a server holding its verifier.
   *Amended 2026-11-29 ([[LH-614]], its review; owner's choice):* the migrator's credential is issued per migration, not
   delivered as a file. The migration Job logs in to its store role `<release>-database-migrator` as
   `<release>-sa-catalog-migrate` with a token projected for the store's audience, is issued a credential at
   `<mount>/creds/<release>-migrator`, holds it in memory, and revokes its own login when it ends
   (`auth/token/revoke-self`, the one grant its policy adds), which revokes the lease: the DDL login exists only while a
   migration runs, and no Secret, generator or ExternalSecret carries it. Its engine role's `default_ttl` = `max_ttl`
   and its store token's life are the Job's deadline (1800 s). A run stopped by SIGTERM (the deadline, an eviction, a
   drain) unwinds as a failed one does and revokes its login, asking again while the store refuses the end (a store
   applies a release's grant after the release: about 90 s on the development store, measured at helm rev 157); only one
   killed outright leaves its credential, at most the deadline after its issue. The command still takes a credential as files (`RASK_DATABASE_CREDENTIALS_DIR`) for a run
   with no secret store, as the Dagger lanes and the suite run it; the chart's Job never does. (D3) and (D4) now hold for
   the catalog and maintenance, the consumers that keep a pool.
   *Amended 2026-11-29 ([[LH-614]], change 4):* every connection verifies the platform's server by its certificate
   (`verify-full`, against the image's trust store or `postgres.tls.ca`), as every hop that leaves the release is
   verified TLS (ADR 0220): SCRAM keeps the password off the wire, and TLS keeps the session's records there and the
   server the one the host names.
   *Amended 2026-11-29 ([[LH-614]], change 3):* a stalled renewal pages on what the pod holds, not on ESO's own
   metrics, so one signal covers ESO, the store and the kubelet alike. ESO stamps each credential with its issue time in
   the Secret it writes (`issued_at`), and each pool exports that time and the refresh git declares;
   `DatabaseCredentialNotRenewed` pages when a credential is older than two refreshes, about twenty-five minutes before
   its lease ends, and `DatabaseCredentialUndated` warns when a pool exports no stamp. The stamp is the credential's own, where the files' times are the kubelet's write at a pod's mount, so a
   pod restarted during a stall cannot reset the age. ESO's double issuance at one refresh (v2.10.0) is accepted
   and documented: the extra credential is never delivered and lives its lease out, so a consumer holds at most twice the
   live credentials its lease and refresh imply, and more for a lease after a refresh off the schedule (a changed
   ExternalSecret, a force-sync).
9. **Maintenance holds a database role of its own**: read on the tables it reads today, write on cadence stamps and
   the due list, insert on events owed. Lineage holds none.
10. **The stack is psycopg 3, SQLModel and Alembic.** Transactions run at the default isolation level; a race is
    closed by a unique constraint, by a lock and a compare in one statement, or by an advisory lock taken before the
    check, and never by a stricter level. A transaction is never held open across a call to Lance, the object store or
    OpenFGA unless the step's order requires it, and no second connection is taken inside one.
    *Amended 2026-11-29 ([[LH-617]]):* a create's grant and a delete's last revoke are such steps, written in OpenFGA
    while their transaction holds the row and the id's advisory lock, so every session the catalog's and maintenance's
    pools open carries `idle_in_transaction_session_timeout` (`postgres.catalog.pool.idleInTransactionTimeoutSeconds`,
    300 s): the server ends a transaction its process stopped driving, and the locks with it, within that bound.
    *Amended 2026-11-29 ([[LH-614]], the review of this foundation against the Postgres best-practices skill):* every
    session also carries `statement_timeout` (`postgres.catalog.pool.statementTimeoutSeconds`, 30 s for the pools; the
    Job's deadline for the migration), so a statement nothing waits for any more ends in the server, and its cancel
    (SQLSTATE 57014) is the outage a retry may heal (503), never a fault. Each connection keeps TCP alive, so a server
    lost with no reset frees a pool slot in about a minute. Each revision's change waits at most 10 s for another
    session's lock (`lock_timeout`, set after the migration's advisory lock, so a second migration still waits for the
    first). The catalog connects to Postgres directly or through a session-mode pooler: its role, time zone and timeouts
    ride the connection's startup options, and psycopg prepares a statement after its fifth run.
11. **The schema is applied by the release**: a Job runs the migrations as a hook of the upgrade, every migration in
    one transaction behind an advisory lock; a pod waits for it and refuses to start against a schema behind or ahead
    of its own; there are no down migrations.
    *Amended 2026-11-28 ([[LH-613]]):* the Job is a bootstrap Job, a plain Job of the release named by its revision and
    an Argo CD `Sync` hook, not a Helm hook: the catalog's pods wait for the schema, so a post-install/post-upgrade hook
    would deadlock `--wait --wait-for-jobs` (`docs/chart/templates/_helpers.tpl.md`, "BOOTSTRAP JOBS").
    *Amended 2026-12-12 ([[XC-243]]):* every revision is expand/contract. The Job and the Deployments are applied
    together: a new pod waits for the schema in its init step, while the previous release's pods keep serving against
    the schema the Job applied until they are replaced (`maxUnavailable: 0`), since a pod checks the revision only when
    it starts. The rule a revision's author checks: **once the revision is applied, the previous release's image stays
    correct for every read and write it makes, until its pods are replaced.** So (a) a new column is nullable, or keeps
    its server default, for one release; (b) nothing the previous image reads or writes is dropped, renamed or given
    another type; (c) no primary key or unique constraint the previous image's `ON CONFLICT` or its reads by key rely on
    changes; (d) a closed value set (a `CHECK` list, or a `Literal` a row is read into) is learned by every reader one
    release before any writer writes the new value; (e) a contract step (dropping the default, the column, the old
    value) ships in the release after the one that stopped needing it; (f) a revision that moves or rewrites rows ships
    a test that starts from a database populated at the revision before it.
    Measured against the revisions that already shipped, three break it, and the rule would have split each in two.
    `0025` adds `declared_grants.source` NOT NULL and drops its default in the same revision, so the previous image's
    insert of a grant, which names no `source`, is refused; it also widens the key to include `source`, while the
    previous image reads every record as the converge's and deletes by `(object, relation, grantee)`, so an old
    replica's converge takes back a record the identity wrote (read from `catalog.services.declaration` at
    `06c329312^`). `0027` adds `declared_grants.written` NOT NULL and drops its default in the same revision, which
    refuses the previous image's inserts the same way. `0032` adds `judge` to `governed_objects.owed_step`'s `CHECK` in
    the release whose image writes it, while the previous image reads that column into a closed `Literal`
    (`lakehouse.records.governed_objects.OwedStep`), so an old pod answers 500 on a row a new pod claimed.
    The revisions that touch rows, swept 2026-12-12 for DML and for a column added with a default to a table that
    already held rows, each with its test or why none is owed:
    `0026` moves the converge's records on a tenant's objects to the identity (an `INSERT … SELECT` and a `DELETE`):
    tested from a populated `0025`
    (`services/catalog/tests/test_revision_0026_passes_each_tenants_converged_grant_to_the_declaring_identity.py`).
    `0015` deletes every table's row of `rask.governed_objects` (`kind = 'table'`) and leaves each namespace's: a
    deliberate wipe under decision 13 (nothing is migrated), whose one result worth checking, that the namespace rows
    stay, is not tested: a new install runs it on an empty table and the development estate is already past it, which
    is the only reason it is owed none. `0006` rewrites the key columns of six tables to `COLLATE "C"`: every value is
    kept as it was and only the order its comparisons give changes, so no row has a value to check. `0012` (`residue`
    false, `refusals` 0) and `0015` (`revision` 1) add a NOT NULL column with a constant default they keep, and
    `0025` (`source` `converge`) and `0027` (`written` true) add one with a constant default they then drop: Postgres
    gives every existing row the constant without rewriting it, so the value is the revision's one literal and no
    row-dependent result exists to test; `0025`'s and `0027`'s break is (a) and (e), not their data.
    What holds it: (f) is held by the revision's author and its review, and `0026`'s test is the first; nothing fails a
    data revision that ships without one. A data-revision test rebuilds its database at the revision before the one it
    proves (`tests.postgres_server.PostgresServer.database_at`), writes rows there and applies exactly that revision
    (`migrate_to`), both through `catalog.core.schema.upgrade`, the path the migration Job applies its image's newest by.
    (a) to (e) are held by the author and review. The schema-compatibility lane (`dagger call schema-compat`,
    `.dagger/schema_compat.go`) checks part of them: it builds the previous release's catalog image from the commit
    `deploy/upgrade-from.yaml` pins, migrates a database to that release's head with it and starts it on RustFS, applies
    this tree's migration with this tree's image while that catalog keeps serving, runs the previous release's own
    lifecycle e2e module (`tests/e2e-py/test_e2e.py` at that commit) through it, and restarts it, asserting the start the
    floor below predicts. So it fails a revision that breaks what that module drives: namespace and table create,
    insert, read, update, tag and drop, with authentication off. The three breaks measured above would each have passed
    it: `0025`'s and `0027`'s are in the converge and grant writes, and `0032`'s needs a new pod to write `judge` first.
    What it has not shown: its restart has only taken the refusal branch, because the pinned image predates the floor;
    its wall time is 47 to 92 s on warm caches, cold unmeasured; and since a row reaches `main` without waiting for CI,
    it reports a break after the push.
    The upgrade lane (`dagger call upgrade-from-previous`, `.dagger/upgrade_from_previous.go`,
    `scripts/upgrade_from_previous.sh`, the client `tests/e2e-py/upgrade_from_previous.py`) upgrades a whole release as
    an operator does. On an empty k3s it installs the pinned commit's own chart, fixtures and catalog image with
    authentication on, and that release's doors make an estate: a project and a warehouse whose drops are kept, two
    namespaces, a table written by stock pylance in three versions with a tag, a table derived from it whose two commits
    name their run and input (so provenance rows exist), two tables dropped into the trash and one kept, a role with an
    assignee granted on a namespace, a direct grant on a table, a label definition and a label, and a data contract. It
    pauses the maintenance worker's rollout, runs `helm upgrade --reset-values --wait --wait-for-jobs` with this tree's
    chart and image (the catalog at two replicas), and pauses the catalog's rollout as soon as its new ReplicaSet
    exists. So once the migration Job has applied this tree's revisions, the previous release's two catalog pods serve
    beside one new pod, and only the previous maintenance image runs, on the upgraded schema: its audit is a work-queue
    firing any replica takes, so its rollout is held before it starts rather than at its new ReplicaSet. The hold is
    compared, not assumed: each held pod's name, uid, image, per-container restart count and Ready condition, read
    before the upgrade, once the new pod is Ready, and at the end of the step, must be equal. One catalog pod of each
    image, each addressed alone, then reads everything the seed recorded (tables, versions, tags, rows, access checks
    for the role's assignee, the direct grantee and a stranger, every holder of every action, the role's assignees, the
    label, the contract, each version's provenance, the table's upstream, the trash). Each inserts rows through the
    insert door, grants a rung, and commits rows to the derived table naming its run and an input, and the other pod
    reads each write: the rows, the grant (every holder compared exactly, user by user: the reader rung on the table and
    `can_get_metadata` alone on each namespace above it, as the seed's direct grantee holds them), and the commit's run
    and input at the provenance door and its link at the upstream door. The new pod undrops one trashed table and drops
    the kept one, and the old pod reads the trash and both tables as the new pod left them. Then both read the whole
    estate and must agree. One audit by a previous maintenance pod on the upgraded schema is kept, and every held pod's
    log from the Job's completion to the end of the step must hold no ERROR line and none of the six events that report
    a change made with a record of it missing (`event_not_owed`, `provenance_not_recorded`, `event_owed_not_marked`,
    `rename_undoing_not_recorded`, `trash_refusal_not_recorded`, `drift_metric_not_recorded`, the same in both trees):
    an old pod's commit answers 2xx when the database refused its event row and provenance, which only its log shows.
    After the rollout completes, a new pod alone reads it all again, undrops the other trashed table and reads its rows
    and uuid, and finds every tuple the release's estate declaration asks for; neither the kept audit nor this tree's
    maintenance image's audit after the upgrade may report a finding, unavailable category or incomplete source the
    audit after the seed did not. So it fails a revision that breaks, for the previous image on the upgraded schema, a
    door it serves for grants, roles, labels, contracts, the trash, a commit's event row and provenance, or lineage, or
    the previous maintenance image's audit. Of clause (d) it holds the values the new image leaves, through the doors
    the step drives, on rows an old pod then reads: a commit's event and provenance rows, a direct grant, and a table's
    row of `rask.governed_objects` after an undrop and after a drop (as the trash, the listing and the table's rows show
    them). It would still miss `0032`'s: `judge` sits on `owed_step` only while a new pod judges a namespace inside its
    own door, and no old pod reads that row in that window; and a value only a door the step does not drive, the
    converge or a timer writes, or that only an old pod's converge misreads (`0025`'s `source`: the lane does not run an
    old pod's converge). It does not restart an old pod (the schema-compatibility lane does). Measured 2026-12-12 on an
    aarch64 host, warm caches: green in 10 m 4 s (the images 10 s, the previous release's install 6 m 42 s, the seed 1 m
    8 s, the upgrade 92 s with the catalog paused 17 s in, the migration Job done 22 s in and the step through both
    images 9 s, the verify 31 s; the install, on a host loaded by other work, took 4 m 3 s to 6 m 42 s across that day's
    runs); red on three throwaway copies, each at the first check it breaks: a scratch revision `0034` adding
    `provenance_links.probe` NOT NULL with its default dropped in the same revision (the copy's own code writes it), in
    5 m 14 s, at the new pod's read of the old pod's run-naming commit (`GET
    …/table/upgrade-lane$curated$daily/provenance -> 404: no commit of version 3 of upgrade-lane$curated$daily is
    recorded`, the old pod having answered that commit 200), with the old pod's log showing `event_not_owed` and
    `NotNullViolation: null value in column "probe" of relation "provenance_links"`; the same shape on
    `events_owed.probe`, in 7 m 23 s, at the previous-release pod's grant (`POST
    …/table/upgrade-lane$curated$daily/access/grant -> 500`), its insert just before having answered 2xx while its log
    shows `event_not_owed`; and the old pod granting `writer` where the lane grants `reader`, in 7 m 20 s, at the grant
    read on both pods (`the rollout's grants added [… ('can_create_version', …), …, ('can_write_data', …)] on table
    upgrade-lane$curated$daily, not [('can_be_notified', …), ('can_get_metadata', …), ('can_read_data', …)…]`). Both
    lanes read the pin from the repository's history and run as CI legs (`e2e-lakehouse-lanes`, with the whole history
    fetched); the upgrade lane's leg has not yet run on a runner, and the lane is measured on aarch64 only.
    *The schema floor:* the schema records the oldest image head still right for it (`rask.schema_floor.serves_from`,
    revision `0033`). A revision declares the floor the schema has once it is applied, as the module constant
    `serves_from = "<revision>"` in its own file, and the migration writes it in the transaction that applies the
    revision (`catalog.core.schema.record_floor`, Alembic's `on_version_apply`); a revision that declares none leaves it
    where it was, and a declaration below the recorded floor, or above the revision declaring it, fails the migration.
    So git declares the floor and review sees it with the revision. **A revision that only expands declares none; a
    contract step, one that leaves an image older than X wrong for the schema, declares `serves_from = "X"`.** `0033`
    sets `0032`: `0032` added `judge` to a `CHECK` the image at `0031` reads into a closed `Literal`
    (`lakehouse.records.governed_objects.OwedStep` at `e7377ad31^`), and `0033` itself only adds a table.
    A starting pod (the catalog's and maintenance's init step `catalog.schema wait`, and the catalog's check before it
    serves) starts against its own revision, and against a revision it does not know when the floor is a revision of its
    own chain; the migration Job applies nothing to such a schema and exits 0, so a rollback's Job passes. The image
    needs no knowledge of later revisions: the chain is linear and each release extends the one before, so on the
    schema's chain a revision the image knows is at or below its head and one it does not know is above it. A schema
    ahead with a floor above the image's head refuses at once, naming the schema's revision, the image's newest and the
    floor. So a previous-image pod that restarts during the rollout, and a rollback by a git revert to an image at or
    above the floor, start, when that image carries revision `0033` or later. An image built before `0033` has no floor code and refuses every schema ahead of it, as
    every image did before: the floor protects a restart and a rollback from the first release after it on.
    *The ids two images announce:* an event's id is derived, not stored, so a rollout keeps one commit under one id only
    while both images derive it alike. The release that added the transaction's uuid to a commit's run id (XC-243,
    `catalog.core.commit_ids`) does not: a commit an old pod announced, whose event row its database refused
    (`event_not_owed`), is found by a new pod's reconcile within `catalog.commitReconcile.graceSeconds` and one period of
    the deploy and announced under a second id. The estate is pre-production, so this release states the bound rather
    than carry both derivations; from it on the ids are stable across releases (`docs/COMMIT-EVENTS.md` § Run ids across
    releases, pinned by `services/catalog/tests/test_a_run_id_is_the_same_on_every_release.py`), and a later change to
    the derivation is the same kind of change as a contract step.
12. **With the database unavailable the catalog answers unavailable**, and its readiness says why. A client holding a
    vended credential keeps reading and writing a table's bytes until it expires.
    *Amended 2026-11-28 ([[LH-615]]):* how. (a) A door that reads the database answers its outage with the spec's 503
    (code 17), `Retry-After: 5` and the status's own words, never a 500: a connection refused, a session ended before
    its commit and a wait the pool gave up on alike. Every raised 503 carries that hint, the store's and OpenFGA's
    included (`lakehouse.problems.ns_errors`), and every door's 503 in the published documents names it; a refusal with
    a window of its own (maintenance mode, the signing gate) keeps it, and a request past its deadline gets none, since
    its outcome may be unknown. (b) Readiness reads the database every round as a door's next connection needs it, a new
    login with the credential's current files, outside the pool, and names it in `components`. It is reported and never
    gates (ADR 0203 §3's reported dependency): only the doors that read a governance record need it, and a replica out
    of rotation answers nothing at all, so `/readyz` answers 200 `degraded` while it is down; liveness never reads it, so
    no running pod is restarted for it. A pod that starts while the database is down waits in its init step for the
    schema (decision 11) and serves nothing until the database is back; the replicas already running serve on. (c) The
    pool's connections in use and idle, its limit, each transaction's wait for a connection (one that ended without a
    connection under the `error.type` it ended with) and each wait the pool gives up on are OpenTelemetry's database
    client connection metrics (`db.client.connection.*`), and `CatalogDatabasePoolExhausted`
    (critical, `deploy/alerting/rules.yml`, proven by promtool) pages on timeouts that keep coming for 10 minutes. (d) A
    stock client keeps opening, appending to and reading its table on the credentials the catalog vends throughout,
    since no door on its path reads the database. Pinned by
    `services/catalog/tests/test_an_outage_of_the_catalogs_database_is_answered_and_named.py`.
    *Amended 2026-11-29 ([[LH-617]]):* a door on a tenant's warehouse routes by that warehouse's row, so through an
    outage every such door answers (a)'s 503, a describe, a vend and a listing included, and only the doors on the
    estate's own warehouse (`lance_catalog`, which has no row) that commit nothing answer as with the database up. (b)'s
    reason therefore reads: every tenant's doors need the database, and readiness still reports it and never gates, since
    a replica out of rotation answers nothing, the estate's own warehouse included. (d) holds for a table of the estate's
    own warehouse, and for its reads only: a stock client opens and reads it throughout, and its commit, judged by the
    table's contract (the consequences, [[LH-616]]), lands nothing, which pylance reports as an unknown outcome.
   *Amended 2026-12-04 ([[LH-620]] change 2):* every table door resolves its name to the row holding the location, so
   through an outage every such door answers (a)'s 503, on the estate's own warehouse too; (d) holds for a table's
   bytes on credentials already vended, and for nothing a door serves. A name an answer shows beside what it serves (a
   table's name in a listing of grants) is left out where the database does not answer that read, and the log names
   the read (`object_name_rows_unread`), rather than the answer failing.
13. **Nothing is migrated.** The estate is pre-production: the records are rebuilt (projects, warehouses and grants
    from the git declaration), and each kind's object-store code, its repairer and their tests are deleted in the
    change that replaces it. The move goes kind by kind, each change deployed and read back before the next. A revision
    that removes governance records leaves their OpenFGA tuples to drift repair, which ends them within the hour; such a
    tuple names a uuid no new object can take, so it opens nothing meanwhile.

## The four facts

- **GitOps.** Unchanged: the declaration in git converges the projects, warehouses and grants (ADR 0206); the schema is
  applied by the release, and no hand-run step creates or repairs a row.
- **Cloud native.** One more named platform service of a kind the estate already names for OpenFGA; no operator, no
  bundled database.
- **Lance-namespace and table idiomatic.** The spec places this state outside Lance; the names stay in Lance's
  Directory Catalog; Lance's own commit, the only thing it arbitrates, is untouched.
- **Zero trust.** A credential a service, each scoped to one role, short-lived and issued by the secret store. The
  catalog's role owns its tables; maintenance's reads what it reads today and writes its own two; the database refuses
  either anything else. Lineage holds none.

## Consequences

- The conditional-record primitives, the leases on the store's clock and most sweeps lose their callers. The work is
  mostly deletion; the spec states, per record kind, what replaces it and which repairer goes.
- Listings become queries: paging by a key, filters and counts without one GET a record.
- The catalog gains a hard dependency for every request, a commit included: a table open reads its trash state, its
  claim and its contract. Every request already needs OpenFGA, which stands on the same platform's Postgres.
  *Amended 2026-11-29 ([[LH-616]]):* of the three, the contract has moved, and it is read where a commit is judged
  (`catalog.services.table_governance`), not when a door resolves its table, in one transaction the claim and the trash
  state join as their kinds move (#867, #869). Until they do, a door that commits nothing (a describe, a vend, a read)
  reads no governance record and answers through an outage of the database, while a commit answers 503 code 17 with
  `Retry-After` (`DatabaseUnansweredError`), which pylance reports as a commit whose outcome it does not know.
  *Amended 2026-11-29 ([[LH-617]]):* a door on a tenant's warehouse routes by the warehouse's row, so that door
  answers 503 code 17 through an outage too, a describe, a vend and a read included; only the estate's own warehouse,
  which has no row, answers through one (decision 12).
- A create, a drop, an undrop and a rename still span the database and `__manifest`; each is ordered, and finished
  after a crash from a row that says a step is owed. They become one transaction only if the names follow.
- The measured gain is smaller than the hand-built arbitration's size suggests: of its 19,200 lines, 8,333 serve the
  commit path and the reconcile of OpenFGA and the buckets and do not change; an estimated 4,000 to 5,500 lines go.
  Of the review's 24 production defects, 8 are of a kind rows cannot have.
- The control-root backup shrinks to what stays on the object store, and keeps a copy of nothing the database holds;
  the database's backup is its owner's (ADR 0228). A table's directory is named by its uuid and its name stays in
  `__manifest`, so losing the database loses no table.
- `CLAUDE.md` states the opposite premise in two places and is corrected with the first change that lands.

## Open, for the spec

1. The order of the batches and the first one's content.
2. How a storage location is kept from overlapping another: a unique index refuses an equal location only; a prefix
   needs a lock and a range check, as the reference catalog does it.
3. How one replica learns that another changed a row it caches.
4. The second phase: the six records about a commit as one row a table version.
5. Whether the names follow, decided on two measurements: what a describe costs on the busiest doors at 10,000 tables,
   and how concurrent creates behave under one root.

## Not chosen


- **Keep the records on the object store and harden them.** No new dependency, but the class of defect and a fifth of
  the code stay, and each new record kind pays for its own arbitration.
- **Move the registries into Lance tables.** Lance-shaped for creates and removes; every writer contends on one
  manifest, the table needs compaction the lakehouse does not run, and upstream withdrew the same shape for records
  written on every commit.
- **Put another catalog underneath.** Refused in ADR 0107, and nothing measured since changes that.
- **Send events best effort after the commit**, as the reference catalog does. Its events are notifications; rask's
  build the provenance record and drive maintenance.
- **Catalog doors for everything maintenance reads.** A database role scoped to those tables is refused everything
  else by the database itself, and is far less to build.
- **Move the names into Postgres in this move.** Both shapes are Lance's own; the twenty kinds do not depend on it, and
  the owner keeps the Directory Catalog for names.
