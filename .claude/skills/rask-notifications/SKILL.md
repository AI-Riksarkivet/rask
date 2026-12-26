---
name: rask-notifications
description: The producer's side of the targeting contract the lakehouse's events publish for any notifier (docs/COMMIT-EVENTS.md § Telling people) — what a feature must emit so a person CAN be told. The decision procedure (AUTHOR/ORIGINATOR/WATCH/GRANT_ADDED/GRANT_REVOKED/ERASURE_RELEASE_SCHEDULED), each lane's producer requirements, and the five producer traps (an emitted event that names nobody, or that the commit feed passes over). Use when adding a feature whose outcome a person should hear about; when someone "should have been told" and was not; when adding a `ControlAction`; when emitting an OpenLineage run event from any service; or when wiring a new producer into `lineage.events.v1` / `catalog.control.v1`.
---

# rask notifications — what a producer must emit so a person can be told

**The lakehouse emits; a notifier delivers** (ADR 0193). The lakehouse runs no notifier, and this repository
hosts none: the console's bell is a browser-side log of the reader's own writes, never a feed of what the lakehouse did.
The lakehouse publishes its events, the fields in them that name whom each is about, and the verbs a notifier asks
before it tells anyone (`can_be_notified` through the catalog's decision door, the whole commit feed at the catalog's
`GET /management/v1/commit-events` for an `event_reader`). That contract lives in `docs/COMMIT-EVENTS.md` § Telling people, and a
client reads it from there, importing nothing of the lakehouse's; inside the lakehouse its producers and doors share
one definition of it (`lakehouse.events.control_events`, `lakehouse.events.lineage_events`, `lakehouse.governed.subjects`,
`lakehouse.events.signature_doors`). This skill is the producer's side of it.

**A notification names a PERSON and a REASON; a feed names an estate.** A notifier's whole job is to discard everything
except events that name a person under one of six reasons. So **a state change that names nobody is not
under-delivered, it is UNDELIVERABLE**: no subscriber can repair it. Coverage is decided at the **producer**, here.

## The decision procedure

Run top to bottom. First match is your source. No match means the feature has **no audience** and needs a producer
change before anyone can be told: say that in the design rather than emitting something adjacent.

| | Question | Source | What you emit |
| --- | --- | --- | --- |
| **Q1** | Does a named person cause it, ending in a terminal run over a governed object? | `AUTHOR` | terminal lineage event + verified `rask_author.sub` + ≥1 output |
| **Q2** | Does a **service** run it, on a named person's behalf? | `ORIGINATOR` | the same event carrying `rask_lance.originator` = that person's sub |
| **Q3** | Should people *other than the actor* know, because it is the project's work? | `WATCH` | the same event **plus** `rask_lance.project` |
| **Q4** | Does it give a specific person access? | `GRANT_ADDED` | `CatalogControlEvent`, `extra.subject` = the principal |
| **Q5** | Does it take access away from a specific person? | `GRANT_REVOKED` | the same envelope, `action="grant_revoked"` |
| **Q6** | Does a tool hand a person work, or take it away (an annotation task, a review)? | none | nothing on the lakehouse's lanes: a tool's work queue is the tool's, announced on its own channel (ADR 0171) |
| **Q7** | Will a scheduled act take something from a person unless they act first? | `ERASURE_RELEASE_SCHEDULED` | the same envelope, one per person (the erasure obligation's requester and each table owner), when a verification settles the obligation; `extra.due_at` is the deadline (ADR 0138, ADR 0163) |

**Q2 is the one people miss, and it exists because Q1 is unreachable for most long work.** Expensive runs execute
detached, hours after the request, and commit as a service. The catalog then stamps the author facet with that
service's verified sub (trap 2), so the human CANNOT be the author and must not try to be.
`originator` is the field for a run authored by a service but run FOR a person; it is a TARGETING hint that authorizes
nothing, because a notifier re-derives every recipient's visibility at delivery. Every hop between the request and the
job's own events must carry it, or the person is not told.

**Long-running jobs need the identity in TWO places, and they are not interchangeable.** A detached job that emits its
own events carries the person in `rask_lance.originator` on every event, and in whatever record its own orchestrator
keeps, so a job that dies before emitting can still be traced. Put it in only one and you lose either the self-emitted
lane or the post-mortem one.

**A user's pipeline is its own producer** (ADR 0155). The lakehouse emits no run event for work it does not run: a
pipeline's runs reach people through the OpenLineage events its job emits, targeted by their `rask_author.sub` (Q1),
or by `rask_lance.originator` when the job authenticates as a service (Q2). The catalog's own COMPLETE for each commit
the pipeline makes is authored as the verified caller.

**A tag's move names nobody.** A pipeline marks the version it vetted with a tag of its own (ADR 0212), and the tag
doors announce it as an untargeted control event (`table_tag_created`, `table_tag_updated`): no lineage run, so no
watcher is told. A pipeline that wants its project's watchers told emits its own run (Q1 to Q3). Targeting reads only
what the event itself names: a person is never reached through a table upstream or downstream of it.

Q4 is the sharpest and is why the control lane names its subject at all: *losing access silently is how someone
discovers it by hitting a 403 in the middle of work*. After a revoke the subject can no longer see the object, so a
notifier runs no visibility check on a control event: **being named IS the targeting**.

## Lane 1 — lineage (`lineage.events.v1`)

Four things must ALL hold, or the run names nobody. A notifier answers such an event "ack it, tell nobody", and that
ack is a SUCCESS, so nothing anywhere reports the loss: the estate's most expensive silent failure mode.

1. **Terminal state** — `COMPLETE` / `FAIL` / `ABORT` (`lakehouse.events.openlineage.TERMINAL_STATES`). `START`/`RUNNING` end nothing.
2. **A VERIFIED `rask_author.sub`** — see traps 1 and 2. This is the one that keeps biting.
3. **`rask_lance.project`** — optional, but omitting it costs you **every** watcher.
4. **≥1 output, each naming its table's uuid.** A notifier asks `can_be_notified` (and renders on `can_get_metadata`)
   on `table:<uuid>`, the uuid the output's own `rask_lance` facet carries (`tableUuid`, ADR 0173 §10, [[LH-522]],
   [[LH-524]]). An output without one names no object any grant could reach. The catalog and maintenance stamp the
   uuids, and the commit feed serves the event as signed, each output's `rask_lance` facet with it; an event naming a
   dataset with no table uuid is served to the event-feed account alone.

**And the event is SIGNED.** The catalog's commit feed verifies the `rask_signature` of every event it reads, in the
mode `RASK_SIGNATURE_DOORS` names, and passes over what does not verify (trap 5). A notifier verifies the same signature
against the same signer sets, by the contract `docs/LINEAGE.md` § Signed events (the `rask_signature` facet) publishes,
so an unsigned event reaches nobody whose notifier enforces.

```python
event = {
    "eventType": "FAIL",  # (1) TERMINAL. START/RUNNING end nothing.
    "eventTime": datetime.now(UTC).isoformat(),
    "run": {
        "runId": str(run_uuid),
        "facets": {
            # (2) The VERIFIED principal key (`token.subject`, `<idp-id>~<user id>`, [[LH-063]]). NOT settings.author,
            #     NOT a role/team string, NOT a display name. `{name, sub}` together is what every verifying writer stamps.
            #     (5) binds it: a signer is its own author, so a service stamps its own signing
            #     identity and the person rides in `rask_lance.originator` (Q2). Only the catalog signs
            #     for a person it authenticated (`on_behalf_of=`).
            "rask_author": {"name": token.subject, "sub": token.subject},  # AUTHOR_FACET, lakehouse.events.lineage_events
            "rask_lance": {  # LANCE_FACET
                "operation": "promote",
                "runId": producer_run_id,  # what YOUR detail door answers to; a catalog commit names its writer's run as `parent` (ADR 0191)
                "project": project_id,  # (3) WATCH's key. Omit -> zero watchers.
            },
            "errorMessage": {"message": reason},
        },
    },
    # (4) Each output carries its table's uuids (`lakehouse.events.openlineage.dataset_lance_facet` names `facets.rask_lance.tableUuid` and
    #     `namespaceUuid`), as the table's and namespace's DescribeTable/DescribeNamespace answer them (`rask.uuid`).
    #     An output without one names no object any grant reaches, so the run reaches nobody.
    "outputs": [{"namespace": "gold", "name": f"{project_id}-gold$catalog", "facets": {"rask_lance": wire(dataset_lance_facet(PRODUCER, uuids))}}],
}
# (5) SIGNED with this service's own key, through the service's one emit door
#     (`maintenance/core/lineage_emit.py` is a worked service emitter). A bare dict is passed over by every verifying reader.
event = attach_signature(event, key=holder.key(), identity=holder.identity)
# Written as a row the catalog owes the bus, in the envelope derived from the event
# (`lakehouse.events.cloud_events.lineage_envelope`): its `id` is the event's identity and state, the row's `event_id` and
# the message id the stream deduplicates on, and its trace is the caller's, so derive it inside the work's own span. The
# catalog's relay verifies the signer by role and publishes it (ADR 0230 §9): a service other than the catalog publishes
# nothing itself, and its database role may only insert an `owed` row.
# A report no row holds is lost: counted on the service's undelivered counter (`no_row`, `unsigned`) and warned of by
# `MaintenanceLineageEventsLost` (a warning, not a page). This is maintenance's shape; in the catalog the door publishes
# its own row once its transaction commits (`catalog.services.owed_lineage.BusEmitter` over `owed_publisher.OwedPublisher`).
async with database.writing() as session:  # lakehouse.database
    await owe_event(session, lineage_envelope(event), topic="lineage")  # lakehouse.events.owed_rows
```

## Lane 2 — control (`catalog.control.v1`)

```python
announced = Announcement(  # catalog.api.announcing
    message=ControlMessage(
        event=CatalogControlEvent(
            action="grant_revoked",  # a ControlAction member
            object_type="grant",
            object_id=f"project:{project_id}",
            actor=actor_of(token),  # the VERIFIED caller that made the change, as its OpenFGA user (`catalog.api.security`)
            extra={"relation": relation, "subject": fga_ids.user_object(principal)},  # WHO this is about, as the OpenFGA user it is
        )
    ),
    landed=TupleGone(...),  # catalog.services.announcement_intents: what the relay reads to judge the change landed
)
async with announcer.announcing(door=..., target=..., announcements=[announced]) as filing:
    async with filing.changing():  # a refusal before the change withdraws the filing
        ...  # the change
    await filing.send(announced)
```

In the catalog every door **files its event before the change** (`catalog.api.announcing.Announcer.announcing`, ADR
0205) and sends it **after** the change and its audit succeed, so a change that did not happen is never announced: the
event is written `intended` in `rask.events_owed` before the change and marked owed when the door sends it, so a door
that fails between its change and its send has the event sent by the catalog's relay of events owed, under the
`event_id` it built, once the lease has passed and the store shows the change landed. A change on a table's refs (a tag,
a branch) is judged by `RefAt`, the ref read fresh from the table's Lance refs at its location: a create by the ref's
creation time, a tag's move by its update time, a delete by the incarnation it removed; a table gone from the store
lands a delete and tells no create or move, and a create whose first version was cleaned up is told by nobody. With the control lane
off the filing is still recorded and judged, and only its publish is skipped.

**In the catalog every control event is a row it owes the bus** (`rask.events_owed`, ADR 0230 §7,
`catalog.services.owed_control`). A door whose change is itself a row of the catalog's database (a principal's
offboarding, a role, a data contract, a maintenance policy, a project, a warehouse) OWES the event in that change's
transaction and sends it once the transaction committed: `owed = await control.owe(session, event)` (or
`owe_control(control, session, ...)`, or `filing.owe(session, announcement)` for a filed one) inside the
`database.writing()` block, then `await control.send(owed)` after it, so the change and its event commit together or not
at all. An event naming a table or namespace by name is `await control.named(event)` BEFORE the block opens, since naming
reads the store. Every other producer files its event before its change as above, the erasure release's timer tick
(`catalog.api.erasure_release`) included, which files the events of the refs it moves once it recorded its plan; nothing
in the catalog emits after its change. Never call `emit` inside an open transaction (it is refused as a second
connection, and the event falls back to one unowed publish). A publish the bus did not take leaves the row owed for the catalog's relay
(`catalog.api.events_relay`). A
table's or namespace's `object_id` is its uuid object (`table:<uuid>`, the object its grants are held by, [[LH-524]])
with its name in `object_name`, and the typed `object_uuid` and `namespace_uuid` name it (or the one a grant or policy
is scoped to) by its uuids (ADR 0173 §10). The catalog's control emitter fills `object_uuid` from `object_id` and the
namespace's uuid from `object_name` after the door acts (`catalog.api.dependencies.UuidNamingControlEmitter`); a door
whose act ends or moves the object reads them first and passes them.

**`extra.subject` is the entire targeting**, and it is the OpenFGA user the change names: `fga_ids.user_object` (`user:` and
the principal key percent-encoded), or a userset. A notifier decodes it with `fga_ids.subject_of` and keeps only a person
(`is_person_subject`), expanding a userset through the decision door's `list-users`. A raw `f"user:{key}"` anywhere is
the defect: it names another principal whenever the key carries a character the encoding escapes (`|`, `@`, a service
account's `:`). So the `actor`, and every record naming who acted, is the same OpenFGA user, spelled by
`catalog.api.security.actor_of` ([[LH-608]]), and an actor joins to `extra.subject` and to the grants as written. A
missing subject, a bare `user:`, `*` and a service account's principal name nobody.

**The emitter signs, and `make_control_emitter(sign=...)` has no default** ([[XC-078]]). A producer passes
`attach_control_signature` over its own `SigningKeyHolder` (the catalog's, `catalog/core/control_signing.py`, declares
the `user:` actor it authenticated; maintenance signs as itself, `SigningControlEmitter`, and sends the event with the
request that ends a trash record, whose door writes the row the catalog's relay publishes), or `None` when it holds no signing identity, which only a door verifying nothing acts
on. The relay verifies each control row's signer by the role its action names (`control_signer_role`): a catalog action
only by the catalog, a purge only by an identity of `RASK_CONTROL_SIGNER_ROLES["maintenance"]`. A signer whose key is
unresolved writes nothing unsigned and reports itself not ready. In the catalog an event owed with its change (`control.owe`) it cannot sign fails that change's transaction
with a 503 code 17 (`ControlEventUnsignedError`), so the change is not made, and one a door or the release tick files
before its change refuses its filing the same way, so nothing is changed. The catalog also refuses every write it would announce while its key
is unresolved, 503 code 17 before the commit (`catalog/api/signing_gate.py`, [[XC-095]]); a producer with no such gate
loses what it emits while its key is unresolved. No relay signs: the catalog's relay of events owed publishes a row's
own body (`publish_owed`) only when it verifies as signed by the catalog's own identity, and marks anything else
refused, kept and listed at `/management/v1/events-owed/refused` until the estate admin asks for it again or ends it.

**A notifier that enforces signatures hears an action only from the role that emits it.**
`lakehouse.events.control_events.control_signer_role(action)` names that role; a notifier's door verifies the envelope's
top-level `rask_signature` against that role's identities, so a valid signature from another service is refused. A
person actor (a `user:` OpenFGA user) verifies only under a delegation from a delegator, `onBehalfOf` equal to the whole actor. No
action is exempt, so the lane carries only the lakehouse's own signed events (ADR 0171).

**One action erases rather than tells: `principal_deleted`** (CTL-022). The catalog's offboarding door ([[LH-233]])
names the principal in `extra.subject`; nobody is left to tell, so a notifier erases what it keeps for them. A userset,
wildcard or service account names nobody to erase.

**A new action is a change to `lakehouse/events/control_events.py`:** add the member to `ControlAction`, or the envelope
will not validate, and its case to `control_signer_role` (ty fails the `assert_never` until it has one), which names the
role whose signature a notifier requires. Then name its subject in `docs/COMMIT-EVENTS.md` § Whom a control event names
if it names a person. `ControlAction` is a wire contract reaching the console through `docs/catalog-openapi.json`: see
`rask-lance-catalog` for the regen step. A notifier's own reasons and stored records are its own; a client that stores
the action names it reads must survive a member it does not know, since the lakehouse adds members without asking.

## The five traps — an event emitted is not a person addressed

1. **A role literal in `rask_author.sub` names nobody.** A notifier reads `rask_author.sub` and **nothing else** —
   never `rask_author.name`, never the standard `ownership` facet — because those are producer-supplied and honouring
   them would let any producer address a named person. A service that authors with a role literal or its own identity
   names that literal; the literal is *correct* as the author, and what reaches the person is the ORIGINATOR riding
   beside it, so every hop that carries the work re-carries it.
   **A service subject in the originator is the same defect, and it is worse than silence because it looks
   addressed.** A service authenticates to the catalog AS ITSELF, so an originator derived from a control event's
   `actor` names the service. The catalog reduces a caller's `x-lance-originator` claim to a person's subject or
   nothing (`catalog.api.dependencies.originator_hint`) and stamps it on the run it emits for that request. The catalog
   owns that decision because its door is the one that verified the caller: a `ServicePrincipal` (a projected
   service-account token, [[LH-220]]) is a service, and an IdP token is a person whatever claims it carries.
2. **A service token SUBSTITUTES the author.** If your write reaches the catalog behind a service bearer, the catalog
   stamps the commit's author from the caller it verified, which is that service's sub — "never trust the request
   body" is doing its job, and your human is gone. Carrying the human's sub through your own call graph is the only fix.
3. **No `rask_lance.project` disables WATCH silently.** The catalog resolves the tenant in the emitter itself, in
   `BaseLineageEmitter.emit_write` (`catalog/core/lineage_emit.py`), the one method every catalog event passes, for
   the table's warehouse, the first segment of its name (`identifiers.warehouse_of`), whose registry record names its
   project ([[LH-573]], [[LH-593]]): a request's emitter hands over the record the request was served by
   (`dependencies._owner_read`, `EmitFields.owner`), and an emitter outside a request reads it (`project_for`,
   `warehouses.project_of`); no door passes a project. Two
   properties of that are the reusable part: resolve the tenant ONCE at the choke point, and **omit rather than
   sanitize** a project that fails `is_safe_project` — a project-less run reaches its author and no watchers, while a
   coerced one could reach the WRONG tenant's watchers, which is disclosure rather than a miss. The residue:
   `project_for` is best-effort, so a write in the estate's own warehouse (`lance_catalog`, which has no record and
   belongs to no project) reaches zero watchers, silently; one
   whose resolution failed reaches zero watchers too, and the cause is logged at WARNING (`lineage_project_unresolved`).
4. **A non-personal principal is not an address.** `user:*` (managed access) is a statement about everyone and
   addresses no one. A userset (`team:acme#member`) on the control lane is expanded to the persons it holds, and names
   nobody with authorization off. An address must identify a person.
5. **An unsigned event, or one from a publisher the estate does not list, is served to nobody.** The catalog's commit
   feed verifies every event against the keys its signers publish and passes over one with no signature, an identity
   outside `RASK_EVENT_SIGNERS`, a signer that is not its stamped author (only the catalog signs for a person), or
   bytes that do not verify (`RASK_SIGNATURE_DOORS`). The refusal is counted under the feed's `refused` outcome
   (`catalog.commit_feed.events`) and never retried, so a notifier reading the bus without enforcing would tell a
   person about a run the feed does not serve. **A new lineage-lane producer is a `lance.signers`
   entry in the chart** (it mints the pair, sets `RASK_SIGNING_IDENTITY` and lists the identity in `RASK_EVENT_SIGNERS`)
   that calls `attach_signature` on every event it emits and emits nothing while its key is unresolved
   (`SigningKeyUnavailableError`), and, since the catalog's relay publishes its rows, a role the relay verifies it by
   (`catalog.api.events_relay._verifier`: today the catalog's own identity and the `maintenance` role). Worked reference: `services/maintenance/src/maintenance/core/lineage_emit.py`.

## The FGA prerequisite

A producer ships **one** grant: the recipients' grants on the objects its outputs name, since a notifier asks
`can_be_notified` on `table:<output uuid>` per recipient. See `openfga` — `can_*` relations are never directly
assignable. A notifier's own roles (`decider` for the check, `member_expander` for a userset, `event_reader` for the
whole feed) are grants to its identity made at the catalog's access doors ([[LH-563]], ADR 0192), never a values file,
and are the client's to request.

## Testing a producer

Assert on the emitted event's targeting fields — the terminal state, `rask_author.sub`, `rask_lance.project` and
`originator`, each output's `rask_lance.tableUuid`, a control event's `extra.subject` and its signature — never on the
emit call's status: an event that names nobody is emitted successfully too, which is exactly how a coverage gap hides.

## What a notifier is entitled to discard

Rules with reasons, so a producer does not rely on the opposite:

- **Non-terminal states** — "your run started" tells the clicker nothing and is noise to everyone else.
- **Output-less runs** — a notification names the object it is about, and there is no honest value for that field.
- **Unverified authors** — see trap 1. Attribution and targeting are different questions.
- **Wildcards** — a statement about everyone addresses no one. A userset is not a wildcard: it is expanded to its person
  members, or addresses no one when authorization cannot expand it.
- **Actions naming no party** — delivering every catalog mutation recreates the estate-wide feed targeting exists to
  replace.
- **Synchronous HTTP failures** — the caller already has the 4xx, and the console's bell already records it for the
  person who sent the write.

## What is still uncovered — the CLASSES, not a row list

These classes recur every time a new feature asks to tell somebody.

1. **No identity at the door.** A producer that never captured a verified sub can never name a person, and nothing
   downstream can repair it. Closed for every write through the catalog's namespace doors, whose event the catalog
   authors as the verified caller (data enters the lakehouse only there, ADR 0154). An emitter without an identity
   produces events a notifier is *designed* to discard, which reads as coverage and is not.
2. **No principal at all.** Some transitions are caused by a TIMER, not a person. The audience usually exists, but a
   timer's emit site has no `Request` to resolve `ControlEmitterDep` from, so it must be given a handle to an emitter.
   Before filing such an emit site as impossible, separate "no audience" from "no handle": only the first is structural.
3. **A fact that only exists while somebody is looking.** Several failures are composed at read time inside an HTTP
   handler and never persisted or published. Nothing can tell anyone what was never recorded.
4. **An audience that is real but unmodelled.** A producer with no project and no lakehouse output fails the output rule
   even with a perfect emit.
5. **Steady states wearing an event's clothes.** A permanently un-granted service, a repeating denial, a degraded lane —
   these are METRICS, and `docs/adr/0039-lineage-records-what-happened-to-data-an-authorization.md` records why lineage
   must not carry them.

**The line, worth re-reading before adding anything:** lineage answers *what happened to this dataset and who produced
it*; the control lane answers *what changed for this person*; metrics answer *how often is this happening*. A fact that
names a principal and touches no data is never lineage.
