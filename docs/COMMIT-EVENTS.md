# The commit-event contract: following writes and telling people

A pipeline that reacts to writes (trigger the next table's build, refresh a cache, run a check) follows lineage's
durable feed. This page is the contract it polls; rask code is not needed to read it (LH-472, ADR 0156). It is also the
contract the lakehouse's events publish for any notifier, a client that tells a person what the lakehouse did
([§ Telling people](#telling-people-the-notifier-contract),
[ADR 0190](adr/0190-the-notifications-inbox-is-a-client-of-the-lakehouses-events.md),
[ADR 0193](adr/0193-the-inbox-is-retired-and-the-console-joins-the-product.md)).

## The call

```
GET /api/lineage/events?since=<seq>&limit=<n>[&table=<table-id>][&namespace=<namespace-id>]
Authorization: Bearer <token>
```

- `since` is the last cursor you stored. The answer holds the events with a larger `seq`, **oldest first**.
- `limit` is at most 500. A page can be shorter than `limit` while more events exist: see the cursor rule.
- `table` keeps the events naming the table that id (`warehouse$ns$table`) names now, under every name it has had: lineage
  resolves the id to the table's uuid, which a rename keeps. `namespace` keeps the events naming a table directly in
  the namespace that id names now. Each resolves as your token sees it; an id that names nothing you may see keeps the
  events whose names match it (for `namespace`, every table id under it). Both may be given.
- The token is a bearer token lineage verifies. Which service-account tokens it admits is LH-474 (#600).

## The cursor rule

```json
{"events": [...], "next_cursor": 1043, "oldest_seq": 812}
```

- **Always pass `next_cursor` back as `since`.** It is the last seq this page covered, including events
  your filters or your grants hid, so the next poll never re-reads or skips one.
- **`next_cursor` equal to the `since` you sent, with no events, means you are caught up.** Poll again later.
- **`seq` is the only ordering promise.** A row's seq is its Lance stable row id plus one, which Lance assigns
  in commit order (`lance_docs/lance/format/table/row_id_lineage.md`, "Row ID Assignment"): no event appears with a smaller seq
  than one you have already read. Seq numbers can have holes; a hole is not a lost event.
- **Where to start.** To read everything the feed still holds, start at `since = oldest_seq - 1`; to read
  only what arrives from now on, start at the highest `seq` of a newest-first read (`GET /events?limit=1`).
- **A cursor below `oldest_seq - 1` may have lost events to retention.** The feed deletes old rows, and a
  seq hole just below `oldest_seq` looks the same, so this is a possible loss rather than proof. Treat it as
  one: reconcile the tables you follow from the catalog (`DescribeTable`, `ListTableVersions`).
- **A cursor beyond the feed's head came from another feed.** A `since` larger than the newest seq the feed
  holds is answered with no events and `next_cursor` equal to that newest seq, lower than the `since` you
  sent. The feed was rebuilt or restored; re-read it from `oldest_seq - 1`, and expect to see events again
  that you have already handled. A notifier walking the feed does exactly this.

## What you can see

An event is returned only if your subject has `can_get_metadata` on every governed table it names, checked on
`table:<uuid>`, the uuid the table's `rask_lance` facet carries (ADR 0173 §10). Inputs from outside the lakehouse are exempt
when the event payload is returned; with `summary=true` the payload is dropped, and the event is governed on the uuids
lineage recorded for it. An event naming a governed table it recorded no uuid for is hidden. Hidden events are never
returned, with any filter; the cursor still moves past them, and a seq number discloses nothing about a table.

## A feed row

| field | meaning |
| --- | --- |
| `seq` | the feed position (see the cursor rule) |
| `event_type` | the row kind's state, below |
| `event_time` | the producer's time for the event, an ISO-8601 string |
| `job` | `<job namespace>/<job name>`, or `null` on a dataset change |
| `author` | an attribution label: the `rask_author` facet's `name`, else the first owner of an `ownership` facet |
| `inputs`, `outputs` | the table ids the event reads and writes |
| `table_uuids`, `namespace_uuids` | the uuids of the governed tables the event names and of their namespaces |
| `unresolved_tables` | the governed tables the event named that resolved to no uuid (an outside producer's name its credential could not resolve), by name |
| `event` | the stored OpenLineage event; the empty object `{}` with `summary=true` |

The `rask_lance` facet below is rask's own: `run.facets.rask_lance` on a run, `dataset.facets.rask_lance` on a dataset
change. Its `version` is the **Lance version the write committed**, an integer, and is the value to act on:
open the table at that version, never "latest". It is absent when the catalog could not identify the commit.
The `rask_lance` and `rask_author` facets have published schemas, `spec/facets/rask/RaskLanceFacet.json` and
`RaskAuthorFacet.json`, served under the git tag `facets-1.0.0` that each facet's `_schemaURL` names.

Every governed dataset an event names carries `tableUuid` and `namespaceUuid` in its own `rask_lance` facet
(`outputs[].facets.rask_lance`, `inputs[].facets.rask_lance`, `dataset.facets.rask_lance`): the uuids the catalog minted for the table
and its namespace ([ADR 0173](adr/0173-tables-and-namespaces-are-keyed-by-a-minted-uuid.md)). A table's name can be
renamed or taken by another table; its uuid cannot, so key what you keep about a table on `tableUuid`. A uuid is
absent when the catalog could not read it. The OpenLineage dataset `name` stays the table id.

Every dataset the catalog and maintenance name is under one OpenLineage `namespace`, the catalog's endpoint:
`lance-namespace://<host>/api/catalog`, the release's public host ([[LH-553]]; OpenLineage names a catalog's tables by the
catalog serving them, https://openlineage.io/docs/spec/naming). Two estates' `acme$bronze$events` are then two datasets
in one graph backend. An event that names a table's location (a create, a write, a register) also lists
it in the dataset's standard `symlinks` facet as OpenLineage's clients name a storage location, type `LOCATION`:
`s3://<bucket>` and the key, or `file` and the path. So an engine that reads the table by its location (Spark, Ray or
DataFusion through the namespace) names the same dataset in the graph the feed is forwarded to: Marquez joins a dataset
by every identifier it was first seen under (`DatasetSymlinkDao`, 0.51.1). A drop or a deregister names no location;
the event that made the table laid its symlink, and a rename keeps the location, so in Marquez the location stays
joined to the name it was first seen under. A rename is one dataset change on the new name whose standard
`lifecycleStateChange` is `RENAME`, with the old name as `previousIdentifier` (LH-554); Marquez 0.51.1 reads only `DROP`
from that facet (`OpenLineageDao`), so there the new name is a dataset of its own, and the old name is not marked
deleted.

### A write that committed rows

`event_type` is the run state (`START`, `RUNNING`, `COMPLETE`, `FAIL`, `ABORT`) and `event` is an
OpenLineage `RunEvent` whose `producer` is the catalog's emitter
(`https://github.com/AI-Riksarkivet/rask/tree/main/services/catalog/src/catalog/core/lineage_emit.py`):

- `outputs[0].name`: the table id, byte-for-byte the catalog's id, as the table was named when the event was made.
  `outputs[0].facets.rask_lance` carries `tableUuid` and `namespaceUuid`, which a rename keeps: the table's OpenFGA object
  is `table:<tableUuid>`, never its name (ADR 0173 §8, §10).
- `run.facets.rask_lance`: `operation` (the catalog operation: `insert`, `merge_insert`, `update`, `delete`, ...;
  `create_table` when the table's first version holds rows, whether the catalog's `create` door wrote them or a
  client committed them through `version/create`),
  `version`, `ref` (the branch, absent for main), `branchIdentifier` (tells two incarnations of one branch
  name apart), `project`.
- `run.facets.parent`: the standard `ParentRunFacet` naming the writer's own run, when the commit declared one: the
  spec Context headers `x-rask-run-id` (a UUID), `x-rask-job-namespace` and `x-rask-job` on a catalog door, or the
  transaction properties `rask.run_id`, `rask.job_namespace` and `rask.job` on a stock client's `version/create`, all
  three or none (LH-554). A graph backend files the catalog's commit run under the pipeline's run by it.
- `outputs[0].facets.version.datasetVersion`: the same version as a string, when known.
- `run.facets.rask_author.sub`: the subject of the verified token that made the call.
- `inputs`: the tables the write derived from, at their versions.

### A version a pipeline marked ready

The feed carries commits. Which version is ready is the pipeline's own tag, under a name it chooses
([`WRITE-GOVERNANCE.md`](WRITE-GOVERNANCE.md) § Marking a version ready,
[ADR 0212](adr/0212-publication-goes-and-a-tables-data-contract-is-checked-on-every-commit.md)), and a tag commits no
version, so no feed row announces one. A consumer that should read only what its producer marked opens the tag
(`version="stable"`) when it runs, or reads the tag's version through `GetTableTagVersion` and follows the feed up to
it.

### A dataset change

A schema or lifecycle change that committed no rows (a create with no rows, a drop, a rename, ...). `event_type` is
`COMPLETE`, `job` is `null`, and `event` is an OpenLineage `DatasetEvent` with no `run`: the table is `dataset.name`, and the
`rask_lance` and `rask_author` facets sit on `dataset.facets`. A rename's `dataset.facets.lifecycleStateChange` is `RENAME`
and names the old name as `previousIdentifier` (`namespace`, `name`), so a follower filtering on the old name reads the
rename by it.

### Events from other producers

Events posted to `POST /api/lineage/api/v1/lineage` by other OpenLineage producers appear in the same feed.
Their `rask_author.sub` is bound to the posting token, and each governed dataset's `tableUuid` and `namespaceUuid` are the
ones its name resolved to through the catalog with that token when lineage took the event in, whatever the producer
claimed. A name the token cannot resolve (a service account's token is lineage's audience, which the catalog refuses)
is recorded without a uuid. A governed table another producer names by any identifier (an input, an output, a
`symlinks` entry, a `columnLineage` upstream, a `lifecycleStateChange`'s `previousIdentifier`) is decided as that table
before the event is recorded, so a rename's old name, which no table holds once the rename landed, is named only by the
catalog's own signed announcement. Every other facet is that producer's own claim.

A dataset another producer names by a storage location, and every identifier its `symlinks` facet lists, is decided on
the table it names, because the forwarded graph joins them to that table: lineage asks the catalog which table a
location holds (`POST /management/v1/decisions/locate`, on the `governance_prober` role), and resolves a symlinked
catalog name as the poster. Recording one the poster may not see is refused 403, as naming the table by its id is, and
a dataset named by a location a table holds carries that table's `tableUuid` in the feed; a location no table holds is
an outside source, and so is a dataset under another catalog's `lance-namespace://` host. Every table the catalog
answered for a location or a symlink is in the row's `table_uuids`, and a reader is shown the row, whole or as a
summary, only if it may see each of them: naming a table by an alias shows nobody an event they could not see had it
named the table by its id.

## Delivery

- Each write's announcement is a row the catalog owes the bus
  ([ADR 0230](adr/0230-the-catalogs-governance-records-live-in-postgres.md) §7), written signed right after the Lance
  commit, in a transaction of its own, and published by the door once that transaction commits; a publish the bus did
  not take leaves the row for the catalog's relay (below). From there, delivery into the feed is at least once, and
  lineage records each event once (an insert-only merge on the row's key), so a redelivery lands no second row. A write
  nobody authenticated, where the catalog signs, is announced unsigned and held by no row: the relay sends only what
  verifies as the catalog's own. With the catalog's database not answering after the commit, the announcement is
  published once with no row behind it, and the door answers as it would have.
- A Lance commit is the object store's and shares no transaction with the database, so a crash between the commit and
  its row loses that announcement, not the write: the catalog recorded the
  caller it authorized the commit for and the commit names its operation, and the catalog's reconcile timer (`catalog.commitReconcile`, every 10 minutes by default) announces
  every committed version older than `catalog.commitReconcile.graceSeconds` that the catalog's database holds no
  provenance row of, from the table's version log (LH-497). That row is written in one transaction with the commit's row
  of events owed, so the reconcile reads no other service's table and runs whether or not lineage runs. It reads the tables a door committed to lately; a walk of every table
  (`catalog.commitReconcile.walkPeriodSeconds`, hourly by default) does the same and is what counts a version written
  past every door. A write's run id is derived from its commit (the table's uuid, ref, ref incarnation and
  version, keyed by a secret only the catalog holds), so the write's own announcement and a re-announcement are one
  run and land one row, whichever arrives first. The reconcile announces such a version by the state of the row of its
  id: where no row stands it writes one owed and publishes it, as a door does (a row the bus then does not take is
  the relay's, and not counted as re-announced); where a row stands owed it does nothing,
  since the relay sends it, and does not count it as re-announced; a commit whose row was sent or refused has its
  provenance recorded and is not announced again, a refused one waiting for the estate admin at the refused events door.
  An event published with no row (the database refused the row after the commit) has no provenance either, so it is
  announced again: the stream then may hold it twice under one id, which a follower identifies once by that id. A versioned dataset change carries its commit's time as `eventTime`
  for the same reason. A re-announcement names the same commit, at the same version and for the same author, as the
  write's own announcement would: the catalog signs it only for the caller it recorded authorizing that commit, at that
  version and for the manifest it judged. Where the catalog authenticates its callers, a version it recorded no author
  for, whatever `rask.author` or transaction uuid it carries, is never announced: it is counted unauthored, which pages
  the estate's operator (LH-550). A table registered over a dataset written elsewhere is
  looked at from its register on (LH-550): the versions it held then were committed past the catalog, so none is
  announced, whatever author it names, and the register's own `register_table` event is the one the feed carries.
- A table's lifecycle markers (a declare, a register, a rename, a drop, a deregister, an undrop) and the control
  events the doors that change grants, roles, projects and principals send are filed before their change, as rows of
  the events the catalog owes written `intended` in a transaction that commits before the change
  ([ADR 0205](adr/0205-a-changes-announcements-are-filed-before-it-and-a-failed-doors-are-finished.md), ADR 0230 §7).
  The door marks each owed and publishes it once its change is made; a door whose change is itself a row (an
  offboarding, a role's end, a project's create or delete, a warehouse's delete) marks it owed in that change's own
  transaction. A door that fails after its change has them sent by the catalog's relay of events owed within about
  15 minutes, once the store shows the change landed: a filing is judged only once its lease has passed (15 minutes,
  `announcement_intents.LEASE`, the location claim's `LEASE`), on the relay's next tick, as the events the door built:
  a marker's run id and a control event's `event_id` are the ones the door would have sent, so a copy that did go out
  lands one row; the namespace and warehouse cascades file theirs the same way. A filing whose change did not land is
  deleted unsent. A drop's or a deregister's announcement is sent once the table is registered under no name, and the store
  cannot tell who retired it: when such a door died and another request then deregistered or destroyed the same table,
  both announcements go out, under different ids, and the dead door's names its own verb. A follower that must not miss
  a table coming or going still reads `ListTables` and `DescribeTable` as the truth, and the marker as its cue.
- Every control event on `catalog.control.v1` the catalog sends, every lifecycle marker a door files and every write's
  announcement is a row it owes the bus
  ([ADR 0230](adr/0230-the-catalogs-governance-records-live-in-postgres.md) §7): written in the transaction of the
  change it announces where that change is a row of the catalog's database (a principal's offboarding, a role, a data
  contract, a maintenance policy, a project, a warehouse), right after the change otherwise, and published by its door
  once that transaction commits. A change that rolled back announces nothing. The catalog's relay
  (`catalog.eventsRelay.periodSeconds`, 10 s by default) publishes what the bus did not take, in the order the rows were
  written, under each event's `event_id` as the message id, so a copy sent twice inside the stream's two-minute duplicate
  window is stored once, and a reader keys on `event_id` beyond it. A row the bus can never take (past its size, or not
  signed by the catalog's own key) is refused and kept: the estate admin lists it at
  `GET /management/v1/events-owed/refused` and asks for it again at `POST /management/v1/events-owed/{event_id}/retry`.
  The event's content and the targeting fields below are the same whichever sends it.
- **Order.** A door publishes its own row in its request, after its commit, so while the bus takes what each door
  publishes, writes made one after another reach the bus in the order they were committed; two requests committing to
  one table at once publish in whichever order their requests finish. A row whose door's publish failed is sent later
  by the relay, in the order the rows were written, after events of later commits that published at once, and an event
  the reconciler recovers arrives later still; either takes a new, larger seq. So no reader may rely on arrival order:
  order the writes of one table by `rask_lance.version`, never by `seq` or by the bus's sequence.
- The feed keeps rows for `services.lineage.eventsRetentionDays` of arrival time (default 7), and longer for a row the
  configured graph backend has not taken yet, so a follower
  that stops for longer can find its cursor below `oldest_seq - 1` (see the cursor rule).

## Telling people: the notifier contract

A notifier tells a person what the lakehouse did: a run wrote a table they may read, a grant changed what they may do.
The lakehouse runs no notifier. It publishes its events, the fields in them that name whom each is about, and the
authorization verbs a notifier asks before it tells anyone; a notifier is a client of all three, deployed in its own
release ([ADR 0190](adr/0190-the-notifications-inbox-is-a-client-of-the-lakehouses-events.md)). This repository hosts
none: the console's bell lists only the reader's own writes, kept in the browser
([ADR 0193](adr/0193-the-inbox-is-retired-and-the-console-joins-the-product.md)).

An event that names nobody is undeliverable, whoever subscribes to it: coverage is decided by the producer that stamps
these fields, never by the notifier.

### Whom a run names

On a run event (a dataset change carries the same facets on `dataset.facets`, and has already happened when it is
emitted):

| field | names |
| --- | --- |
| `eventType` | the run's state: `COMPLETE`, `FAIL` and `ABORT` end it |
| `run.facets.rask_author.sub` | the principal lineage verified as the run's author, `<idp-id>~<user id>`: the posting token's subject on its HTTP door; on the bus the signer, or the person the catalog authenticated, which only the catalog may sign for ([LINEAGE.md](LINEAGE.md) § Signed events). `rask_author.name` and an `ownership` facet are attribution, never an address |
| `run.facets.rask_lance.originator` | the person a run was done for, when a service authored it as itself |
| `run.facets.rask_lance.project` | the tenant the run wrote in, whose members may choose to watch it; a run without one reaches no watcher |
| `outputs[].facets.rask_lance.tableUuid` | each table the run wrote, as the object `table:<tableUuid>` every check is asked on; an output without one names no object a grant could reach |

A value is an address only when it is one person's principal: `<idp-id>~<subject>`, where the idp id is `[a-z0-9-]+`
(so the first `~` ends it) and is neither `kubernetes` (a service account) nor ends in `-client` (an issuer's client
signed in for itself, ADR 0208), and the subject is non-empty and carries no control character. A role literal, a service account's
principal, a userset, an OpenFGA object id and `*` address nobody.

### Whom a control event names

The catalog announces each governance change on the `catalog.control.v1` topic as a `CatalogControlEvent` (maintenance
announces its purges there too), after the change succeeds, signed by the role `control_signer_role` names for its
action. Most actions name an object and nobody.
These name a person in `extra.subject`, the OpenFGA user the change concerns (`user:` and the principal key
percent-encoded, which `fga_ids.subject_of` decodes, or a userset):

| `action` | `extra.subject` |
| --- | --- |
| `grant_added`, `grant_revoked` | the principal or userset the grant names; `extra.relation` is the rung and `object_id` the object |
| `erasure_release_scheduled` | one event per person the release costs (the erasure's requester and each table owner), with the deadline in `extra.due_at` |
| `principal_deleted` | the principal the estate admin offboarded: nobody is left to tell, so a notifier erases what it keeps for them |

An event's `actor` is who made the change, spelled as `extra.subject` is: the OpenFGA user of the caller the catalog
authenticated, which every grant naming that caller holds, so an actor, a subject and a grant name one person by one
string ([[LH-608]]). The doors answer who acted on a record the same way: a trash entry's `dropped_by`, a protection's
`set_by` and `protected_by`, an erasure obligation's `requested_by`, a contract's `set_by` and a label definition's
`defined_by`. A service acting for itself names itself (`system:declaration`, `service:maintenance`) or no actor, and a
stack that authenticates nobody names no actor (a trash entry and a protection say `anonymous`). The actor is who
acted, never whom to tell: a notifier targets `extra.subject`. A role's `created_by` and an offboarding record's
`deleted_by` name the principal key itself, as the audit trail does, and so does lineage's run feed (§ Whom a run names);
where no caller was verified, each names `anonymous`, the one spelling the trail gives an unverified caller.

### What a notifier asks

A notifier holds no OpenFGA credential. It asks the catalog's decision door as its own identity, on roles granted to
that identity at the catalog's access doors ([[LH-563]]); no values file grants one and no upgrade revokes one. A
notifier serving every tenant holds them on the estate root, granted at the estate admin's tuple door
(`POST /management/v1/access/tuples`). One serving some tenants holds `decider` on their projects or warehouses
(`POST /management/v1/projects/{id}/access/grant`, `POST /management/v1/warehouse/{id}/access/grant`), and is answered
about their objects alone: every other object is answered refused, as one that does not exist is.

| role | route | what it asks |
| --- | --- | --- |
| `decider` | `POST /management/v1/decisions/check` | `can_be_notified` on each `table:<uuid>` a run names, for each person it would tell, and `member` on `project:<id>` for a watcher. `can_be_notified` is the lakehouse's verb for any notifier: a stake in the object itself (`reader`), never a grant on something beneath it |
| `member_expander` | `POST /management/v1/decisions/list-users` | the people a userset in `extra.subject` holds |
| `event_reader` | lineage's `GET /events/projection` | the whole run feed, below |

### The whole run feed

`GET /api/lineage/events/projection?since=<seq>&limit=<n>` is the feed without the per-dataset filter, for an account
holding `event_reader` (`can_read_event_feed` on the estate root). The governed `GET /events` shows a service only the
tables its own grants reach, so a notifier walking it would never see a run in a warehouse it holds nothing on. Each row
is `{seq, event}`, the event cut to what deciding whom to tell reads: `eventType`, `eventTime`, `producer`, the run id
with its `rask_author`, `rask_lance`, `parent` and `rask_signature` facets, and each output's name and namespace with its
own `rask_lance` facet (for a dataset change, the dataset's name, namespace and its `rask_author`, `rask_lance` and
`rask_signature` facets). The `rask_signature` facet names who lineage verified signed the event when it recorded it,
and only an event recorded from the bus or the outbox carries one; the cut is not a document the signature verifies
over. Nothing describing the data crosses it, and the cursor rule
above holds unchanged. Who is told stays gated per person by `can_be_notified`, so the role widens what the notifier
observes and never what a person receives.

The bus carries the run events too, on `lineage.events.v1`, but only the feed holds the ones producers post over HTTP,
so a notifier that must not miss a run walks the feed. The topics are internal, and nothing about them is a contract.
The NATS stream Job removes only a consumer that carries the release's mark (`rask.dev/release`) and that the chart no
longer declares (`chart/templates/nats-stream-job.yaml`), so a consumer a subscriber outside the release creates on a
stream is left in place, reading a topic that may change with any release.

### The envelope on the bus

On the bus each event rides a [CloudEvents 1.0](https://github.com/cloudevents/spec/blob/v1.0.2/cloudevents/spec.md)
envelope in structured mode: the message is the envelope as JSON (`application/cloudevents+json`), and the event its
producer signed is the envelope's `data`, unchanged. Every attribute is read off the event, so a relay's copy of an
event rides the envelope its first publish rode.

| attribute | on `lineage.events.v1` | on `catalog.control.v1` |
| --- | --- | --- |
| `id` | the event's identity (§ An event's identity) and its state: `<identity>@<eventType>`, followed by `@<eventTime>` for a state that ends no run (`START`, `RUNNING`, `OTHER`, which is also the state of an event declaring none); `<identity>@COMPLETE` for a dataset change | the event's `event_id` |
| `source` | the event's OpenLineage `producer` (`rask/lineage` for an event naming none) | `rask/catalog` or `rask/maintenance`: the role that signs the action |
| `type` | `rask.lineage.run.<state>.v1`, the state in lower case (`rask.lineage.run.complete.v1`); `rask.lineage.dataset.v1` for a dataset change | `rask.catalog.control.<action>.v1` |
| `subject` | `table:<tableUuid>` when the event writes or changes exactly one table the catalog named by a uuid; absent otherwise | the event's `object_id`; absent when it is empty |
| `time` | the event's `eventTime` when it names an instant, offset included; absent otherwise | the event's `occurred_at` |
| `dataschema` | the event's `schemaURL` | absent |

- **`id` is the message's `Nats-Msg-Id`**, which a stream deduplicates on inside its duplicate window (two minutes): one
  event published twice inside it is stored once. A run's `START` and its `COMPLETE` share a run id and are two events,
  which is why the state is part of it. One event is told under one id by design: every failure of maintenance's pass
  over a table carries the run id derived from that table, so a failure repeated inside the window is stored once, as
  the feed keeps its row once. A publisher counts a publish the stream answers as a duplicate as delivered only when
  the stored message carries the same event (`lakehouse.events.bus` reads it back), so a repeat that differs stays staged
  where its lane stages, and its relay delivers it once the window has passed. The id is the key lineage's feed keeps the row of a run's event, and of a signed dataset
  change, under, so a reader of the bus and a walker of the feed key those alike; the feed keys an unsigned dataset
  change under the subject it was recorded for as well.
- **A signature covers `data`, never the envelope.** Verify the event; an envelope attribute is a routing hint that
  anything able to publish can write.
- **`traceparent` and `tracestate`** (CloudEvents' distributed tracing extension) carry the W3C trace context of the
  publish, which runs in the trace of the request that caused the event (ADR 0209): its trace id is the one the
  request's log lines, audit records (`audit.trace_id`), problem body (`instance`) and commits (`rask.traceparent`) carry.
  A relay's copy of a staged event is published in the trace the event was staged under, so it carries the same trace
  id as the first publish would have. Any other attribute a reader finds on a message carries no contract.
- **A `type` ends in its version.** A change that breaks a reader of an event or of its envelope is a new version.

### The names that carry the contract

A client reads these events with no import from the lakehouse: this section and the facet schemas
(`spec/facets/rask/`) are the contract. Inside the lakehouse its producers and doors share one definition of each
name, in the `lakehouse` library:

- `lakehouse.events.cloud_events`: `CloudEvent`, and `lineage_envelope` and `control_envelope`, the one derivation of each
  lane's envelope (§ The envelope on the bus above), which a producer's publish and a relay's copy share;
- `lakehouse.events.control_events`: `CatalogControlEvent`, `ControlAction`, `CONTROL_TOPIC` and `control_signer_role`;
- `lakehouse.events.lineage_events`: the `rask_lance` and `rask_author` facet keys and their schema URLs, `dataset_uuids`
  and `with_dataset_uuids`, and `event_identity` and `static_event_id`, the one derivation of an event's identity
  (§ An event's identity below), so a notifier reading the bus and one walking the feed key a change alike;
- `lakehouse.governed.subjects`: `is_person_subject`, the address rule above;
- `lakehouse.events.signature_doors`: `SignatureDoorSettings`, a verifying door's mode (`RASK_SIGNATURE_DOORS`) and the
  identities that sign the lakehouse's events (`RASK_EVENT_SIGNERS`, `RASK_EVENT_DELEGATORS`,
  `RASK_CONTROL_SIGNER_ROLES`), against which a notifier verifies each event's `rask_signature` (`lakehouse.events.signing`)
  before it tells anyone. Each signer's public key is the secret `signing-public-<key name>` (the signer's
  ServiceAccount name, `lance.signingKeys`) in the platform's secret store. No store role the product chart renders
  names a client (`lance.storeReads`), so a notifier's release provisions its own role to read those keys.

### An event's identity

A notifier keys what it delivers by an event's identity and state, and lineage's feed keys a row by the same identity,
so a reader of the bus and a walker of the feed must derive it alike:

- **A run event** is its run: the identity is `run.runId`.
- **A `DatasetEvent`** (a static metadata event) carries no run id, so its identity is derived from its content, never
  minted: the RFC 4122 version-5 UUID, in the namespace `6f0d9bb2-3c47-5f1a-9b8e-4a2d1c7e5f30`, of the UTF-8 string
  `<producer>|<dataset.namespace>|<dataset.name>|<operation>|<eventTime>`, where `<operation>` is the `rask_lance`
  facet's `operation`, every field is taken exactly as the event carries it, and an absent one is the empty string.
  `eventTime` is part of it on purpose: a redelivery carries the same instant and collapses onto one identity, while a
  table dropped and created again carries another and stays a second fact.

Every field a `DatasetEvent`'s identity is derived from can be read by a writer of the table, so an outside producer can
post a change under the identity the catalog's own announcement will carry. The feed keeps the two as two rows: the
catalog's signed announcement is never displaced by a posted one, and a walker of the feed may meet one identity twice.

The signature an event carries is verified as `docs/LINEAGE.md` § Signed events (the `rask_signature` facet) describes.
