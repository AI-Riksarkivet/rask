# 0230. The catalog's governance records live in Postgres (2026-11-26)

**Status:** accepted, amended by [ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md) (§5:
provenance is rows of this database, and no lineage service exists). Amends
[ADR 0228](0228-the-chart-runs-no-postgres.md) (the chart always names the platform's Postgres, since the catalog has a database of
its own) and withdraws the premise "this estate needs no relational DB" of
[ADR 0045](0045-the-lakehouse-cloud-native-cutover-2026-09-03-04.md) and
[ADR 0107](0107-keep-the-catalog-diy-not-lakekeeper-gravitino-unity-or-ducklake.md) for the catalog's own records. What those say
about a table's commit stands. Owner: "Move them into Postgres".

## Context

The catalog keeps records of its own beside the tables it governs: the project and warehouse registries, roles, location claims,
protection, trash, policies, contracts, erasure obligations, events owed and more. An object store gives one atomic step, a
conditional put of one object. So every change that touches two records, or a record and something else, is a sequence there, and the
catalog has to hand-build what holds a sequence together: claims with leases timed on the store's clock, fences, intents,
take-backs, and sweeps that finish what a crash cut. A fifth of the production code was that arbitration, and most of the defects a
review of the catalog found were in it. A listing is also the only index: every "list all X" is a LIST and one GET a record.

The specification leaves this state to the implementation: "Business logic properties stored and managed by the namespace
implementation outside Lance context" (`lance_docs/ns_catalog/spec.yaml`). Lance defines no principal, role, grant, trash or policy.
What Lance does own, a table's versions, it commits with one atomic write to the object store, so a table's commit needs no
database.

## Decision

1. **Every governance record of the catalog is a row in a Postgres database**, in schema `rask`, and a request that changes several
   changes them in one transaction. No record of the catalog's own is on the object store.

   A table's or a namespace's own row, in `rask.governed_objects`, holds its protection, its trash and the step it owes, and a
   table's its location and name. What hangs from that row (a data directory, a hidden branch, a contract, a label, a commit's
   records, what maintenance last did) goes with it by cascade.

   - **One statement is the judgement.** Of two requests that change one row, exactly one finds its condition true, and the other
     answers 409 (code 14). Every deadline and lease is judged on the database's clock. No row outlives its object to govern another,
     since no other object holds its uuid.
   - **A step outside the database is owed on the row.** A drop, an undrop, a release and every change of a table's name (create,
     declare, register, rename, deregister) write the step they owe in one statement, take it, and clear it in a second. While a
     step is owed no other starts. The catalog's timer `catalog-owed-steps` settles a step a stopped request left, once the request's
     lease (15 minutes) has passed, on what `__manifest` shows.
   - **The mark is the drop.** A drop commits when its row is marked, and a drop stopped after that is completed, never undone. An
     object in the trash keeps its row, so at a deadline exactly one of an undrop and a release acts. A cascade marks its whole
     subtree in one transaction, all or none, and judges the subtree's protection in one statement.
   - **A location has one row.** A claim that equals, contains or lies beneath another row's location or data directory is refused.
     The unique index holds the equal case, and an advisory lock on each prefix the claim names holds the other two.
   - **A bucket backs one warehouse,** and a warehouse's root is its bucket's, derived and never stored. A delete that keeps the
     bucket's bytes keeps the row, marked deleted: the warehouse is absent at every door, its bucket stays claimed, and a create of
     the same id, project and bucket brings it back. A create claims the id and the bucket before it touches the store.
   - **A project's or a warehouse's delete runs alone.** It marks the row it judged, for one attempt under a lease, and asks before
     each step that changes another store whether it still holds it. A marked row takes no door's change and no tick's adoption, and
     a re-issue finishes a delete that stopped. A warehouse's delete that changed nothing takes back the mark it set. A project is not deleted while a warehouse names it.
   - **A base record is keyed by the location,** because a deregister ends the table's row and leaves the bytes, from which a clone
     registered there again reads the version it pins. A write that never lands takes back the record its claim
     created, or the entries it added to one that stood.
   - **A clone's ending is written before the clone goes** and deleted last, and one finish takes it over at a time.
   - **An erasure obligation outlives its table,** because it is the record of a request. Releasing one with a residual pinned writes
     its release and owes each person's notice in the same transaction.
   - **A timer runs on one replica at a time,** by a session advisory lock on a login of its own and one row a timer naming the window
     last claimed. A pooler in front of the database must hand the catalog session connections.
   - **An `Idempotency-Key` is one row,** locked and judged at the claim, held for a 60 s lease its request renews. A row write records
     each version it plans before it commits it, so a takeover looks for the commit at those versions alone.
   - **Keys and names compare by code point** (`COLLATE "C"`), so a listing's pages follow one order whatever the database's own
     collation is.
2. **The names of tables and namespaces stay in `__manifest`**, Lance's Directory Catalog. `lance_docs/` leaves a REST server's own
   store open ("The server is responsible for storing and organizing namespace metadata",
   `ns_catalog/namespace/supported-catalogs/lance-rest.md`), and rask keeps Lance's for names.
   - A create, a drop, an undrop and a rename therefore span the database and `__manifest`, and are finished from the step the row
     says is owed (§1).
   - The directory namespace has no rename, so a rename is a deregister and a register. Its step records the destination and where
     the table inherits from. The timer finishes a rename whose destination resolves to the location, withdraws one whose source
     does, and registers the destination where neither does.
3. **A table's commit stays where Lance puts it.** The manifest's put-if-absent at its canonical path is the commit point
   (`lance_docs/lance/format/table/transaction.md`, External Manifest Store), which is what the catalog's finalize does
   ([ADR 0157](0157-stock-clients-commit-through-managed-versioning.md)). Table data, versions, tags and branches do not move.
4. **What the catalog keeps about a commit is rows, and the commit is not.** Each kind is a table of its own with its own key and
   lifetime, under the table's row: the author each commit was authorized for, a door's filing of a commit it is about to make, the
   commit reconciler's marks, the files a commit added, the holds on the table's history, and each ref's commit turn.
   - A row is written only while its table's row stands, else the door answers 409 (code 14).
   - The catalog alone writes the files a commit added, so maintenance, which compares them, cannot record an overwritten file as the
     committed one.
   - A hold of the history is taken by the catalog and by maintenance alike, behind an advisory lock named by the table, for 15
     minutes its holder renews.
   - A turn is taken by one upsert that overwrites only a lapsed turn. One never released lapses after 30 s. A process's waiters of
     one ref share one read of the row, and none holds a pooled connection while it waits.
   - Revisions `0039` (holds) and `0040` (turns) are deployed inside a read-only window, since an image before each keeps those
     records on the store and the two images would not see each other's.
5. **Provenance is rows of this database**, and [ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md)
   decides it.
6. **Authorization stays in OpenFGA and events on NATS JetStream.** A request spans the database, Lance, the authorizer and the bus,
   and one rule orders its steps: a failure leaves a grant missing or a file unreferenced, never a grant too many.
   - A tuple that gives access is written before the commit and taken back on failure. A tuple that removes access on a move is
     written before the commit. Tuples of a dropped object go after it.
   - Bytes are deleted by a task, never in the request. The one exception is a warehouse delete's `?purge_bucket=true`, which empties
     the bucket in the request. A warehouse delete that keeps its bucket is refused 409 while a destroyed table's bytes wait there for
     the purge, since maintenance reads no deleted warehouse's bucket.
   - A destroying drop's table keeps its tuples until maintenance's task releases it, because DescribeTransaction is asked on them
     and the drop answers a `transaction_id`. The release revokes them and tells each grantee.
   - A project's or a warehouse's create takes its id's advisory lock first, so creates of one id are ordered, and no failed create
     takes back the grants of one that committed since.
   - A commit whose outcome is unknown is an error of its own, and nothing is cleaned up after one.
7. **An event owed is a row of `rask.events_owed`**, holding the envelope as it was signed, relayed until the bus takes it and then
   marked sent. Events are not sent best effort after the commit, because maintenance is driven by them and Phase 1's fourth
   criterion is that they are correct. What a change is decides how its event gets there:
   - A change that is itself a row writes its event in the same transaction.
   - A change made in OpenFGA or the object store by a door that can be judged writes its events `intended` before the change, with
     the evidence a judge reads, and marks them owed after it. The relay judges what a stopped door left past its lease
     ([ADR 0205](0205-a-changes-announcements-are-filed-before-it-and-a-failed-doors-are-finished.md)).
   - Any other change, a data commit among them, writes its event right after it. The commit reconciler covers a Lance commit whose
     event was lost in between.

   The door publishes its row, and the relay's timer sends what stays owed, publishing only a row whose signer holds the role its
   event needs. An event the bus can never take is kept, listed, and retried or ended at `/management/v1/events-owed`.
8. **The database is the platform's**, and every session on it is a credential that expires. One cluster may serve OpenFGA's database
   and the catalog's, each with roles of its own. The chart renders none and names it by host; development gets it from the `postgres`
   fixture. The server is Postgres 19, the only major tested. The hard floor is 16, where the grant options the issuer needs arrived.
   `docs/OPERATORS.md` § 9 holds the statements the platform's DBA runs.
   - **Nobody logs in as a base role.** `rask_migrator`, `rask_catalog` and `rask_maintenance` hold the grants. The secret store's
     database engine issues each consumer a login role of its own, a member of one of them, which it drops when the lease ends. Every
     connection acts as its base role, so a dropped credential owns nothing. PUBLIC's `CONNECT` on the server's other databases is
     revoked, so a credential reaches the catalog's alone.
   - **The engine logs in as an issuer**, which may grant the three base roles and neither acts as one nor inherits what one may do.
     Its password is the one standing secret of the catalog's database, and only the store holds it.
   - **A revocation ends the sessions it can.** Postgres refuses no login until a drop of the role commits, so the engine drops the
     role and then calls one function, at every revocation and every issue, that ends the sessions of roles that no longer exist. A
     session that slipped in is ended by the next of either. A role nobody logs in as owns the function and is the one holder of
     `pg_signal_backend`, so the issuer can end no other session on a shared server.
   - **The catalog and maintenance read their credential as files**, never through the environment: ESO issues each a new one every
     `credentials.refreshSeconds`, logged in to the store as the consumer's own ServiceAccount under a role that reads that
     credential alone. The pool reads the files at each new connection and replaces a connection after `pool.recycleSeconds`. The
     render refuses values under which a connection could outlive its credential.
   - **The migrator's credential is issued per migration.** The migration Job logs in to the store as its own ServiceAccount, holds the
     credential in memory and revokes its login when it ends, so a login that may change the schema exists only while a migration
     runs. A Job killed outright leaves it for at most the Job's deadline.
   - **Every connection verifies the server** (`verify-full`, [ADR 0220](0220-pod-to-pod-transport-encryption-is-the-platforms.md))
     and requires SCRAM, so a credential is shown only to a server that holds its verifier.
   - **A stalled renewal pages on the credential the pod holds.** Each carries its issue time in the Secret, so one signal covers ESO,
     the store and the kubelet, and a restarted pod does not reset the age (`DatabaseCredentialNotRenewed`,
     `DatabaseCredentialUndated`).
9. **Maintenance holds a database role of its own**, and each revision grants it, in git, no more than its code uses.
   - It reads the policies, the registries, the objects' rows, the data directories and the base records.
   - It writes its own rows: the due list, the cadence stamps and each table's last pass. It takes and ends history holds, and
     deletes a commit's file records once it has checked them, but inserts none.
   - It inserts the events it owes into `rask.events_owed`, its run reports and its purges, and can neither read nor settle one. The
     catalog's relay verifies that maintenance signed each and publishes it, so maintenance holds no publish grant on the bus. A run
     report the database does not take is counted lost and fails no pass.
10. **The stack is psycopg 3, SQLModel and Alembic.** Transactions run at the default isolation level. A race is closed by a unique
    constraint, by a lock and a compare in one statement, or by an advisory lock taken before the check, and never by a stricter
    level.
    - A transaction is never held open across a call to Lance, the object store or OpenFGA unless the step's order requires it, and
      no second connection is taken inside one. A create's grant and a delete's last revoke are such steps.
    - Every pooled session carries `idle_in_transaction_session_timeout` (300 s), which bounds the locks a stopped process leaves,
      and `statement_timeout` (30 s), whose cancel is an outage a retry may heal (503) and never a fault. A server lost without a
      reset frees its pool slot in about a minute.
11. **The schema is applied by the release.** A Job runs every pending revision in one transaction behind an advisory lock. A pod waits
    for it, and refuses to start against a schema behind its own revision or ahead of it past the floor below. There are no down
    migrations. The Job is a plain Job of the release named by its revision, and an Argo CD `Sync` hook. It is not a Helm hook: the
    catalog's pods wait for the schema, so a post-install or post-upgrade hook would deadlock `--wait --wait-for-jobs`. Each revision's
    change waits at most 10 s for another session's lock.

    **Every revision is expand/contract.** The Job and the Deployments are applied together: a new pod waits for the schema in its init
    step, while the previous release's pods keep serving against the schema the Job applied until they are replaced
    (`maxUnavailable: 0`), since a pod checks the revision only when it starts. The rule a revision's author checks: **once the
    revision is applied, the previous release's image stays correct for every read and write it makes, until its pods are replaced.**
    So:

    - (a) a new column is nullable, or keeps its server default, for one release;
    - (b) nothing the previous image reads or writes is dropped, renamed or given another type;
    - (c) no primary key or unique constraint the previous image's `ON CONFLICT` or its reads by key rely on changes;
    - (d) a closed value set (a `CHECK` list, or a `Literal` a row is read into) is learned by every reader one release before any
      writer writes the new value;
    - (e) a contract step (dropping the default, the column, the old value) ships in the release after the one that stopped needing
      it;
    - (f) a revision that moves or rewrites rows ships a test that starts from a database populated at the revision before it. A
      column added with a constant default needs none, since every existing row takes that one value.

    **The one row an older image reads wrongly.** From revision `0046` a project's maintenance policy may name no bucket: the
    operator sets it before the project's first warehouse. The image at `0045` refuses to read such a row, so its maintenance decides
    nothing for the project's tables and the listing of the project's policies fails. An image at revision `0040` matches a policy by
    its buckets, so it finds none and applies the estate's defaults, cleanup included, and the project's policy doors fail. Either
    happens only while pods of that image still serve, or after a rollback to one, and setting the policy again once the project has
    an active warehouse gives the row its buckets.

    **What holds the rule.** (a) to (f) are held by the revision's author and its review, and nothing fails a data revision that ships
    without its test. The test rebuilds its database at the revision before the one it proves
    (`tests.postgres_server.PostgresServer.database_at`), writes rows there and applies exactly that revision (`migrate_to`), both
    through `catalog.core.schema.upgrade`, the path the migration Job applies its image's newest by. Two lanes check part of (a) to
    (e), from the previous release `deploy/upgrade-from.yaml` pins: `make schema-compat` runs its image and its own lifecycle e2e
    against this tree's schema, and `make upgrade-from-previous` upgrades a whole release and drives the doors through pods of both
    images. Neither sees a value a new pod holds only inside its own door, or one the converge or a timer writes. `docs/OPERATORS.md`
    § 9 says what each drives. A row reaches `main` without waiting for CI, so both report a break after the push.

    **The schema floor.** The schema records the oldest image head still right for it (`rask.schema_floor.serves_from`). A revision
    declares the floor the schema has once it is applied, as the module constant `serves_from = "<revision>"` in its own file, and the
    migration writes it in the transaction that applies the revision (`catalog.core.schema.record_floor`). A revision that declares
    none leaves it where it was, and a declaration below the recorded floor, or above the revision declaring it, fails the migration.
    So git declares the floor and review sees it with the revision. **A revision that only expands declares none; a contract step, one
    that leaves an image older than X wrong for the schema, declares `serves_from = "X"`.** Revision `0033` made the floor and set it
    to `0032`, which added a value to a `CHECK` that the image at `0031` reads into a closed `Literal`.

    A starting pod (the catalog's and maintenance's init step `catalog.schema wait`, and the catalog's check before it serves) starts
    against its own revision, and against a revision it does not know when the floor is a revision of its own chain. The migration Job
    applies nothing to such a schema and exits 0, so a rollback's Job passes. The image needs no knowledge of later revisions: the
    chain is linear and each release extends the one before, so on the schema's chain a revision the image knows is at or below its
    head and one it does not know is above it. A schema ahead with a floor above the image's head refuses at once, naming the schema's
    revision, the image's newest and the floor. So a previous-image pod that restarts during the rollout, and a rollback by a git
    revert to an image at or above the floor, start when that image carries revision `0033` or later. An image built before `0033` has
    no floor code and refuses every schema ahead of it.

    **The ids two images announce.** An event's id is derived, not stored, so a rollout keeps one commit under one id only while both
    images derive it alike. A change to the derivation (`catalog.core.commit_ids`) is the same kind of change as a contract step
    (`docs/COMMIT-EVENTS.md` § Run ids across releases).
12. **With the database unavailable the catalog answers unavailable**, and its readiness says why.
    - A door that reads the database answers its outage with the spec's 503 (code 17), `Retry-After: 5` and the status's own words,
      never a 500: a connection refused, a session ended before its commit and a wait the pool gave up on alike.
    - Every door on a tenant's warehouse routes by that warehouse's row, and every table door resolves its name to a row, so each
      answers that 503, a describe, a vend and a read included. Only a door on the estate's own warehouse that names no table and
      reads no record answers through an outage. A client holding a vended credential keeps reading and writing a table's bytes until
      it expires, and its commit lands nothing.
    - No process keeps a copy of a governance row beyond the request or maintenance pass that read it, and OpenFGA is asked again
      each time, so a right withdrawn or a warehouse deactivated holds at the next request on every replica. What
      a process does keep is no governance row: the sign-in issuers' keys and the published signing keys, each trusted until it is
      read again, Lance sessions, its own connections and store sessions, and its verdicts on event signatures.
    - Readiness reads the database each round on a new login with the current credential. It names the database and never gates
      ([ADR 0203](0203-a-lakehouse-process-tells-the-truth-about-itself.md) §3), since a replica out of rotation answers nothing at
      all. Liveness never reads it. A pod that starts during an outage waits in its init step.
    - The pool's connections and waits are OpenTelemetry's database client metrics, and `CatalogDatabasePoolExhausted` pages on
      timeouts that keep coming.
    - A name an answer shows beside what it serves is left out where the database does not answer that read, and the log names the
      read, rather than the answer failing.
13. **Nothing is migrated from the object store.** The estate is pre-production: the records are rebuilt, projects, warehouses and
    grants from the git declaration. So a namespace with no row is one nobody protected or dropped, and a table no row identifies
    holds no grant and is detached by the estate admin's deregister or a cascade. A revision that removes governance records leaves
    their OpenFGA tuples to drift repair. Such a tuple names a uuid no new object can take, so it opens nothing meanwhile.

## Consequences

- The conditional-record primitives, the leases on the store's clock and most sweeps are gone, and listings are queries that page by a
  key.
- The gain is smaller than that arbitration's size suggests. Part of it serves the commit path and the reconcile of OpenFGA and the
  buckets, and stays, and about a third of the defects the review found are of a kind rows cannot have.
- The catalog has a hard dependency for every request, a commit included. Every request already needs OpenFGA, which stands on the
  same platform's Postgres.
- The database's backup is its owner's (ADR 0228). A table's directory is named by its uuid and its name stays in `__manifest`, so
  losing the database loses no table's bytes or name.
- ESO can issue two credentials at one refresh. The extra one is never delivered and lives its lease out, so a consumer holds up to
  twice the live credentials its lease and refresh imply, and more for a lease after a refresh off the schedule.

## Not chosen

- **Keep the records on the object store and harden them.** No new dependency, but each new kind of record pays for its own
  arbitration.
- **Move the registries into Lance tables.** Lance-shaped for creates and removes, but every writer contends on one manifest, the table
  needs compaction the lakehouse does not run, and upstream withdrew the same shape for records written on every commit.
- **Put another catalog underneath.** Refused in ADR 0107.
- **Send events best effort after the commit.** That fits events that are only notifications, and rask's drive maintenance.
- **Catalog doors for everything maintenance reads.** A database role scoped to those tables is refused everything else by the
  database itself, and is far less to build.
- **Move the names into Postgres.** Both shapes are Lance's own, the records do not depend on it, and the owner keeps the Directory
  Catalog for names.
- **One row a table version for everything §4 holds.** An author is keyed by transaction and version, a filing precedes both, and a
  file record is shared by a retried attempt's later version.
