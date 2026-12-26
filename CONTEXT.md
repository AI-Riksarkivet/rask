# rask

An agnostic, multimodal lakehouse: Lance tables governed by a catalog, with lineage, authorization and events across
them. Every write, from any engine or tool the user brings, comes in through the catalog's Lance Namespace doors; the
lakehouse runs no compute, no workflow engine and no annotation tool of its own.

## Language

### Deployment

**Product chart**:
The Helm chart that installs the lakehouse itself and nothing else: its services and their configuration.
_Avoid_: umbrella chart, platform chart, the chart

**Prerequisite**:
A service rask needs that someone other than rask installs and runs, named by reference: NATS JetStream, an OTLP
endpoint, an object store, a secret store, an OIDC issuer, a Gateway, and the Postgres that holds OpenFGA's database and
the catalog's own.
_Avoid_: dependency, bundled service, platform component

**Optional subchart**:
A dependency the product chart can install for development and that production replaces with an external instance:
OpenFGA, the chart's one subchart (`chart/Chart.yaml`). The Postgres behind OpenFGA is a prerequisite, the
`postgres` fixture in development (ADR 0228); the chart runs none.
_Avoid_: embedded database, internal service

**Fixture**:
A throwaway install, for development or CI and never for production, of a prerequisite or of a client the lakehouse is
developed against; never part of the product chart.
_Avoid_: dev stack, bundled copy, stand-in

**Client**:
Anything that reaches the lakehouse only through its public doors: the catalog's namespace and management doors, the
credentials it vends, its commit feed, and the identity provider. A user's pipeline on their engine is a client,
and so is an annotation tool such as Label Studio, and so is a notifier that tells people about the lakehouse's
events. This repository hosts none. The lakehouse never calls a client and holds none of its state, vocabulary or
authorization.
_Avoid_: integration, plugin, consumer service

**Console**:
The lakehouse's own UI, shipped in the product chart: a single-page app that signs a person in to the platform's issuer
on the lakehouse's own sign-in client and shows the catalog and its governance through the same public doors any
client uses. It has no backend of its own.
_Avoid_: frontend, zone, UI shell, client

**Activity log**:
The console's record of the signed-in person's own writes in the current tab, each a success or a failure with its
reason, shown behind the bell. It holds nothing of anyone else's work and ends with the tab or the sign-out.
_Avoid_: inbox, notifications, notification feed

**Notifier**:
A client that tells people about the lakehouse's events, targeting each from the fields the events name and the
`can_be_notified` check. The lakehouse runs none.
_Avoid_: inbox, notification service

**Declaration**:
What git declares of the estate. Its tenants (projects with their admins, warehouses, a project's roles, and grants on
a project, warehouse or namespace) are lakehouse resources the rask operator reconciles at the catalog's doors as the
declaring identity (ADR 0235). The estate's own grants (its administrators and its services' roles on the root) are the
**estate declaration**, rendered by the product chart and converged by the catalog itself on a tick. Namespaces,
tables and people's other grants are never declared.
_Avoid_: manifest, desired state

**Managed by git**:
A declared project or warehouse, marked `managed_by: git` on its record: its doors refuse a change to what git declares
of it (a warehouse's status, managed access and delete profile, a project's maintenance policy, and the protection and existence of both), so it changes only in git. Its doors admit one
caller past that refusal, the **declaring identity**. A project or warehouse is marked by the declaring identity's create that declares it (an existing one only with
`adopt`). Its mark ends at its release door, or, while the estate declaration names no declaring identity, at the
catalog's next tick; either way its data is kept. A role of a declared project is marked the same way, by a create that declares it, and then who is in it and
its end are the declaring identity's alone: it holds only people and other declared roles, and its project is released
only once its declared roles are. With no declaring identity named in git, every declared role goes back to its project's role doors. It is granted to at the grant doors as any role is. The declaring identity also hands out rungs on a project, a warehouse and a namespace at their grant doors: a rung it granted where nobody held it is recorded as git's, and its revoke takes back only such a rung, so a grant made at a door stays.
_Avoid_: locked, read-only, operator-owned

**Declaring identity**:
The one account holding `operator` on the estate root: the rask operator's ServiceAccount, named by the estate
declaration (ADR 0235). It makes, marks, changes and releases what git declares through the catalog's doors, changes
nothing its own doors manage, and holds no rung beneath the root: it reads no table and is vended no credential.
_Avoid_: provisioner, admin, service admin

**Engine**:
The user's bring-your-own compute and orchestrator, which runs their pipeline and writes into the lakehouse through
the catalog's namespace doors like any client; the lakehouse never calls it and knows nothing of how it runs.
_Avoid_: Ray, compute plane, cluster

### Catalog

**Project**:
The tenant: the people-and-policy scope above warehouses, holding its admins, members, roles and label definitions. A
project holds any number of warehouses, and a default project, `default`, is declared at install (ADR 0206). Whoever
sees something in a project sees the project, and in it only what they already see.
_Avoid_: tenant (as a type name), organisation, workspace, realm

**Warehouse**:
The storage-and-naming scope inside a project: one bucket and the one directory catalog at its root, whose id is the
first segment of every name in it. The estate's own warehouse, `lance_catalog`, is served from the catalog's own root,
has no registry row and belongs to no project.
_Avoid_: bucket (for the warehouse), catalog, binding

**Name**:
The path of segments a client uses to reach a table or namespace, which the Lance spec calls its `id`: `["acme",
"bronze", "räksmörgås"]`, written `acme$bronze$räksmörgås`. Its first segment is its warehouse, so names are unique per
warehouse and two warehouses may hold the same names; a one-segment name is the warehouse itself, a namespace has at
least two segments and a table at least three. A rename changes it and keeps its warehouse. Two names are the same name only when they are equal
exactly, case included, and a name not in Unicode NFC is refused rather than rewritten. Each segment is 1 to 255
characters holding no `$`, `+`, `/`, control, bidirectional control or invisible character and no leading or trailing
whitespace; a bare `+` in a request's path reads as a space.
_Avoid_: id, object id, identifier (for the minted key)

**Table uuid**:
The key the catalog mints for a table when it is created, declared or registered, and that every grant and record about
the table names. It never changes: a rename and an undrop keep it, while a table re-created under a dropped name gets a
new one.
_Avoid_: table id, object id, key

**Namespace uuid**:
The key the catalog mints for a namespace when it is created, under the same rules as a table uuid.
_Avoid_: namespace id, object id, key

**Location**:
Where a table's bytes live. A table the catalog makes lives at `<warehouse root>/<table uuid>`, so no name is ever part
of one; a registered table keeps the location its registrar named.
_Avoid_: path, directory, prefix, table root

**Location claim**:
A table's row holding its location: the path the location decodes to, which no other table's row may equal, contain or
lie beneath, beside the table's uuid and the name `__manifest` holds it under. The row stands from the door that makes
the table until its ending, its time in the trash included; a rename changes only the name it holds, and the table's
end deletes it. A data directory a table registered outside its location is held the same way, by a row of its own.
_Avoid_: lock, lease, ownership record

**Owed step**:
A change of a table's name (a create, register, rename or deregister) that a door marks on the table's row before its
first `__manifest` call and clears, or ends the row with, after its last. The mark lands only on the row as the door's
resolution read it with nothing else owed, so of two such changes at once one is refused. A step a stopped request
left owed is settled by the catalog's own timer on what `__manifest` shows, once a request's lease has passed.
_Avoid_: lock, pending rename, intent

**History fence**:
The record that keeps a table's reclaims and its tag and branch writes from overlapping: either may hold it, never both
at once, so no tag or branch is written on a version a running reclaim may delete. A hold lapses after 15 minutes.
_Avoid_: ref lock, reclaim lease, GC lock

**Commit turn**:
Which commit a table's ref finalizes next once a commit has lost its race: a catalog door's commit takes it for its
remaining attempts, and a stock writer that lost its race is handed it for its retry (a schema change, which Lance never
retries, is handed none). While a door's commit holds it every other writer of the ref waits; one handed to a stock writer
holds the catalog's own writers, not the writer's peers. A turn lapses after 30 s, Lance's own retry budget, and a handed
turn that lapses unused simply lapses.
_Avoid_: commit lock, write lease, schema lock

### Governance

**Principal**:
Who a verified caller is, `<idp-id>~<subject>`: the identity provider that vouched for them and the subject it names. A
service is `kubernetes~system:serviceaccount:<ns>:<sa>`, and a pipeline off the cluster signed in as its own OpenID
client is `<idp-id>-client~<client id>`, under its issuer's idp id (`dex-client~` at the development Dex; both machines,
ADR 0181, ADR 0208); a person is the idp id the deployment gives their issuer and the subject it names them by (ADR 0208,
each issuer its own idp ids), or, behind a Dex that brokers several providers, the idp id the deployment gives
their Dex connector and the user id that connector reports, so renaming a connector re-keys no grant. Every grant and attribution
names a principal, and a bare name, which no token can prove, is refused wherever one is required.
_Avoid_: sub, subject id, user name, OIDC sub

**Decision scope**:
The objects a check-only service may ask the catalog's decision door about on another principal's behalf: every object
for a service holding `decider` on the estate root (one that serves every tenant), otherwise everything held by the
projects and warehouses its own identity holds `decider` on. A project's security admin holds the scope on the project.
`decider` is granted at the estate admin's tuple door or a project's or warehouse's access door, never in values, and no
upgrade revokes it. An object outside the scope is answered refused, as one that does not exist is (ADR 0192).
_Avoid_: external decider, decider role (for a client's estate-wide grant)

**Run rule**:
The opt-in namespace property `rask.requires_run = "true"`: under it, every write that adds data names its run and
its inputs. A namespace declares it once, when it is created, by its project's admin (the estate admin where no
project owns the namespace), and every namespace beneath is bound by it. A name never says whether the rule holds
(ADR 0211).
_Avoid_: tier, silver/gold rule

**Label**:
A classification a project defines (a name, a scope, a kind) and an object's owner or a modifier attaches to a table or namespace.
How a project layers its data (bronze, silver, gold, or anything else) is a label it defines. A label authorizes
nothing (ADR 0211).
_Avoid_: tier, tag (a Lance tag is a named version)

**Write judge**:
The one decision every write door in the catalog asks before it writes: may this operation, on this table, by this
caller, under this run, proceed. It answers allow or refuse, and it owns the caller's write permission as well as the
run rule, so no write door decides on its own.
_Avoid_: tier judge, write gate

**Write governance**:
The rules the catalog applies in its own write path to every write, so no writer can bypass them: the writer's
permission, the run rule where a namespace declares it (ADR 0156, ADR 0211; the run-and-inputs rule is LH-225), the
reserved platform keys and primary key, and the table's data contract (ADR 0212).
_Avoid_: tier governance, the medallion service, the cascade

**Pipeline**:
The user's job that reads one table and writes the next through the catalog, on their own engine.
_Avoid_: stage runner, cascade

**Commit announcement**:
The event the catalog publishes for every committed write, read by a pipeline from the catalog's commit feed
(`GET /management/v1/commit-events`) with its own token. The NATS topics it travels on are internal.
_Avoid_: cascade head, bronze arrival

**Data contract**:
The ODCS v3 document a table's owner or a modifier sets, naming the columns its consumers rely on. The catalog refuses a commit that
drops, renames, retypes or loosens one of them, and checks nothing else of it (ADR 0212).
_Avoid_: quality gate, schema registry, promotion gate

**Tag**:
Lance's named pointer to one version of a table. A pipeline marks the version it vetted with a tag under a name it
chooses, and its readers open that tag; the names under `rask.clone.` and `rask.trash.` are the catalog's.
_Avoid_: published version, publication, promotion, release

**Erasure obligation**:
A data subject's erasure the catalog has accepted for one table, open until the catalog has itself read that the
subject is gone from everything the table's owner can rewrite, and every table derived from that table holds an
erasure obligation following it. The owner's own job does the rewriting; the catalog never does it, never retries it,
and shows the obligation overdue once its deadline passes.
_Avoid_: erasure job, erasure task, GDPR request

**Derived table**:
A table written by a run that declared another table, or a table derived from it, among its inputs. A write that
declares no inputs derives from nothing, whatever it read: the catalog cannot see what a pipeline read. An erasure
obligation on the first table is held until each derived table holds one of its own that follows it, recorded with a
predicate of that table's own, since the first table's predicate cannot judge another table's columns. The catalog
finds it from provenance and from the inputs a write declared just before its commit, so a commit nobody announced is
found all the same.
_Avoid_: downstream tier, child table

**Late derived table**:
A derived table whose write came before its source's erasure obligation was released but was found only after, so no
obligation following the released one could hold it. It is reported for whoever may erase it to record an obligation
of its own; the release itself stays final.
_Avoid_: missed table, escaped table

### Lineage

**Provenance**:
The catalog's own record of a commit: the run and job it belongs to, who made it, the table and version it wrote, and
each table and version it declared as input. It is fact, because the catalog made the commit.
_Avoid_: edge list, lineage feed, provenance graph

**Lineage**:
What a table was built from and what was built from it, with the run behind each step, answered by the catalog from
provenance and shown to a reader only as far as that reader may see each table.
_Avoid_: lineage graph (for the catalog's answer), data flow

**Run**:
One execution of a job. A write names the run it belongs to when it commits; under the run rule it must.
_Avoid_: execution, attempt

**Job**:
A named piece of work a pipeline runs again and again, named as OpenLineage names it, by a namespace and a name.
_Avoid_: task, stage, workflow

**Commit feed**:
The ordered list of commit announcements a pipeline follows to react to writes, each reader seeing only the tables it
may see.
_Avoid_: lineage feed, event log, run feed

**Lineage tool**:
A product outside the lakehouse that draws lineage across systems, down to columns, from what engines report to it and
from the lakehouse's commit announcements. The lakehouse runs none and delivers to none.
_Avoid_: graph backend, lineage service
