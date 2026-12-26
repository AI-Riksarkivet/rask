# The commit-event contract: following writes and telling people

A pipeline that reacts to writes (trigger the next table's build, refresh a cache, run a check) follows the catalog's
commit feed. This page is the contract it polls; rask code is not needed to read it (LH-472, ADR 0156, ADR 0231). It is
also the contract the lakehouse's events publish for any notifier, a client that tells a person what the lakehouse did
([§ Telling people](#telling-people-the-notifier-contract),
[ADR 0193](adr/0193-the-inbox-is-retired-and-the-console-joins-the-product.md)).

## The call

```
GET /api/catalog/management/v1/commit-events?since=<cursor>&limit=<n>[&table=<table-id>][&namespace=<namespace-id>]
Authorization: Bearer <token>
```

- The feed is the commit topic's stream, read by sequence in batches: every announcement the catalog publishes of a
  commit, maintenance's run reports among them, oldest first. Any catalog replica answers any cursor.
- `since` is the last `cursor` you stored. Omitted, the page is the newest `limit` messages: a new follower's baseline.
  `since=0` reads from the oldest message the stream still holds.
- `limit` is 1 to 500, default 100: the most stream messages one call reads. A page serves those of them you may see,
  so it can serve fewer than `limit`, or none, while more follow: see the cursor rule. Unless you read as the
  event-feed account (§ What you can see), a page also names at most 50 distinct tables, one batch of the catalog's
  permission checks: a page after `since` ends before the event that would name one table more, and its `cursor` is the
  last message read before it, so your next poll starts at that event; the page with no `since` serves the newest
  events naming at most 50 tables, its `cursor` at the head. The first event a page would serve is always kept,
  however many tables it names.
- `table` keeps the events naming the table that id (`warehouse$ns$table`) names now, under every name it has had: the
  catalog resolves the id to the table's uuid, which a rename keeps. `namespace` keeps the events naming a table in the
  namespace that id names now, by its uuid. Each resolves as your token sees it, and an id naming nothing you may see
  is refused as an absent one is (404); a namespace filter naming a warehouse is refused (400). Both may be given.
- The token is any bearer the catalog verifies: a person's, or a service account's.

## The cursor rule

```json
{"events": [{"seq": 7101, "event": {...}}], "cursor": 7105, "reset": false}
```

- **Always pass `cursor` back as `since`.** It is the stream's sequence of the last message this page read, served or
  not, so the next poll never re-reads or skips one, and a page your filters or your grants emptied still moves it.
- **`cursor` equal to the `since` you sent, with no events, means you are caught up.** Poll again later. A caller at the
  head costs one request of the stream.
- **`reset: true` means the stream no longer holds what followed your cursor.** Either retention removed it (the stream
  keeps messages for `nats.streamMaxAgeSeconds`, seven days by default): the page reads on from the oldest message the
  stream still holds after your cursor, and its `cursor` is where that read ended. Or the stream was made again, so its
  sequence starts over below your cursor: the page serves nothing, and its `cursor` is the new stream's end, lower than
  the `since` you sent. Either way what you missed cannot be read: rebuild what you keep about the tables you follow from
  the catalog (`DescribeTable`, `ListTableVersions`), then read the feed again from `since=0`.
- **`seq` orders the stream, not the commits.** Seq numbers can have holes (a message you may not see, or one the
  stream removed); a hole is not a lost event. Order the writes of one table by `rask_lance.version` (§ Delivery).
- **Where to start.** To read only what arrives from now on, take the `cursor` of a call with no `since` and `limit=1`;
  a `cursor` of 0 there names no place (an empty stream, or a newest message the catalog cannot verify yet), so ask the
  same again on your next poll rather than send `since=0`. To read everything the stream still holds, start at
  `since=0`, which reads from its oldest message, oldest first.
- **Delivery is at least once.** A message published twice outside the stream's two-minute duplicate window is served
  twice. Identify an event by its envelope's `id` (§ The envelope on the bus) and act on each id once.

## What you can see

An event is served only if your subject holds `can_get_metadata` on every table it names, checked on `table:<uuid>`,
the uuid each dataset's `rask_lance` facet carries (ADR 0173 §10): its outputs, its inputs and, for a dataset change,
its `dataset`. An event in which any dataset carries no table uuid (an input the catalog could not identify, a source
outside the lakehouse), or that names no table at all, is served only to the event-feed account, since no grant can be
asked about such a dataset. A grant revoked takes effect at your next read. Hidden events are never served, with any
filter; the cursor still moves past them, and a seq number discloses nothing about a table. **The cursor does disclose
the estate's commit volume**: any signed-in caller, one holding no grant at all included, sees it move by every message
the stream takes, so it can tell how many events pass, and when, though not what they name.

**The event-feed account.** A subject holding `can_read_event_feed` on the estate root (the estate's owner, and an
account granted `event_reader`) is served every event whose signature verifies, with no per-table judging; the filters
still apply. It is served whole events, as every reader is: each output's schema facet and its storage location among
them, in every warehouse, so granting `event_reader` discloses every table's schema and location on the estate. No cut
of the event is served in its place (ADR 0231): a client's lineage tool reads this account and needs the OpenLineage
event whole. A notifier that tells people about every tenant reads the feed this way (§ What a notifier asks).

**Signatures.** Every event is served as its producer signed it. The catalog verifies each against the published keys
of the signers the estate lists before serving it, under the rule its other verifying doors apply
(`RASK_SIGNATURE_DOORS`): an event that does not verify is passed over, and one whose signers' keys cannot be read yet
ends the page before it, so it is served once they can be.

When the bus does not answer the read, or the catalog is named no bus, the call is answered 503 (code 17) with
`Retry-After`; nothing you follow is lost while the stream keeps it. Each catalog replica serves a few pages at once
(`catalog.commitFeed.maxConcurrentPages`, two by default), apart from its writes: a page past them is answered 429
(code 21) with `Retry-After`, and is read again unchanged on the retry.

## A feed row

| field | meaning |
| --- | --- |
| `seq` | the message's sequence on the commit topic's stream (see the cursor rule) |
| `event` | the CloudEvents envelope the producer published, unchanged (§ The envelope on the bus): `specversion` (`1.0`), `datacontenttype` (`application/json`), `id`, `source`, `type`, `subject`, `time`, `dataschema`, `traceparent` and `tracestate` where the publish carried them, and the OpenLineage event its producer signed as `data` |

What a row is about is read from its event: the run's state is `data.eventType` (a dataset change has none), its time
`time` (or `data.eventTime`), its job `data.job` (a dataset change has none), its author `rask_author.sub`, the table it
wrote `data.outputs[].name` (or `data.dataset.name` on a dataset change), and what the catalog did the `rask_lance`
facet's `operation`.

The `rask_lance` facet below is rask's own: `run.facets.rask_lance` on a run, `dataset.facets.rask_lance` on a dataset
change. Its `version` is the **Lance version the write committed**, an integer, and is the value to act on:
open the table at that version, never "latest". It is absent when the catalog could not identify the commit.
The `rask_lance` and `rask_author` facets have published schemas, `spec/facets/rask/RaskLanceFacet.json` and
`RaskAuthorFacet.json`, at version 1.0.0, which each facet's `_schemaURL` names as `urn:rask:facets:1.0.0:<file>`: a
name with no host, which a reader resolves to that file in the release it runs against.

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
DataFusion through the namespace) names the same dataset in a lineage graph built from the feed: Marquez joins a dataset
by every identifier it was first seen under (`DatasetSymlinkDao`, 0.51.1). A drop or a deregister names no location;
the event that made the table laid its symlink, and a rename keeps the location, so in Marquez the location stays
joined to the name it was first seen under. A rename is one dataset change on the new name whose standard
`lifecycleStateChange` is `RENAME`, with the old name as `previousIdentifier` (LH-554); Marquez 0.51.1 reads only `DROP`
from that facet (`OpenLineageDao`), so there the new name is a dataset of its own, and the old name is not marked
deleted.

### A write that committed rows

The envelope's `type` names the run state (`rask.lineage.run.complete.v1`; the states are `START`, `RUNNING`,
`COMPLETE`, `FAIL`, `ABORT`) and its `data` is an OpenLineage `RunEvent` whose `producer` is the catalog's emitter
(`urn:rask:catalog`):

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

A pipeline's insert into `acme$silver$orders` from `acme$bronze$orders` at version 12, under its run `pipelines/nightly`,
as the feed serves it (each facet's `_producer` and `_schemaURL` left out here; a served event carries them, and the
`rask_signature` facet the catalog signed it with):

```json
{
  "seq": 7101,
  "event": {
    "specversion": "1.0",
    "datacontenttype": "application/json",
    "id": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a10@COMPLETE",
    "source": "urn:rask:catalog",
    "type": "rask.lineage.run.complete.v1",
    "subject": "table:9e6d2c71-4f08-4b3a-a5e1-2d7c9b0f6e43",
    "time": "2026-11-30T09:14:02.511204Z",
    "dataschema": "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent",
    "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    "data": {
      "eventType": "COMPLETE",
      "eventTime": "2026-11-30T09:14:02.511204+00:00",
      "producer": "urn:rask:catalog",
      "schemaURL": "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent",
      "run": {
        "runId": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a10",
        "facets": {
          "rask_lance": {
            "operation": "insert",
            "version": 7,
            "project": "acme"
          },
          "processing_engine": {
            "name": "lance",
            "version": "14.0.3"
          },
          "parent": {
            "run": {
              "runId": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07"
            },
            "job": {
              "namespace": "pipelines",
              "name": "nightly"
            }
          },
          "rask_author": {
            "name": "dex~alice",
            "sub": "dex~alice"
          }
        }
      },
      "job": {
        "namespace": "lance-catalog",
        "name": "insert.acme$silver$orders"
      },
      "inputs": [
        {
          "namespace": "lance-namespace://lakehouse.example/api/catalog",
          "name": "acme$bronze$orders",
          "facets": {
            "version": {
              "datasetVersion": "12"
            },
            "rask_lance": {
              "tableUuid": "5b1f0c3e-2a44-4d6e-9f51-0c7a8e2d4b19",
              "namespaceUuid": "a4c2e8f0-7b13-4e59-8d2a-6f1b3c9e0d57"
            }
          }
        }
      ],
      "outputs": [
        {
          "namespace": "lance-namespace://lakehouse.example/api/catalog",
          "name": "acme$silver$orders",
          "facets": {
            "version": {
              "datasetVersion": "7"
            },
            "datasetType": {
              "datasetType": "TABLE"
            },
            "rask_lance": {
              "tableUuid": "9e6d2c71-4f08-4b3a-a5e1-2d7c9b0f6e43",
              "namespaceUuid": "c7e1a9d3-5b26-4f80-9c4e-1a8d6b2f0e75"
            }
          }
        }
      ]
    }
  }
}
```

### A version a pipeline marked ready

The feed carries commits. Which version is ready is the pipeline's own tag, under a name it chooses
([`WRITE-GOVERNANCE.md`](WRITE-GOVERNANCE.md) § Marking a version ready,
[ADR 0212](adr/0212-publication-goes-and-a-tables-data-contract-is-checked-on-every-commit.md)), and a tag commits no
version, so no feed row announces one. A consumer that should read only what its producer marked opens the tag
(`version="stable"`) when it runs, or reads the tag's version through `GetTableTagVersion` and follows the feed up to
it.

### A dataset change

A schema or lifecycle change that committed no rows (a create with no rows, a drop, a rename, ...). The envelope's `type`
is `rask.lineage.dataset.v1` and its `id` ends `@COMPLETE`, and its `data` is an OpenLineage `DatasetEvent` with no
`run` and no `job`: the table is `dataset.name`, and the `rask_lance` and `rask_author` facets sit on `dataset.facets`. A
rename's `dataset.facets.lifecycleStateChange` is `RENAME` and names the old name as `previousIdentifier` (`namespace`,
`name`). The table's uuid is unchanged by the rename, so a follower filtering on the table reads the rename by it.

The rename of `acme$silver$orders` to `acme$silver$orders_v2`, as the feed serves it:

```json
{
  "seq": 7102,
  "event": {
    "specversion": "1.0",
    "datacontenttype": "application/json",
    "id": "cc84d2fc-9a11-517d-a972-6864f63b8e96@COMPLETE",
    "source": "urn:rask:catalog",
    "type": "rask.lineage.dataset.v1",
    "subject": "table:9e6d2c71-4f08-4b3a-a5e1-2d7c9b0f6e43",
    "time": "2026-11-30T09:20:41.006118Z",
    "dataschema": "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/DatasetEvent",
    "data": {
      "eventTime": "2026-11-30T09:20:41.006118+00:00",
      "producer": "urn:rask:catalog",
      "schemaURL": "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/DatasetEvent",
      "dataset": {
        "namespace": "lance-namespace://lakehouse.example/api/catalog",
        "name": "acme$silver$orders_v2",
        "facets": {
          "lifecycleStateChange": {
            "lifecycleStateChange": "RENAME",
            "previousIdentifier": {
              "namespace": "lance-namespace://lakehouse.example/api/catalog",
              "name": "acme$silver$orders"
            }
          },
          "datasetType": {
            "datasetType": "TABLE"
          },
          "rask_lance": {
            "tableUuid": "9e6d2c71-4f08-4b3a-a5e1-2d7c9b0f6e43",
            "namespaceUuid": "c7e1a9d3-5b26-4f80-9c4e-1a8d6b2f0e75",
            "operation": "rename_table",
            "project": "acme"
          },
          "rask_author": {
            "name": "dex~alice",
            "sub": "dex~alice"
          }
        }
      }
    }
  }
}
```

### Events from other producers

The feed serves what is on the commit topic: the catalog's announcements of its own commits and maintenance's of its
passes, each signed by a signer the estate lists. The lakehouse takes no OpenLineage event from another producer: a
pipeline reports its own runs to a lineage tool of its own (ADR 0231). A pipeline's own run reaches a follower through
the catalog: the run it names in the spec
Context or the `rask.*` transaction properties of its commit is the announcement's `parent` run facet.

## Delivery

- Each write's announcement is a row the catalog owes the bus
  ([ADR 0230](adr/0230-the-catalogs-governance-records-live-in-postgres.md) §7), written signed right after the Lance
  commit, in a transaction of its own, and published by the door once that transaction commits; a publish the bus did
  not take leaves the row for the catalog's relay (below). From there, delivery into the feed is at least once: the
  stream stores a copy published twice inside its two-minute duplicate window once, and a follower identifies an event
  beyond it by its envelope's `id`. A write
  nobody authenticated, where the catalog signs, is announced unsigned and held by no row: the relay sends only what
  verifies as the catalog's own. With the catalog's database not answering after the commit, the announcement is
  published once with no row behind it, and the door answers as it would have.
- A Lance commit is the object store's and shares no transaction with the database, so a crash between the commit and
  its row loses that announcement, not the write: the catalog recorded the
  caller it authorized the commit for and the commit names its operation, and the catalog's reconcile timer (`catalog.commitReconcile`, every 10 minutes by default) announces,
  from the table's version log, every committed version between `catalog.commitReconcile.graceSeconds` and
  `horizonSeconds` old (10 minutes to a day by default) that the catalog's database holds no provenance row of (LH-497).
  An insert with no `Idempotency-Key` is the exception: Lance commits it before the catalog can record who asked, so a
  crash right there leaves a version the timer counts and does not announce. The provenance row is written in one
  transaction with the commit's row of events owed, so the reconcile reads no other service's table. It reads the tables a door committed to lately; a walk of every table
  (`catalog.commitReconcile.walkPeriodSeconds`, hourly by default) does the same and is what counts a version written
  past every door. A write's run id is derived from its commit (the table's uuid, ref, ref incarnation and
  version, and the uuid of the transaction Lance recorded for the commit, keyed by a secret only the catalog holds), so
  the write's own announcement and a re-announcement are one run and carry one envelope id, whichever arrives first, and
  two commits that held one version number carry two (§ A restore). Two bounded cases give one commit a second id
  (§ Run ids across releases). The reconcile announces such a version by the state of the row of its
  id: where no row stands it writes one owed and publishes it, as a door does (a row the bus then does not take is
  the relay's, and not counted as re-announced); where a row stands owed it does nothing,
  since the relay sends it, and does not count it as re-announced; a commit whose row was sent or refused has its
  provenance recorded and is not announced again, a refused one waiting for the estate admin at the refused events door.
  An event published with no row (the database refused the row after the commit) has no provenance either, so it is
  announced again: the stream then may hold it twice under one id, which a follower identifies once by that id. A versioned dataset change carries its commit's time as `eventTime`
  for the same reason. A re-announcement names the same commit, at the same version, for the same author and
  the same originator, as the write's own announcement would: the catalog signs it only for the caller it recorded authorizing that commit, at that
  version and for the manifest it judged. Where the catalog authenticates its callers, a version it recorded no author
  for, whatever `rask.author` or transaction uuid it carries, is never announced: it is counted unauthored, which pages
  the estate's operator (LH-550). A table registered over a dataset written elsewhere is
  looked at from its register on (LH-550): the versions it held then were committed past the catalog, so none is
  announced, whatever author it names, and the register's own `register_table` event is the one the feed carries.
- A table's lifecycle markers (a declare, a register, a rename, a drop, a deregister, an undrop), a namespace's create,
  drop and undrop, a table's create (`table_created`), a tag's create, move and delete, a branch's create and a delete
  that destroys it, each tag an erasure's verification drops, each ref an erasure release's tick deletes or recreates, a
  deregister of a table no uuid identifies, and the control
  events the doors that change grants, roles, projects and principals send are filed before their change, as rows of the
  events the catalog owes written `intended` in a transaction that commits before the change
  ([ADR 0205](adr/0205-a-changes-announcements-are-filed-before-it-and-a-failed-doors-are-finished.md), ADR 0230 §7).
  The door marks each owed and publishes it once its change is made; a door whose change is itself a row (an
  offboarding, a role's end, a project's create or delete, a warehouse's create, change or delete, a protection, a data
  contract, a maintenance policy, a label's definition, attachment or removal) owes it in that change's own transaction. A
  namespace create that stopped once its namespace stood is ended by the relay before it is told: the namespace is
  named its parent's child, the edge the door had not written. A table's create is judged landed once its name resolves
  to the uuid the create declared it under and the table's first version carries the create's own attempt
  (`rask.create_attempt`), so a create that stopped before it wrote a table someone else then wrote is told by nobody;
  a tag's or a branch's change once the table's own refs at its location show it (`_refs/tags`, `_refs/branches`,
  [branch_tag.md](../lance_docs/lance/format/table/branch_tag.md)): a create once a ref of that name was created since
  the door filed (a tag's `createdAt`, a branch's `createAt`), a tag's move once it names the version asked for and was
  updated since (`updatedAt`), a delete once no ref of that name and incarnation stands (a tag's `createdAt`, a
  branch's identifier), so another request moving the tag, or creating the name again, inside the lease leaves the
  door's change landed; a table no uuid identifies once its name leads to its location no more and no row holds it. A
  table gone from the store is a definite answer: a ref's delete there landed, and a ref's create or move is told by
  nobody; a create whose table's first version cleanup has removed is told by nobody too, since whose attempt wrote it
  can no longer be shown and a create told twice is worse than one told never. A store that does not answer leaves the
  filing for the next judgement (a door judging an earlier filing answers 503). A door refused before its change
  withdraws its filing. With the control lane off (`LANCE_CONTROL_EMIT_ENABLED=false`) the
  doors file the same rows and the relay judges them all the same, so what it ends (a namespace's `child` edge) never
  waits on the lane's switch; it publishes none of them. A door that fails after its change has them sent by the catalog's relay of events owed within about
  15 minutes, once the store shows the change landed: a filing is judged only once its lease has passed (15 minutes,
  `announcement_intents.LEASE`, the catalog's request lease `request_lease.LEASE`), on the relay's next tick, as the events the door built:
  a marker's run id and a control event's `event_id` are the ones the door would have sent, so a copy that did go out
  lands one row; the namespace and warehouse cascades file theirs the same way. A filing whose change did not land is
  deleted unsent. A filing whose table's location the store does not answer at (an outage, a scope revoked)
  stands, judged again on each tick, and the relay judges the filings after it. In a bucket the store itself says does not
  exist, a filed end is judged landed and a filed create or change is not. A drop's or a deregister's announcement is sent once the table's row is gone or kept only until its bytes are deleted, and the store
  cannot tell who retired it: when such a door died and another request then deregistered or destroyed the same table,
  both announcements go out, under different ids, and the dead door's names its own verb. A ref's delete is the same: a
  dead door's tag or branch delete is announced when another request deleted that ref since. A follower that must not miss
  a table coming or going still reads `ListTables` and `DescribeTable` as the truth, and the marker as its cue.
- Every control event on `catalog.control.v1` the catalog sends, every lifecycle marker a door files and every write's
  announcement is a row it owes the bus
  ([ADR 0230](adr/0230-the-catalogs-governance-records-live-in-postgres.md) §7): written in the transaction of the
  change it announces where that change is a row of the catalog's database (a principal's offboarding, a role, a data
  contract, a maintenance policy, a protection, a label, a project, a warehouse, an erasure release's schedule, a branch
  a delete hides), or filed before the change as above. No producer in the catalog writes one after its change: an
  erasure release's tick, once it recorded the release's plan, files the event of each ref it is about to delete or
  recreate, under the door `release_erasure_pins`, and a tick that stops after a ref moved has it told by the relay
  (the release itself is recorded step by step and finished by the next tick, which files the same changes under the
  same ids). Each is published by its writer once its
  transaction commits. A change that rolled back announces nothing. The catalog's relay
  (`catalog.eventsRelay.periodSeconds`, 10 s by default) publishes what the bus did not take, in the order the rows were
  written, under each event's `event_id` as the message id, so a copy sent twice inside the stream's two-minute duplicate
  window is stored once, and a reader keys on `event_id` beyond it. A row that cannot be sent is refused and kept with one of
  five reasons: `invalid` (no control or lineage event), `signature` (not signed by the identity of the role its event
  names: the catalog's own, or maintenance's for its purge and run reports), `identity` (it holds an event under another
  id than the row's), `oversize` (past the bus's size) or `duplicate` (the stream holds another event under its id). The
  estate admin lists it at `GET /management/v1/events-owed/refused`, asks for it again at
  `POST /management/v1/events-owed/{event_id}/retry` or ends it at `DELETE /management/v1/events-owed/{event_id}`. The
  console's Events page lists refused rows with a retry for each; ending one is the door's alone.
  The event's content and the targeting fields below are the same whichever sends it.
- Maintenance publishes nothing itself. Each of its run reports (`expire_versions`, `COMPLETE` or `FAIL`) and each
  `table_purged` / `namespace_purged` control event, of its purge or of its sweep of a drop whose warehouse is deleted and
  whose location is empty, is signed as maintenance and written as a row the catalog owes the bus, which the catalog's
  relay publishes within its period, under the event's `event_id`, as it does its own
  ([ADR 0230](adr/0230-the-catalogs-governance-records-live-in-postgres.md) §9). Such a control event goes to the catalog
  with the request that ends the trash record, which is refused without one, and its row is written in the transaction
  that ends it, so it is announced exactly when its record ended. A deleted warehouse ends every table and namespace in
  it: its live tables are told one by one, and those in its trash get no event of their own, since their drop was told
  and `warehouse_deleted` tells that nothing in the warehouse comes back. A dataset that keeps failing is one
  `FAIL` row, its run id derived from the dataset. A report no row holds (the database did not take it, or maintenance
  could not sign it) is lost, counted on maintenance's undelivered counter by `reason` (`no_row`, `unsigned`) and warned
  of by `MaintenanceLineageEventsLost` (a warning, not a page), and the run itself stays recorded on the `lance.audit`
  trail. Nothing in the lakehouse reads these reports.
- **Order.** A door publishes its own row in its request, after its commit, so while the bus takes what each door
  publishes, writes made one after another reach the bus in the order they were committed; two requests committing to
  one table at once publish in whichever order their requests finish. A row whose door's publish failed is sent later
  by the relay, in the order the rows were written, after events of later commits that published at once, and an event
  the reconciler recovers arrives later still; either takes a new, larger seq. So no reader may rely on arrival order:
  order the writes of one table by `rask_lance.version`, never by `seq` or by the bus's sequence.
- The feed keeps a message for as long as the commit topic's stream does (`nats.streamMaxAgeSeconds`, seven days by
  default), so a follower that stops for longer is answered `reset` (see the cursor rule).

### A restore

The platform may restore the estate to a point before some commits (`docs/runbooks/RUNBOOK-restore.md`). The feed is
no store a restore brings back, so what it served stays served, and after a restore:

- **A table's versions can go backwards.** A commit the restore discarded was announced; the table is back at the
  version before it, and the next commit to that table and ref takes the discarded commit's version number. The feed
  then holds two announcements of one `rask_lance.version` of one table: the discarded commit's, then the new one's.
  A follower that keeps state per version takes the later one as the version's content and re-reads the table there
  (`DescribeTable`, `ListTableVersions`); it never assumes a version it saw once is the one the table holds.
- **Ids stay unique per commit.** The two announcements carry two envelope ids, since each commit's id is derived from
  its own transaction: a follower that acts on each id once acts on the new commit, and the stream does not drop it as
  a duplicate.
- **An event owed at the restore point is sent again**, under the id it was owed under, which a follower identifies
  once.
- **The cursor holds.** The stream is the same stream, so its sequence goes on; a restore of the bus itself is no part of
  an estate restore.

### Run ids across releases

A commit's run id names its transaction's uuid from the release that added it to the derivation (XC-243) on, and is
the same on every release after it. Two cases announce one commit under two ids, and a follower that keeps state per
version (re-reading the table at `rask_lance.version`) is right in both:

- **The upgrade to that release.** A commit the previous release announced, whose record of announcement it lost (the
  database refused the row after the commit), is found by the new release's reconcile, within
  `catalog.commitReconcile.graceSeconds` and one period of the deploy, and announced under the new derivation's id.
- **A transaction the door could not read back.** The door reads the commit's transaction uuid on the handle it reads
  the version back on; pylance 15.0.0 answers it from the manifest, not the transaction file (measured 2026-12-12: the
  `_transactions/` directory deleted, a 1.5 MB transaction still read), so only a fault of the store at that read
  leaves it unread. The door then announces under a fresh id and logs `transaction_unread` at WARNING; should the
  reconcile also announce that commit (its record lost), the re-announcement carries the derived id, a second one.

## Telling people: the notifier contract

A notifier tells a person what the lakehouse did: a run wrote a table they may read, a grant changed what they may do.
The lakehouse runs no notifier. It publishes its events, the fields in them that name whom each is about, and the
authorization verbs a notifier asks before it tells anyone; a notifier is a client of all three, deployed in its own
release. This repository hosts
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
| `run.facets.rask_author.sub` | the run's verified author, `<idp-id>~<user id>`: the person the catalog authenticated for the commit, which only the catalog may sign for, or the signer itself for a service's own run ([LINEAGE.md](LINEAGE.md) § Signed events). `rask_author.name` and an `ownership` facet are attribution, never an address |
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
action. A request that leaves things as they are is not announced. Most actions name an object and nobody.
`warehouse_updated`, a create sent for a warehouse that stands with other settings, names nobody: `object_id` is the
warehouse, `extra.project` and `extra.bucket` are its own, and `extra.before` and `extra.after` hold only the settings
that changed, of `delete_profile`, `endpoint` and `managed_by`, as the warehouse doors answer them.
`warehouse_created` is a warehouse that did not stand before, one made again after its delete included.
These name a person in `extra.subject`, the OpenFGA user the change concerns (`user:` and the principal key
percent-encoded, which `fga_ids.subject_of` decodes, or a userset):

| `action` | `extra.subject` |
| --- | --- |
| `grant_added`, `grant_revoked` | the principal or userset the grant names; `extra.relation` is the rung and `object_id` the object, with the name of a table or namespace in `object_name` where it could be read; `extra.project` is the role's project where a role's door changed who is in the role or owns it; `extra.condition` and `extra.condition_context` name the time box of one held in a box |
| `erasure_release_scheduled` | one event per person the release costs (the erasure's requester and each table owner), with the deadline in `extra.due_at` |
| `principal_deleted` | the principal the estate admin offboarded: nobody is left to tell, so a notifier erases what it keeps for them |

An event's `actor` is who made the change, spelled as `extra.subject` is: the OpenFGA user of the caller the catalog
authenticated, which every grant naming that caller holds, so an actor, a subject and a grant name one person by one
string ([[LH-608]]). The doors answer who acted on a record the same way: a trash entry's `dropped_by`, a protection's
`set_by` and `protected_by`, an erasure obligation's `requested_by`, a contract's `set_by`, a label's
`set_by` and a label definition's `defined_by`. A service acting for itself names itself (`system:declaration`, `service:maintenance`) or no actor, and a
stack that authenticates nobody names no actor (a trash entry and a protection say `anonymous`). The actor is who
acted, never whom to tell: a notifier targets `extra.subject`. A role's `created_by` and an offboarding record's
`deleted_by` name the principal key itself, as the audit trail does, and so does a run's `rask_author.sub` (§ Whom a run names);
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
| `event_reader` | `GET /api/catalog/management/v1/commit-events` | the whole commit feed, below |

### The whole commit feed

A notifier serving every tenant reads the commit feed (§ The call) as an account holding `event_reader`
(`can_read_event_feed` on the estate root): it is served every event whose signature verifies, in every warehouse,
with no per-table judging, as the events were signed, so the `rask_signature` facet it verifies is the one each carries.
A service holding only grants on tables would see only the tables those reach, and never a run in a warehouse it holds
nothing on. Who is told stays gated per person by `can_be_notified`, so the role widens what the notifier observes and
never what a person receives. What it observes is each event whole, every table's schema facet and storage location
among them (§ What you can see), so grant `event_reader` only to an account trusted with that.

The topics are internal, and nothing about them but the envelope (below) is a contract: the commit feed is how a client
reads the commit topic. The NATS stream Job removes only a consumer that carries the release's mark
(`rask.dev/release`) and that the chart no longer declares (`chart/templates/nats-stream-job.yaml`), so a consumer a
subscriber outside the release creates on a stream is left in place, reading a topic that may change with any release.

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
  the stored message carries the same event (`lakehouse.events.bus` reads it back), so a repeat that differs is not
  delivered: the relay marks its row, the catalog's or maintenance's, refused as `duplicate` (§ Delivery), and it is
  sent only when the estate admin asks for it again. The id is the one a follower of the
  commit feed keys an event by, since the feed serves each message the stream holds.
- **A signature covers `data`, never the envelope.** Verify the event; an envelope attribute is a routing hint that
  anything able to publish can write.
- **`traceparent` and `tracestate`** (CloudEvents' distributed tracing extension) carry the W3C trace context of the
  publish, which runs in the trace of the request that caused the event (ADR 0209): its trace id is the one the
  request's log lines, audit records (`audit.trace_id`), problem body (`instance`) and commits (`rask.traceparent`) carry.
  An event of maintenance's carries the trace of the task that caused it, a table's pass or a purge.
  The catalog's relay publishes an owed row in the trace the row was written under, so it carries the same trace id as
  the first publish would have. Any other attribute a reader finds on a message carries no contract.
- **A `type` ends in its version.** A change that breaks a reader of an event or of its envelope is a new version.

### The names that carry the contract

A client reads these events with no import from the lakehouse: this section and the facet schemas
(`spec/facets/rask/`) are the contract. Inside the lakehouse its producers and doors share one definition of each
name, in the `lakehouse` library:

- `lakehouse.events.cloud_events`: `CloudEvent`, and `lineage_envelope` and `control_envelope`, the one derivation of each
  lane's envelope (§ The envelope on the bus above), which a producer's publish and a relay's copy share;
- `lakehouse.events.control_events`: `CatalogControlEvent`, `ControlAction`, `CONTROL_TOPIC` and `control_signer_role`;
- `lakehouse.events.lineage_events`: the `rask_lance` and `rask_author` facet keys and their schema URLs,
  `dataset_uuids`, and `event_identity` and `static_event_id`, the one derivation of an event's identity
  (§ An event's identity below), so a notifier reading the bus and one walking the feed key a change alike;
- `lakehouse.events.openlineage_models`: the models every lineage event is built from, generated from the OpenLineage
  schemas and rask's facet schemas that `spec/lakehouse-events.json` gathers (`make openlineage-models`), so an emitter
  writes no member its schema does not name;
- `lakehouse.governed.subjects`: `is_person_subject`, the address rule above;
- `lakehouse.events.signature_doors`: `SignatureDoorSettings`, a verifying door's mode (`RASK_SIGNATURE_DOORS`) and the
  identities that sign the lakehouse's events (`RASK_EVENT_SIGNERS`, `RASK_EVENT_DELEGATORS`,
  `RASK_CONTROL_SIGNER_ROLES`), against which a notifier verifies each event's `rask_signature` (`lakehouse.events.signing`)
  before it tells anyone. Each signer's public key is the secret `signing-public-<key name>` (the signer's
  ServiceAccount name, `lance.signingKeys`) in the platform's secret store. No store role the product chart renders
  names a client (`lance.storeReads`), so a notifier's release provisions its own role to read those keys.

### An event's identity

A notifier keys what it delivers by an event's identity and state, which the envelope's `id` carries, so a reader of
the bus and a follower of the feed derive it alike:

- **A run event** is its run: the identity is `run.runId`.
- **A `DatasetEvent`** (a static metadata event) carries no run id, so its identity is derived from its content, never
  minted: the RFC 4122 version-5 UUID, in the namespace `6f0d9bb2-3c47-5f1a-9b8e-4a2d1c7e5f30`, of the UTF-8 string
  `<producer>|<dataset.namespace>|<dataset.name>|<operation>|<eventTime>`, where `<operation>` is the `rask_lance`
  facet's `operation`, every field is taken exactly as the event carries it, and an absent one is the empty string.
  `eventTime` is part of it on purpose: a redelivery carries the same instant and collapses onto one identity, while a
  table dropped and created again carries another and stays a second fact.

Every field a `DatasetEvent`'s identity is derived from can be read by a writer of the table, so another producer
could build an event under the identity the catalog's own announcement carries. Only the signature tells them apart:
the feed serves only what verifies as signed by a signer the estate lists.

The signature an event carries is verified as § Verifying a signature below describes; who signs which event and what
each door does with a refusal is `docs/LINEAGE.md` § Signed events.

### Verifying a signature

Every event the lakehouse publishes carries an Ed25519 signature over its canonical bytes. Under `canon` 2 those are
RFC 8785's, so a client in any language verifies it with a JSON Canonicalization Scheme (JCS) library and an Ed25519
one, and needs nothing of the lakehouse's code. The signature is the `rask_signature` facet: in `run.facets` of a RunEvent, in `dataset.facets` of a DatasetEvent,
and a top-level member of a control event (`spec/facets/rask/RaskSignatureRunFacet.json`).

| member | what it says |
| --- | --- |
| `alg` | `Ed25519` |
| `canon` | `2`: the signed bytes are RFC 8785's. A verifier refuses any other number |
| `identity` | the signer, whose published keys verify it |
| `kid` | the key: the first 16 hex characters of the SHA-256 of the raw 32-byte public key |
| `onBehalfOf` | the person a delegator signs for, present only on a delegation |
| `signature` | the 64-byte signature, base64url with no padding (86 characters) |

To verify an event as it arrived (the envelope's `data`, or a feed row's `event.data`):

1. **Read the facet.** An event without one is unsigned. Refuse an `alg` other than `Ed25519` and a `canon` you cannot
   rebuild.
2. **Judge the signer before any key.** Its `identity` is one your configuration lists (`RASK_EVENT_SIGNERS` names the
   lakehouse's: the catalog's and maintenance's). It is the event's author, `rask_author.sub`, or it is a delegator
   (`RASK_EVENT_DELEGATORS`, the catalog) and `onBehalfOf` equals that author. On a control event the `actor` plays the
   author: a `user:` actor is signed only by a delegator with `onBehalfOf` equal to the whole actor, any other actor by a
   listed signer with no delegation, and only by the role its action names (§ Whom a control event names).
3. **Find the key** the `kid` names among the keys the identity publishes: the field `keys` of the secret
   `signing-public-<key name>` in the platform's secret store, comma-separated NKEY public keys, current first. An NKEY
   public key is the RFC 4648 base32 text, without padding, of the byte `0xA0`, the 32-byte key and a CRC-16/XMODEM of
   those 33 bytes in little-endian order. Read the list again once for a `kid` it does not hold, since the signer may
   have rotated since your read.
4. **Rebuild the bytes.** Remove exactly one member, the facet's `signature`; everything else, the rest of the facet
   included, stays. Serialize the event under RFC 8785 and encode it in UTF-8. Parse the event as it arrived and
   canonicalize what you parsed: JCS writes each number as ECMAScript writes the binary64 it parses to, and the
   lakehouse signs no integer beyond 2^53-1, so every reader rebuilds the same bytes.
5. **Check the signature** with Ed25519 over those bytes.

The lakehouse checks its own JCS against RFC 8785's vectors and against an event a JavaScript signer canonicalized
(`canonicalize`) and signed (`packages/lakehouse/tests/events/test_a_producer_signature_binds_the_author_it_stamps.py`).
JCS libraries exist for every common language: `canonicalize` for JavaScript, `github.com/cyberphone/json-canonicalization`
for Go and for Java, `serde_jcs` for Rust, `rfc8785` for Python.
