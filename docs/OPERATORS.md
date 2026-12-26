# Operators: what the platform runs, and what rask's own would reconcile

Which Kubernetes operators sit around rask, who installs them, and the operational procedures rask itself owns
(secrets, signing keys, NATS users, credentials, the catalog's database, § 5 onward).

## 1 · Prerequisites are the platform's

The product chart installs rask and nothing else ([ADR 0153](adr/0153-the-app-chart-is-the-product.md)). Every
operator and control plane rask relies on is a prerequisite the platform runs, named by reference; development
installs each from `deploy/fixtures`, its own Helm release, before rask's (`make k3s-up`;
[architecture/deployment.md](architecture/deployment.md)):

| Prerequisite | What rask renders against it |
|---|---|
| **External Secrets Operator** | the ExternalSecrets and SecretStore behind every credential a pod takes as a Kubernetes Secret (§ 8) |
| **NATS JetStream** | the stream Job that declares rask's streams and durable consumers, and one bus user per app (§ 7) |
| **Postgres** | the catalog's own database, always (§ 9: its migration Job, issued its credential by the store, and the catalog's and maintenance's pods with their credential files), and OpenFGA's config file (`<release>-infra-credentials`) while the chart runs OpenFGA: `postgres.externalHost` with `postgres.egress`, or in development the `postgres` fixture (`postgres.enabled`) |
| **The OTLP gateway** | `observability.export.endpoint` and `observability.identity.audience`: each service exports to the gateway as itself with its ServiceAccount token ([ADR 0215](adr/0215-each-service-exports-its-telemetry-to-the-platforms-gateway-as-itself.md)); the gateway, store, dashboards and alerting are the platform's |

**Four things the platform owes the lakehouse**, since rask runs no gateway, no telemetry store, no object store and,
in production, no OpenFGA:

- **An OpenFGA sized for every door's checks at once, with its ListObjects deadline named.** Every governed door asks
  OpenFGA with `HIGHER_CONSISTENCY`, so its caches answer none of it, and the doors share its datastore connections. On
  the size leg of the load harness (100 tenants of 20 tables, two catalog replicas, 16 workers), the development OpenFGA
  on 10 datastore connections held a check of one warehouse 1.8 s in its queue, and the warehouse listing answered p99
  4,155 ms against its 4,000 ms ceiling ([load/2026-12-20-rev282.md](load/2026-12-20-rev282.md)). Size the platform's
  OpenFGA so that leg passes against it, and set `auth.fgaListDeadline` to the `OPENFGA_LIST_OBJECTS_DEADLINE`
  and `OPENFGA_LIST_USERS_DEADLINE` it runs with, which must be equal
  ([ADR 0237](adr/0237-the-root-listing-narrows-its-warehouses-by-openfgas-whole-list.md)). Keep its
  `OPENFGA_LIST_OBJECTS_MAX_RESULTS` at 1,000 (its default) or above: the catalog reads a ListObjects answer of 1,000
  objects as possibly cut (`fga_reads.LIST_OBJECTS_SERVER_CAP`) and every shorter one as whole, so under a lower cap a
  caller holding more objects than it is shown fewer tables, warehouses, projects and roles than it may see, and nothing says so.
  A list that stops at the deadline is answered 503 wherever it would decide what a caller sees of a project, warehouse or namespace.
  Run v1.23.1, the version the chart pins, or a later one: on v1.18.3 one question that took every datastore connection
  locked the server up, so that it answered nobody for the minute it was watched and did not stop on SIGTERM.

- **A traffic policy on the Gateway that serves the chart's HTTPRoutes.** No lakehouse service limits a caller's
  request rate (the catalog sheds only concurrent writes). The door to limit first is the catalog's decision door,
  `POST /management/v1/decisions/check` under the catalog's public prefix: one question names up to 1,000 objects and
  costs about 40 OpenFGA batch requests, and any signed-in caller may ask. A per-client limit of a few requests a
  second there, and a looser one on the rest of `/api/*`, is the platform's to set and tune; rask has measured none. No
  lakehouse service compresses an answer either, so compression, where it is wanted, is this Gateway's as well.
- **A count of the audit records the OTLP gateway admits**, as the metric `audit.records.admitted`
  ([architecture/deployment.md](architecture/deployment.md), "The trail's records are counted"). The rules in
  `deploy/alerting/rules.yml` compare it with what the services count, so a trail that loses records pages somebody.

- **A byte quota on a warehouse, where one is wanted, as a hard quota on its bucket.** The lakehouse counts no bytes
  and sets no quota ([ADR 0234](adr/0234-a-warehouses-byte-quota-is-the-platform-stores-and-a-full-store-is-answered-507.md)).
  A write through the catalog's doors that the store refuses at its quota is answered 507 and recorded once at WARN as
  `object_store_full`; a client writing on a vended credential reads the store's own refusal. The words the catalog
  recognises are RustFS's ("Bucket quota exceeded", measured on 1.0.3): on another store, a full bucket reads as a 500
  until that store's words are added to `lakehouse.storage.outage`.

The lakehouse runs no compute and submits no job ([ADR 0155](adr/0155-the-medallion-is-tier-governance-in-the-catalog.md)):
KubeRay, Kueue, GPU operators and whatever orchestrates a pipeline belong to the user who runs that pipeline, and no
lakehouse service imports `ray` (the import contract `the-lakehouse-knows-no-client`).

### Which Lance log answers which question

`observability.lanceLog` is the services' `LANCE_LOG`. By default it logs each file Lance creates or deletes and each
dataset it opens or commits. Add one of these to the value while you look for a cause, and keep `lance::error=off`:

- **Why is a query slow?** `lance::events::execution=info` logs one line for each plan: its rows, requests, bytes read
  and peak memory. `lance::events::io_events=info` adds each index and index part it loaded from the store.
- **Does the store slow Lance down?** `lance::events::object_store::throttle=debug` logs each request the store
  throttled, and each change Lance made to its request rate.
- **What uses the memory?** `lance::events::memory=info` logs the peak memory of each write, update and index build, step
  by step. It logs nothing unless the process runs with `LANCE_MEMORY_OBSERVE=1`, which the chart does not set.

### Which figure answers which question

The services and the operator export these to the gateway as themselves: `service.version` names the build, and
`service.instance.id` tells one process from another (the development gateway adds the pod as `k8s.pod.name`). The names
are OpenTelemetry's; a Prometheus-shaped store writes `.` as `_` and adds the unit and `_total`. The development
dashboards *Processes* and *Commits* draw them.

| Question | Figure |
| --- | --- |
| Does a pod come near its memory limit? | `process.memory.usage` |
| Is a pod short of processor time, or does something block it? | `process.cpu.time`, `eventloop.delay` |
| Who does not answer a pod? | `dependency.answering`: 1 or 0 for each `dependency` |
| Can the services still fetch the keys that verify tokens? | `oidc.fetch.failed`, by `issuer` |
| Is the database slow, or refusing? | `db.client.operation.duration` by `db.operation.name`, with the server's code in `error.type` |
| What became of the commits? | `catalog.commit.attempts` by `lance.catalog.outcome`: `landed`, `lost` (another writer came first) or `gave_up` (the last try lost too) |
| Why does a door answer 409? | `problems.answered` by `error.type` |
| Do writers wait for one another? | `catalog.commit_turn.wait.duration` by `lance.catalog.outcome` |
| What did a slow insert wait for? | its trace: `catalog.write <operation>` is the write of the files, beside the turn, the commit and the database |
| Does a timer run, and how long does a turn take? | its trace, `timer <name>`, and `timer.turns` by `outcome` |
| Is telemetry itself lost? | `otel.sdk.processor.*` and `otel.sdk.exporter.*` with an `error.type`, and `otel.sdk.exporter.operation.duration` with an `http.response.status_code` of 400 or more for an export the gateway refused; the alert `TelemetryLost` reads them |

### How much memory a request takes

The doors that read or rewrite rows run in pods of their own, `<release>-catalog-rows` (ADR 0239), so the size of a row
decides what one request can do there and nothing in the catalog's other pods. An `update`, a `merge_insert` or a condition
may take a third of the rows pods' memory limit (`resources.catalogRows.limits.memory`), or of 1 GiB where there is no
limit, so a higher limit admits larger ones. A query's
answer may take `catalog.queryMaxResponseMb`. A request over either is refused 400, with the number of rows that fit where
fewer would.

- **Keep images, audio and other large values in a blob column.** An update or a merge rewrites whole rows and reads a plain
  column in batches of 128 rows, up to six at once, so with 1 MB in each row an update of 300 rows takes about 770 MB. Of a
  blob column it reads only the rows it changes.
- **A condition on a plain column reads the whole column**, in the same batches. With 1 MB in each row that is about 770 MB at
  once, so a filter on it is refused, in a query and its plans, an update, a delete and a merge, and so is an alias over it
  for more rows than fit. A condition on a blob column, such as `image is not null`, reads none of its bytes, and `count_rows`
  answers either, since it reads fewer rows at a time.
- **A merge holds the rows it is sent about five times**, so one of more than about a fifteenth of the memory limit is refused,
  whatever the size of a row.
- **Work that does not fit runs on the caller's own compute**, with the credential the catalog vends.
- **The budget is one request's.** Several heavy requests at once can still exceed a rows pod, and Kubernetes then ends it
  and every request it was answering. Permission checks, metadata and the commits of files a client wrote go on.
- **The commit of files a client wrote runs in the catalog's own pods**, and may take a third of their limit
  (`resources.catalog.limits.memory`): 8 bytes for each key it writes and 40 for each row it moves. At the default 640 MiB
  that is about 27.9 million keys or 5.59 million moved rows. A larger commit is refused 400 with `rows_that_fit`: commit
  fewer rows at a time, or raise that limit.

**What a caller sees when a rows pod is ended.** 503 code 17 where nothing can have been written or sending again is safe. A
read, a request that reached no rows pod and a write whose body had not been taken whole are told `Retry-After: 5`. A write
with an `Idempotency-Key` that was lost is told `Retry-After: 60`: the ended attempt holds its key that long, and the request
sent again earlier is refused 409. Any other write is answered 500 code 18: it may have landed, so read the table before
sending it again. So is a create with `mode=Overwrite`, even with a key: read the table, then send it under a new key. An
answer that had begun ends with its connection.

**Sizing the two.** The smallest limit, in steps of 128 MiB, under which a catalog process ended the request well three times
in a row (measured with 2 CPUs; a pod on the development estate rests about 60 MiB higher than the process measured):

| What it runs | Limit | Peak |
| --- | --- | --- |
| nothing (1 CPU) | 384 MiB | 278 MiB |
| 32 describes at once | 512 MiB (none smaller tried) | 291 MiB |
| one query answering 15 MiB (1 CPU) | 384 MiB | 292 MiB |
| eight such queries at once (1 CPU) | 512 MiB | 426 MiB |
| one insert of 64 MiB (1 CPU) | 640 MiB | 552 MiB |
| one insert of 128 MiB (1 CPU) | 896 MiB | 789 MiB |
| one insert of 256 MiB | 1408 MiB | 1299 MiB |
| two inserts of 256 MiB at once | 2304 MiB | 2262 MiB |
| those two and eight queries | 2560 MiB | 2541 MiB |
| an update of as many 1 MB rows as the limit admits (1 CPU) | 512 MiB | 471 MiB |

- **The rows pods** (`resources.catalogRows`) are filled by inserts. A rows pod admits `catalog.maxConcurrentWrites` of them
  at once (8), which together count for at most `catalog.maxConcurrentWriteBytes` (512 MiB). A write counts for its body as
  it is sent, or for what has arrived where it declares no length, and from just before its rows are unpacked for what they
  take unpacked and cast to the table's types, which is more for a compressed body or for rows a cast makes larger. Rows that
  share one value count for it once each. Beside its values a write counts 512 bytes for each column of each record batch,
  nested ones too, and 90 for each blob, a quarter more for the rows of a merge, and for JSON a quarter more than its text and
  what its costliest value holds. A write that would pass either limit is answered 429 with `Retry-After` and has changed
  nothing. In memory a write takes up to about four times what it counts for (measured with eight at once: 2.0 times for
  uncompressed creates, 1.1 for zstd ones, 2.6 to 3.6 for compressed inserts whose cast doubles them; one at a time over some
  fifty kinds of rows: at most 4.4). So the memory limit must hold 768 MiB, for the process with its caches full, plus 4 ×
  `catalog.maxConcurrentWriteBytes`: 2816 MiB at the defaults, under a limit of 3 GiB. The render refuses a smaller limit, one
  not in `Mi` or `Gi`, and a `maxConcurrentWriteBytes` below `catalog.maxBodyBytes`.
- **One JSON value is taken by what is in it more than by its length.** To store it Lance builds every object, array and
  element in memory, up to 560 bytes for each byte of text (`[{},{},…]`, pylance 15.0.0), so a value counts for each of them
  beside twice its text. One that counts for more than `catalog.maxBodyBytes` is refused 400: at the defaults one of more than
  about 500,000 objects, 1 million arrays, 3 million numbers or 128 MiB of text. Split it over rows, or keep it as text.
- **The catalog's own pods** (`resources.catalog`) are filled by their caches, which take up to 40 % of the limit
  (`catalog.lanceCache`) and reach their full size from 960 MiB.
- **More replicas of either** need more database connections: § 9.

## 2 · What git declares: the estate in the chart, the tenants as resources

An estate is declared in git in two parts (ADR 0235), so an install from git holds its tenants with no call to any
door. Argo CD applies both: the lakehouse's chart and the tenant resources.

**The estate, in the chart.** The chart renders the estate's own grants into the ConfigMap
`<release>-catalog-declaration` (key `declaration.json`), which the catalog mounts as a volume at
`/etc/rask/declaration` (`LANCE_DECLARATION_FILE`), so a change reaches a running pod with no roll ([[XC-011]]):
`admins`, from `auth.bootstrapAdmin` (`admin` on `estate:rask` and `owner` of the estate's own warehouse,
`warehouse:lance_catalog`), and `roles`, the machine roles the release's services hold on the estate root
(`lance.fgaEstateRoles`), the rask operator's `operator` among them where `operator.enabled` names its ServiceAccount.
Changing `auth.bootstrapAdmin` moves both tuples to the new principal at the next tick, and the audit trail names each
revoke and grant (`access_tuple_delete`, `access_tuple_write`, subject `system:declaration`). No hook writes OpenFGA.

**The tick.** The catalog's fixed timer `catalog-declaration-converge` (`catalog.declarationConverge.periodSeconds`,
every 60 s by default) runs in every replica and one replica claims each window on the catalog's database
(`catalog.services.timer_windows`); that replica reads the mounted file and writes the grants it asks for, and takes
from the release's own accounts each machine role on the root git stopped declaring
(`catalog/api/declaration_converge.py`). A grant it writes is recorded as a row of `rask.declared_grants`
(`source = 'converge'`) before its tuple, and only a recorded tuple is revoked once git stops declaring it, so a grant
made at a door is never taken. The estate's administrator moves only once the successor holds both rungs. A file that
cannot be read as a declaration converges nothing and releases nothing.

**The tenants, as resources.** Projects, warehouses, a project's roles and grants on a project, warehouse or namespace
are lakehouse resources (`rask.dev/v1alpha1`: `LakehouseProject`, `LakehouseWarehouse`, `LakehouseRole`,
`LakehouseGrant`), applied to the namespaces the rask operator watches. The operator is its own release
(`operator/charts/rask-operator-crds`, then `operator/charts/rask-operator`, ADR 0235) and reaches the catalog only
through its doors, as the declaring identity (below); each resource reads `Ready` once the catalog holds what it
declares. A lakehouse installed with no operator holds no tenant until a door makes one. Namespaces, tables and
people's grants other than a project's admins stay with their doors.

A first tenant, a project administered by one person and its warehouse on a bucket of its own, applied beside the
operator's release:

```yaml
apiVersion: rask.dev/v1alpha1
kind: LakehouseProject
metadata: {name: research, namespace: <a namespace the operator watches>}
spec:
  id: research
  admins: ["<idp-id>~<user id>"]
  maintenancePolicy: {retentionDays: 30}
---
apiVersion: rask.dev/v1alpha1
kind: LakehouseWarehouse
metadata: {name: research, namespace: <the same namespace>}
spec:
  projectRef: {name: research}
  id: research
  bucket: research
  active: true
  managedAccess: true
  deleteProfile: {mode: soft, graceDays: 7}
```

`maintenancePolicy` is the policy of every table of the project that has none of its own and none on a namespace, with the
fields of the catalog's policy door. The operator sets it before the project reports `Ready`, and a warehouse waits for its
project's `Ready`, so the first table already stands under it. `managedAccess: true` takes the right to grant from the
owners of the warehouse and of what is in it; a holder of `manage_grants` and the project's admins keep it. Leaving either
out is a statement too: the project has no policy of its own (the estate's defaults apply) and the warehouse no managed
access, and the operator removes what was set earlier, a policy somebody set by hand before the project was declared
included.

The operator's release lists, per watched namespace, the ids its resources may declare (`watchNamespaces:
{<namespace>: {projects: ["research", "team-a-*"], warehouses: [...]}}`, each an exact id or a prefix ending in `*`;
the release's own namespace may declare any id unless it is listed). A resource naming an id outside its namespace's
list reports `Ready=False` reason `Conflict` and the operator calls no door for it (ADR 0235, amendment of 2026-12-11).
`kubectl wait --for=condition=Ready -f <file>` returns once both stand, marked `managed_by: git`. A project or warehouse
that already stands is taken over only with `adopt: true` on its resource, and is otherwise refused and left as it
stood. A grant to a pipeline's ServiceAccount is a `LakehouseGrant` (`target: {warehouseRef: {name: research}}`,
`relation: writer`, `principal: kubernetes~system:serviceaccount:<namespace>:<name>`). `make k3s-tenants` applies the
development estate's own files under `deploy/tenants/`.

**`managed_by: git` and the lock.** Each declared project and warehouse carries `managed_by: git` on its record. A
door asked to change what git declares of it answers 403 code 15 naming the declaration, audited as a denial with reason
`managed_by_git`: for a warehouse, a re-`POST /management/v1/warehouses` of its id, `deactivate`, `activate`,
`protection`, `managed-access/set`, `DELETE` and `release`; for a project, a plain re-`POST /management/v1/projects` of its id, `protection`, `policy/set`, `policy/delete`, `DELETE` and `release`. The lock is asked after the door's own
authorization, so only a caller who could otherwise make the change learns that git owns it, and it holds on a stack
that authenticates nobody. A project's and a warehouse's doors admit one caller past the lock: the account holding
`operator` on the estate root (the rask operator's ServiceAccount, declared with the chart's `operator.enabled`, ADR
0235), which also makes a project or a warehouse as git's (`POST /management/v1/projects` or `/management/v1/warehouses`
with `managed_by: "git"`; `adopt: true` to take over one that stands, which is otherwise refused 409 and left as it
stood), reads one git declares, and releases one (`POST /management/v1/projects/{id}/release`,
`/management/v1/warehouses/{id}/release`). A warehouse's bucket carries its mark, the bucket tag `rask.warehouse=<id>`
the catalog writes on a bucket it makes, and a create over a bucket that already stands is admitted only on that mark:
a bucket made outside the catalog (one the platform provisioned ahead, say) is taken over only by a create that adds
`adopt_bucket: true`, which asks `can_adopt_bucket` on the estate root and writes the mark, and a bucket marked for
another warehouse is refused 409 whatever the create says. A create the storage probe refuses takes its mark off the
bucket it adopted and keeps the bucket's other tags; where the store does not take that, the catalog logs
`warehouse_bucket_not_given_back` and the tag is yours to remove. The rask operator's resource carries no such field: a bucket
a declared warehouse names is made by the catalog, or stands already with the tag `rask.warehouse=<warehouse id>`, which
the catalog takes with no step by hand. A platform that makes its own buckets sets that tag when it makes one. Only a
bucket without the tag needs the estate's administrator, who adopts it once before git declares the warehouse.
The catalog's canned policy grants `s3:GetBucketTagging` and `s3:PutBucketTagging` for this; a platform store
replacing RustFS must honour bucket tagging. It also grants `s3:ListBucketVersions` and `s3:DeleteObjectVersion`, which a
warehouse delete with `purge_bucket=true` empties a bucket that keeps versions under: a platform store's own copy of the
policy must hold both, or that delete is refused with the bucket still standing. A bucket whose default encryption is a
customer-managed KMS key works only when `vending.encryption` names that key: a vended session may use no other, so its
reads and writes there are refused, and the one value serves every warehouse of the estate. A warehouse it makes grants it nothing: the project's admins own it through
the project. Its delete ends only what is empty and unprotected: `force` on a declared project, and `cascade`,
`purge_bucket` or `force` on a declared warehouse, are refused 400, a declared warehouse whose trash still holds a
dropped table is refused 409 naming it, and a warehouse deleted with its bucket kept leaves that bucket to its project's
admin to purge (it comes back as git's only with `adopt: true`). A declared warehouse whose delete started and stopped
is still released, and its project's admin then finishes the delete. The estate's administrator does not hold that role, and a plain create of
a project or warehouse git declares is refused like any other change to it. Grants, namespaces and tables beneath a declared object stay with their doors.
A role of a declared project is declared the same way (`POST /management/v1/projects/{id}/roles` with `managed_by: "git"`,
`adopt: true` to take over a role of that name with whoever is in it; a declared create of a role git already declares
answers it 200 as it stands, with the description it names or none, so the identity finds a role by its name; 409 code 14 means the role changed while it was claimed, and the create is sent again). While
git declares a role, its `assignees`, its `owners`, its `description`, its `DELETE` and its `release` (`POST .../roles/{role_id}/release`) admit that
identity alone, and every other caller its own door would admit is answered 403 code 15, an owner of the role included; reading it and granting to
it stay with their doors. A role git declares is made with no owner. One adopted keeps the owners it had, who fill nothing until it is released. So that nobody else decides who a declared role reaches or whether it stands: a declared
create in a project git does not declare is refused 409 code 2; a declared role holds only people and declared roles
(another role as its assignee is refused 400, and an adopt of a role holding one 409 code 2); and a role, or a
project, is released only once no declared role is held by it (409, the roles in `holds`). Deleting a declared
project ends every role of it. Once the declaration names no declaring identity, the catalog's converge hands every declared role back to its project's role doors, with the projects it releases. The identity may not put itself in a role, fills a role that administers a project on
`can_declare_grants`, and is refused, like anyone, removing the last person a project's `admin` reaches (409 code 14). A warehouse is
marked only once the catalog has established it to the end (its record, its row in its own catalog, its grants), so
one whose establish failed part-way is established again by the operator's next reconcile and is not locked meanwhile.

**Removal from git.** The operator releases an object when its resource is deleted under `deletionPolicy: Retain` (the default), at the
object's release door: its `managed_by` clears, its data and records stay, and its doors change it again. While the
estate declaration names no declaring identity (`operator.enabled: false`), nothing would ever release what the
identity marked, so the catalog's tick releases every marked project, warehouse and role to its doors.

**Taking an estate down.** Delete the tenant resources first and wait until none is left (`kubectl delete -f <tenant
files>` returns then), next `helm uninstall rask-operator`, then the lakehouse (`helm uninstall rask`), and last the four
`rask.dev` resource definitions, which `helm uninstall rask-operator-crds` keeps: `kubectl delete crd` removes them with
any resource of theirs still standing. With the operator gone first, a deleted resource and its namespace stay
`Terminating` on a `rask.dev/...` finalizer and nothing reports why. With the lakehouse gone first they stay so too,
while the operator asks a catalog that does not answer: a deleted resource reads `Ready=False` reason
`CatalogUnreachable`. One that is not deleted keeps the `Ready` the catalog last answered, and its `CatalogAnswered`
condition reads `False`. Installing the missing part again lets both finish, within one `recheckSeconds`. A deleted project waits for the
warehouse, role and grant resources that name it, and a deleted warehouse or role for the grants that do: until those are deleted too it
reads `Ready=False` reason `DependentsRemain`, naming them.

**Deleting one tenant's namespace.** The operator holds its rights in a watched namespace through a Role and RoleBinding
its chart renders there (`rask-operator`), and no right across the cluster. Deleting the namespace deletes those two with
everything else, in no set order, so a tenant resource may be left on its `rask.dev/...` finalizer with an operator that
may no longer read it. Take the tenant down in this order:

1. Delete the resources and wait until none is left:
   `kubectl -n <namespace> delete lakehousegrants,lakehouseroles,lakehousewarehouses,lakehouseprojects --all`. The command
   returns once each is released; the order among them is the operator's to keep.
2. Take the namespace out of the operator's `watchNamespaces` and upgrade its release. An operator that starts while it
   still watches a namespace without its Role cannot read it, and never becomes ready.
3. Delete the namespace.

Where the namespace was deleted first and stays `Terminating`, the Role cannot be made again: the API server refuses every
create in a namespace being deleted. Give the operator the same rights across the cluster until it has finished, from the
Role of a namespace it still watches (its release's own, say), then take them back:

```sh
kubectl -n <release namespace> get role rask-operator -o json \
  | jq '{apiVersion, kind: "ClusterRole", metadata: {name: "rask-operator-finishing"}, rules}' | kubectl apply -f -
kubectl create clusterrolebinding rask-operator-finishing --clusterrole=rask-operator-finishing \
  --serviceaccount=<release namespace>:rask-operator
kubectl wait --for=delete namespace/<namespace> --timeout=15m
kubectl delete clusterrolebinding,clusterrole rask-operator-finishing
```

The operator tries each resource again within its `recheckSeconds`, so nothing is restarted. Do not remove the finalizers
by hand: the namespace goes, and whatever the operator had not released yet, the project at least, stays marked as git's
with no resource left to release it, so its doors refuse everyone until a resource declares it again.

**Grants the declaring identity makes.** The identity hands out a rung on a project, a warehouse or a namespace at the
object's own grant door (`POST .../access/grant` and `.../access/revoke`, and a project's `PUT`/`DELETE .../members`),
admitted on `can_declare_grants` on the estate root in place of the object's own grant rung; a table's rungs and the estate's own warehouse, with every name in it, are not its to hand out on, and it may not name itself (403 code 15). Every rung it asks for is recorded in
`rask.declared_grants` under `source = 'identity'`, so `access/declared` lists it and the identity stops asking for it:
one the store lacked with `written = true`, before its tuple is written, and one somebody already held, granted at a
door, with `written = false`, left as it stands. Its revoke removes a tuple it wrote; of a rung it found it drops the
record and leaves the tuple, and it answers 200 for either and for a rung it never asked for, changing nothing, so a
grant made at a door outlives every declaration of the same shape. Its revoke on a namespace reaches the one that stands
and each one in the trash that it recorded the rung on under that name, so an undrop brings back no rung git took away. The catalog's own tick reads only the rows it wrote
(`source = 'converge'`, on the estate's own objects) and revokes none of the identity's. A project's or a warehouse's delete removes the identity's
records on it with its row. A namespace that does not exist is answered 404 code 1. The last-administrator rule refuses
the identity's revoke of a project's `admin` as it refuses anyone's (409 code 14). A rung the identity recorded that
anyone else revokes at a grant door loses its record with its tuple, so the same rung granted again at a door is the
door's and the identity's revoke leaves it. Where the store did not answer a grant's write, or the tuple was removed by
the raw tuple door or an offboarding, the record stays, and the identity's next grant of the rung writes it; a rung of
that shape granted at a door in between is taken back by the identity's revoke.

The role itself is git's alone: the raw tuple door refuses a write of `operator` on the estate root (403 code 15), so
no estate admin can make a declaring identity git does not name, and the offboarding door refuses an account the
mounted declaration names (400 code 13), whose role the converge would write back. Every tick takes `operator` on the
root from each holder the declaration does not name, a user or a role's assignees alike, and announces each revoke as
any of its revokes; no holder is reviewed or removed by hand.

**Tuples a model change leaves behind are the catalog's to remove.** A model change that rewrites or removes tuples
ships a tuple migration (`lakehouse/governed/auth/tuple_migrations.py`; the model's `CHANGELOG.md` names each under
`Tuples:`). The catalog's boot runs every migration the store does not record, after it publishes its image's model and
before it serves, one replica at a time, and records each on the estate root once it has run to its end; there is no
step to take at a door. Migration `2026-12-03-lineage-account-leaves` deletes `governance_prober` on the root from every holder and
`decider` from the release's former ServiceAccount `<release>-sa-lineage`, which the catalog names from its own account
in `LANCE_OWN_ACCOUNTS` (`<release>-sa-catalog`). A catalog whose list names no such account takes the probes, leaves
every `decider`, logs `openfga_tuple_migration_step_skipped` (WARNING, `migration`, `step`, `changed`, and the
migrations after it left `waiting`) and records nothing, so the next boot that names the account runs the migration
again and then the ones waiting. To read it back, the catalog logs `openfga_tuple_migration_ran` (`service`, `store_id`,
`migration`, `model_change`, `changed`) for each migration it ran and `openfga_tuple_migrations_current` (`service`,
`store_id`, `ran`, `already_recorded`) at every boot, and the root's records are read at the tuple door, which refuses
to write or delete one:

```sh
curl -sS -H "Authorization: Bearer $TOKEN" \
  "$EDGE/api/catalog/management/v1/access/tuples?object=estate:rask"
```

where each migration the store has run is a `tuple_migration:<id>` user on the relation `tuple_migration`. A migration
that fails leaves no record and ends the boot, which the next start runs again.

**The drift report's grant census is bounded by time, not by the store's size.** Maintenance's hourly audit reads the
store's grants through the catalog (`GET /management/v1/grants/census`), which pages the whole store within the
catalog's request deadline (`LANCE_REQUEST_DEADLINE_SECONDS`, 300 s by default); a page of 100 tuples took 5.5 ms on the
development store (measured 2026-12-11), so the bound is about 54,000 pages. A store the catalog cannot read to its last
page in that time is answered 503 (code 17) and logged `openfga_census_deadline_passed` (ERROR) by the catalog;
maintenance logs `reconcile_source_unavailable` with source `fga:tuples`, its `reconcile_report` lists the eight
categories built on the census as unavailable (`ghost_projects`, `ghost_warehouses`, `unreferenced_projects`,
`untenanted_warehouses`, `ghost_tables`, `ghost_namespaces`, `ungoverned_tables`, `unlinked_objects`; their
`maintenance_drift_items` series keep the last count), and the expired-trash purge waits, as it does whenever a category
other than `ghost_namespaces`, `unlinked_objects` and `untenanted_warehouses` is unavailable. Those three judge only
grants, which change neither the bytes the purge deletes nor the live tables it checks them against. No alert fires on
it: read those log lines. The bound moves with the chart's `catalog.requestDeadlineSeconds`, which sets the catalog's
deadline and, with a few seconds' margin, maintenance's wait for the answer.

**A warehouse that lost its link to its project** is named under `untenanted_warehouses`: OpenFGA lacks its `project`
tuple, so the project's rungs do not reach it, or the project's `child` tuple that names it, so whoever sees only
something in the warehouse does not see the project. `POST /management/v1/grants/tenancy/rebuild` writes what is
missing.

**A table or namespace that lost its link to its container** is named under `unlinked_objects`: OpenFGA lacks its
`parent` tuple, or the container's `child` tuple that names it, so the container's readers cannot read it. With
`maintenance.driftRepair` on and `maintenance.driftRepairDryRun` off, the audit has the catalog write the missing tuples
back (`POST /management/v1/grants/links/rebuild`), and `drift_repair_result` lists them under `linked`. The catalog
judges each object again as it writes, and says why it left one (`kept_by_the_catalog`). An object whose `parent` tuple
names another container than its name does (`linked_elsewhere`), alone or beside the right one, lets that container's
readers in. It is reported and never asked for: find out from the audit trail which is right, then correct the tuple.

A table that holds no tuple at all is under `ungoverned_tables` instead, and the same repair writes its link back, so its
container's readers read it again. A grant made on the table itself, its owner's included, is not restored: make it
again. A table without a uuid is only reported. Neither finding holds up the trash purge.

**Why a link repair cannot race another request.** The catalog locks each object's row, judges the object again, and
writes the tuples before it lets the row go. Every request that moves or ends an object writes its row, and after that
reads, or reads again, the tuples it moves or revokes. So it either came first, and the row says so, or it waits for the
row and then finds the tuples written.

A table is judged on its row, and one that has none is refused:

- A create, declare or register owes its step on the row until the tuples are written or, when it is undone, until the row
  goes. A table that owes a step is refused.
- A rename owes its step from before it moves the `parent` tuple until it has written the `child` tuple on the
  destination. The row's revision tells a finished rename from none.
- A drop, a cascade, a deregister and a warehouse's delete mark the table before they take its name away, and revoke its
  tuples afterwards. An undrop moves the revision too. While a table's row is unchanged its namespace also stands: a drop
  of the namespace alone is refused, and a cascade marks the table first.
- The catalog's timer acts only on a row that owes a step.

A namespace is never renamed and may have no row to lock, so the repair claims it first, as the ghosts' repair does. The
claim is committed by itself, since a delete that finds no row waits for nobody:

- A drop into the trash, an undrop and another repair are refused by the claim, or refuse it.
- A final drop, its cascade and a warehouse's delete take a namespace out of its index, delete the `child` tuple of the
  topmost one, delete each one's row, and then read its tuples again and revoke them. They delete a row whatever it holds,
  so the repair looks the namespace up in its index once it holds the row, and refuses one that has left. A repair that
  found it there may write the `child` tuple back after it was deleted. It still holds the row then, so the delete of the
  row waits for it, and the read that follows finds both tuples.
- The repair also keeps off the fence a drop raises, on the namespace and all above it. A warehouse's delete raises none,
  and the lookup and the row alone decide against it.
- A create writes its `child` tuple last, once the index names the namespace. The repair may write the same one before it.
  A create that is undone raises the fence, takes the namespace out of its index, and then revokes.

**Reading whether it converged.** A tenant resource says so itself: its `Ready` condition is true once the catalog holds
what it declares, and otherwise names the reason and the catalog's own refusal (`kubectl get lakehouseprojects,lakehousewarehouses,lakehouseroles,lakehousegrants -A`,
then `kubectl describe` the one that is not Ready). Its `CatalogAnswered` condition says whether the catalog answered when
the operator last asked: while it is `False`, `Ready` is what the catalog said before. A resource that failed is tried
again after a wait that grows to `recheckSeconds` (300 by default) and no further. From outside:

- the operator's gauge `rask.operator.resources` counts the resources by `rask.operator.kind` and `rask.operator.ready`,
  and the alert `LakehouseResourcesNotReady` fires on a kind that has held one not Ready for 15 minutes. The replica holding
  the lease reports it, so with no operator running there is no series and no alert;
- each reconcile is one trace of the operator's: the span `reconcile <Kind>`, with the resource in `k8s.namespace.name` and
  `rask.operator.resource.name`, and beneath it the catalog calls it made. One that failed has the status `ERROR` and names
  what failed in `error.type` (`CatalogUnavailable`, `Conflict`, …);
- Argo CD calls a resource of a kind it does not know Healthy. `deploy/argocd/lakehouse-health.yaml` teaches it the four
  kinds, and the platform merges it into its `argocd-cm`
  (`kubectl -n argocd patch configmap argocd-cm --type merge --patch-file deploy/argocd/lakehouse-health.yaml`, or the same
  file as a Kustomize patch). `Healthy` is `Ready` for the current generation; `Degraded` a refusal, a conflict or an
  operator without its role on the estate; `Progressing` everything that may still finish by itself: a resource not reported on yet, one waiting for
  another, a catalog that does not answer.

The estate's own grants have no resource; read the catalog:

- the log line `declaration_converged` (logged when a tick changed something or failed), whose `grants_written`,
  `grants_revoked`, `released` and `failed` say what it did; `declaration_converge_failed` (WARNING)
  for each object a tick could not converge, and `declaration_unreadable` (ERROR) for a file it could not read;
- the counter `catalog.declaration_converge.failed`, labelled `lance.catalog.step` with the kind of step that failed,
  which `CatalogDeclarationNotConverging` reads; the log line names the object;
- `managed_by` on `GET /management/v1/projects/{id}` and `GET /management/v1/warehouses/{id}` (`"git"`, or `"self"` for one its own doors manage), which
  the console shows as "Declared in git".

**The operator keeps no state of its own.** Catalog and lakehouse state lives in **Lance manifests on S3** and the
catalog's **Postgres** database (provenance among it, ADR 0231), and authorization in **OpenFGA**; a
resource is intent, never a copy of either. The chart's provisioning Jobs (the object store's policies, the bus
permissions, the signing pairs) stay idempotent Jobs for the development fixtures and the platform's own controllers in
production (§ 3 for the streams): reconciling them continuously would mean holding the platform store's admin
credential, the bus account's signing key and write access to the secret store, which zero trust refuses.

## 3 · Optional: NACK for the streams

The NATS operator's declarative `Stream` and `Consumer` CRDs could replace the stream Job that declares every stream and
durable consumer (§ 7; no service creates one). The Job converges each
object to its declared config on every reconcile and retires the consumers git no longer declares; NACK would remove a
boot-ordering foot-gun, nothing more, and it would be the platform's operator, not rask's. NACK deletes a stream when its
resource is deleted, unless the resource sets `preventDelete`, so each of these would have to set it.

## 4 · Does Lance need an operator story?

**No workflow engine.** Every multi-step path the lakehouse has (bytes-then-commit registration) is token-keyed
idempotent, so JetStream's redeliver-the-whole-message model suffices; a workflow engine would add a state store
dependency for crash-recovery semantics the idempotency keys already give.

> **When to reopen this.** If a multi-step path appears whose steps cannot be made idempotent by any
> caller-chosen key — the honest signal is finding yourself wanting to *generate* an id mid-saga —
> the argument above stops applying and a workflow engine earns its dependency.
>
> **The lakehouse runs no ingest and hosts no workflow engine** ([ADR 0154](adr/0154-the-lakehouse-runs-no-ingest-and-no-workflow-engine.md),
> [ADR 0155](adr/0155-the-medallion-is-tier-governance-in-the-catalog.md)): ingest and data movement are bring-your-own
> client jobs that commit through the catalog. The criterion above is the question any new multi-step path is asked.

**Lance — no operator exists, none is missing.** Lance is a format + libraries; its "control
plane" is the manifest on S3, and CAS commits are the reconciler. The operator-shaped concerns it
DOES have are already owned elsewhere:

| Concern | Owner today | Status |
|---|---|---|
| background maintenance (version expiry, trash purge, orphan scan, reconcile, the due list) | `services/maintenance`: per-table passes on a NATS work queue, held after each commit and at least every `maintenance.queue.recheckHours`, plus the hourly audit and the daily scan (ADR 0198; FAIL-visible) | shipped; compaction and index builds are a bring-your-own job's, judged at `version/create` (ADR 0162). Each due record lists Lance's own jobs in the order they run (`docs/MAINTENANCE-JOBS.md`). On an estate with no such job, `make maintain-due` runs the same caller by hand, as the person whose bearer is in the file `TOKEN_FILE` names (`scripts/maintain_due_tables.py`) |
| stream/bucket/grant provisioning | chart Jobs + seed scripts (idempotent) | shipped; NACK could absorb the stream half |
| version/feature pinning (`pylance`, data_storage_version) | image pins + a probe before a call site + `lance_docs/` | process, not software |

So: nothing to install.

## 5 · Secrets: what a restart of the store does

The development store keeps its contents **in memory**: it is the openbao fixture, not for production. Its seed runs
beside the server and seeds an in-place restart again (§ 6, `chart/templates/openbao-seed.yaml`), so a bare pod restart
needs no release. Each service logs in to the store itself before it serves ([[XC-199]]), asks
again for about two minutes, and then fails its start naming its role, so an empty or unreachable store shows as a
start that failed on its login. The chart renders
no secret store ([[XC-149]]): production names the
platform's Vault or OpenBao, whose operator owns unsealing, durability and rotation, and the External Secrets
Operator is a prerequisite (docs/architecture/deployment.md, Prerequisite in production: the secret store).

## 6 · Event signing keys: provisioning, rotation and loss (LH-064)

Every signing identity (`lance.signingIdentities` in `chart/templates/_helpers.tpl`: the catalog and maintenance) signs the lineage it emits with its own Ed25519 key. The store
holds two secrets per identity, named by its key (the signer's ServiceAccount name, `lance.signingKeys`; the identity
itself is that account's subject, `kubernetes~system:serviceaccount:<ns>:<sa>`): `signing-public-<key>` (field `keys`: comma-separated public NKEYs, current
first, at most one previous) and `signing-key-<key>` (field `seed`: the NKEY user seed). A signer is Ready only
while the kid of its own seed is in its list, so the list is always written before the seed it belongs to. The store enforces the same split: each service logs in as its own ServiceAccount,
and its role's policy reads what its own app needs and no other app's signing key (XC-165, ADR 0169, XC-199), so reaching
:8200 without that login reads nothing.

**The dev OpenBao (`openbao.enabled`) needs nothing from you.** Its `mint` init container generates a candidate
pair per identity on a memory volume the server never mounts, and its `seed` container chooses one pair per identity
(the kept copy, else the store behind the Service, else the candidate), keeps it, and writes the list first. A
rollout therefore carries every pair over; an in-place restart of either container writes the same pair again.

**The platform's store mints nothing.** The render refuses it until the secrets exist and
`--set signing.provisioned=true` attests it. Each identity needs `signing-public-<key>` (field `keys`: its public
NKEYs, comma-separated, current first) written before `signing-key-<key>` (field `seed`: its NKEY user seed);
`nk -gen user -pubout` prints a pair. Tooling for this is the production runbook, which waits for a production
estate (owner, no-prod parking 2026-09-21). Until the keys exist no signer is Ready and none emits.

**Rotation, at most once per 7 days** (the bus keeps 168 h and a retired key must stay listed until nothing signed
with it remains to verify). On the dev OpenBao, with its pod Ready (2/2) and not recently restarted, because the
replacement carries a pair over only from an outgoing pod that is serving a seeded store (LH-347):

```
kubectl exec deploy/rask-openbao -c seed -- bao kv metadata delete secret/signing-key-<key>
kubectl rollout restart deploy/rask-openbao
```

The seed in the replacement pod finds the list without its key, mints, prepends the new public key and keeps one
previous. A replacement pod starts with an empty kept copy, so the old key is not written back (an in-place restart of
the `seed` container would write it back from `/tmp/seed/signing-key-<key>`).

**The command is the metadata delete, never a soft `bao kv delete`.** Measured 2026-10-04 on openbao/openbao:2.2.0:
after `bao kv metadata delete`, `bao kv get -field=seed secret/signing-key-<key>` prints
`No value found at secret/data/signing-key-<key>`, which the seed reads as an absence and so rotates. After a
soft `bao kv delete` it prints `No data found at ...`, which the seed refuses as an unreadable store, so the
replacement pod never becomes Ready and the rollout wedges (the outgoing pod keeps serving, `maxUnavailable: 0`).

Rotation on the platform's store belongs to the parked production runbook. The signer re-resolves its key within
5 minutes and heals in place, and the retired key leaves the list at the next rotation.

**Loss.** A dev OpenBao replacement with no outgoing pod to carry from (a deleted pod, a drained node) mints every
identity afresh and the old public keys go with the old store. Events signed before the loss are refused once
enforcement is on (acked and counted); every signer re-resolves within 5 minutes once the store admits its login again.

**Every replacement invalidates every store token, a surge one included.** The store's tokens live in memory with it, so
the token each service holds names nothing in the replacement. A service reads under its own login
(XC-199), and its loop has that token ask the store about itself every 15 s (`auth/token/lookup-self`, which the
rendered policy grants): the replacement answers `403 permission denied`, the pass logs `secret_store_token_dropped`
and logs in again, and reads are served again within one pass of the replacement admitting the login. Until then a
read that reaches the store (a holder reading its key again, as the signing key's does every 300 s) is
refused and logged `secret_store_read_failed`, and readiness reports `secret-store: unavailable` as `degraded`, which
keeps the pod in rotation (`lakehouse.governed.secrets`; held offline by
`packages/lakehouse/tests/test_a_process_reads_its_secrets_from_the_store_as_itself.py`). Measured 2026-11-14 on helm
rev 8 (openbao/openbao:2.2.0; `kubectl rollout restart deploy/rask-openbao` at 10:33:00 UTC): the
replacement was Ready 21 s later with every signing pair and bus user carried (18 of the store's 20 secrets
byte-identical, the other two the seed's own marker and the re-packed archive of the same bus root), each of the six
lakehouse pods logged `secret_store_token_dropped` and `secret_store_logged_in` on its first pass after that (1 to 6 s
later, 22 to 27 s after the restart), no pod restarted or left Ready, the catalog's `/readyz` answered `degraded` for
5 s, and no read was refused in the five minutes watched: the store's replacement alone restarts no pod.

During a surge two stores answer at the Service's address, and each refuses the other's tokens. A service whose pass
logs in to one can then be refused, by the other, the question about the token it has just been issued: its loop logs
`secret_store_token_cannot_ask_about_itself` once (the same line a role whose policy lost the
`auth/token/lookup-self` grant produces) and logs in again at its next pass, so a login that landed on the store that
then left is replaced within one more pass. Each further login the store refuses in turn waits twice the passes the
last did (1, 3, 7, then 15, four minutes), and the store's first answer ends that. The drill of 2026-11-14 did not
meet this case: the outgoing pod left the Service as the replacement joined it, and each service logged in once. A
replacement that mints a new bus root still needs the NATS pods restarted and the stream Job run again (§ 7).

**Reading it back.** Logged in to the store as an app's own account and role (a token from
`kubectl create token <release>-sa-<app> --audience rask-openbao`, presented at `auth/kubernetes/login` as
`<release>-<app>`), `signing-key-<its key>` reads with a `seed` field, every other identity's key is refused 403, and
`signing-public-<key>` reads for that signer and for every verifier.
`tests/e2e-py/test_each_app_reads_only_its_own_secrets.py` asks exactly this of a deployed estate.

## 7 · Bus users: a session per pod, no stored credential (XC-078, XC-199)

The NATS bus is a prerequisite rask never installs (ADR 0153, XC-129); development runs it from `deploy/fixtures/nats`
(release `nats`, Service `rask-nats`). It runs in operator mode, and each connection may publish and subscribe only what
its user's row of `nats.auth.users` (values.yaml) grants. There is one user per connection a service opens: `catalog` publishes and takes its deliveries on a
connection of its own as that user (`lakehouse.events.bus`), whose
replies arrive under `_INBOX_<user>`, a prefix the table grants to that user alone; `maintenance-worker` works the queue
and pulls the write-event lane the same way, and publishes its own tasks and schedules but no event: maintenance's events
are rows the catalog's relay publishes (ADR 0230 §9). A service that pulls binds to the durable consumer the stream Job
declares for it, and no service may create, edit or delete one. Beside them are `admin` (the stream Job) and `monitor` (nats-box,
read-only: stream and consumer state, no messages). A grant only a flag's call site uses sits under `nats.auth.flagged`
and is issued only while that flag is on.

**A session user holds no credential.** A row with a ServiceAccount is a session user: the lakehouse's own rows take
theirs from the chart (`catalog` -> `<release>-sa-catalog`,
`maintenance-worker` -> `<release>-sa-maintenance`, `admin` -> `<release>-sa-jobs`), and a row supplied by values names
its own with `serviceAccount` (a ServiceAccount of the release's namespace, never one the lakehouse renders or
`default`). Its pod projects the ServiceAccount token for the audience `nats.auth.audience` (default `rask-bus`, 600 s,
at `/var/run/secrets/rask/identity/<audience>/token`, `lance.busIdentity`) and presents it as the connection's token,
under the user's name, over TLS. The bus hands the connection to its signer, which checks the token with a TokenReview
for that audience and answers with a session as that user that ends within `nats.auth.sessionSeconds` (default 300,
at least 60 and below 600), signed by that user's scoped signing key; the bus enforces the key's scope, which is the
user's row. The client asks for a new session shortly before the old one ends, on the same connection (`lakehouse.events.bus`;
the maintenance worker's queue does the same in `maintenance.services.queue`). No `nats-user-<user>` secret exists for a
session user: none is minted, read, mounted or attested. The pod is given `RASK_BUS_URL`, `RASK_BUS_USER`,
`RASK_BUS_TOKEN_FILE`, `RASK_BUS_SESSION_SECONDS` and, with `nats.ca.configMap`, `RASK_BUS_CA_FILE` (`lance.busEnv`).
The stream Job runs `nats` with `NATS_TOKEN` read from the projected token file on every call and
`--connection-name admin`.

**While the signer is away**, a session works on until it ends, and no pod can open or renew one. The pods connect by
themselves within seconds of the signer's return, and what the catalog had to announce meanwhile waits as rows it owes the
bus. **To replace the key a user's sessions are signed with**, add the new scoped key, have the signer use it, and remove
the old one `sessionSeconds` later: removing a key ends every session it signed. **To cut one service off at once**, remove
its scoped key; every new connection as that user is then refused too.

**The signer's table.** The chart renders every session user's ServiceAccount, publish and subscribe lists, with the
audience and `sessionSeconds`, as ConfigMap `<release>-nats-permissions` (key `permissions.json`,
`templates/nats-permissions.yaml`) in every mode. The signer picks the user whose ServiceAccount equals the token's and
whose name equals the connection's name, and refuses a connection whose name matches none.

**A static user is a row with no ServiceAccount** (`monitor`, `object-store`, a client's row without `serviceAccount`):
its credential is `nats-user-<user>` in the store (fields `jwt`, `seed`), read by a development fixture (nats-box's
`monitor` and the object store's `object-store` creds are files written by ExternalSecrets) or by a client under its own
store login (`openbao.externalReaders`). No lakehouse pod is one.

**TLS is required on a real deployment.** Each pod's token crosses in `CONNECT`, so a render on a real deployment
refuses a `nats.url` whose scheme is not `tls://` (`templates/prod-credentials.yaml`). `nats.ca.configMap` (key
`nats.ca.key`, default `ca.crt`) names a ConfigMap of the release's namespace holding the CA the bus's certificate
chains to; it is mounted read-only into every session user's pod. Empty means the system trust store. A running pod
takes a new CA from the ConfigMap by itself, once its connection has failed against it: the maintenance worker at its next
attempt, the catalog when its client has used up its attempts and it opens another. The CA before stays trusted in the
worker until its process ends and in the catalog for as long as its client lives, session renewals included, so restart
both after withdrawing a CA.

**A `tls://` server takes the TLS handshake before its greeting** (nats-server `tls { handshake_first: true }`, or
`auto` to serve clients of both kinds; the NATS fixture sets `auto`). Every client of the release opens with the
handshake (`lakehouse.events.bus`, the maintenance worker's queue, the stream Job's `--tlsfirst`), because the greeting
crosses unencrypted, where anyone on the path can write it. Against a server that greets first the handshake fails and no
token is sent (`packages/lakehouse/tests/test_a_process_publishes_to_the_bus_as_itself.py`, on nats-py 2.17.0): the pods
stay unconnected, and the catalog says `bus_not_connected`.

**Production (owner ruling R1): the platform runs NATS, its TLS, its signer and its store; rask owns no trust root.**
Name the bus in `nats.url` (`tls://`), its CA in `nats.ca`, and have the signer read ConfigMap
`<release>-nats-permissions`: for every session user it admits a token of that ServiceAccount for the audience, only
under that user's name, with a session of at most `sessionSeconds` signed by a signing key scoped to the user's row; a
changed row changes that key's scope. Create `nats-user-<user>` for each static user the table lists, signed by the bus's
operator. Then `--set nats.auth.provisioned=true`. Until then a render naming the platform's store
(openbao.enabled=false) fails and names every session user and static user it needs. The server's own config, operator
and route credential are the platform's.

**The dev OpenBao mints the fixture bus's trust root.** It writes `nats-server` (operator, system account,
`resolver_preload`, the `default_sentinel`), `nats-route` and `nats-callout`, which the fixture's ExternalSecrets read into
the server's config and the stand-in signer through rask's SecretStore. The trust root `nats-root` holds the operator, the
SYS, APP and AUTH accounts and their keys. In APP the seed converges one scoped signing key per session user (role: the
user's name; scope: its row), re-scoping the same key when a row changes and removing the key of a user that is no
session user, which closes that user's sessions. In AUTH it keeps the signer's user `callout`, a bearer `sentinel` denied
every subject (the server's `default_sentinel`, so a pod presents no NATS JWT), one signing key for the signer's answers,
and the callout naming `callout` and APP. It issues each static user's JWT and seed as `nats-user-<user>`, keeping a
user's key and credential while its grants match (issuing a changed grant under the same key and revoking the old
credential, and a new pair for a user whose stored seed is unreadable), revokes every static user rask stops issuing, and
writes the bundle before its readiness key. A replacement with no outgoing pod mints a new root: a server in operator
mode then refuses every client until the NATS pods restart onto the new `nats-server`, and that restart starts an empty
JetStream. After any non-surge OpenBao replacement, restart the NATS pods (the signer reads its keys from `nats-callout`
through its own ExternalSecret) and rerun the stream Job; each service's own connection opens again by itself.

**The dev estate runs the bus like a platform's.** `make k3s-up` installs the NATS fixture with `nats.auth.server=true`
(`k3s-fixtures` in the Makefile): operator mode, TLS on the client port from a CA and certificate the fixture makes once
and keeps (Secret `rask-nats-tls`; the CA alone in ConfigMap `rask-nats-ca`, which `deploy/values-local.yaml` names in
`nats.ca.configMap` beside `nats.url: tls://rask-nats:4222`), and the stand-in signer `rask-nats-signer`
(`deploy/fixtures/nats/callout`, two replicas, bound to `system:auth-delegator` for the TokenReview). The development
object store publishes its events over the same CA (`events.busCa`, `deploy/fixtures/rustfs`) as the static user
`object-store`. The stand-in logs one line per decision (user, ServiceAccount, granted or the reason it refused) and never
a token. On an empty cluster the fixture's servers and signer start once rask's release has seeded the dev store, so its
install does not wait for them (`WAIT=false`) and `make k3s-up` waits for them at its end.

**Switching operator mode on (or after a trust-root change)** takes the bus down for a few minutes, because a reload
cannot change the operator or the system account and a pod restarted alone into operator mode cannot join the others:
quiesce (`catalog_events_owed_owed` at 0); `kubectl scale statefulset/rask-nats --replicas=0` and wait until no NATS pod exists; run
`make k3s-up`, whose `k3s-fixtures` installs the fixture with `nats.auth.server=true` and restores the three replicas
together (each waits for ESO's `rask-nats-auth`) and whose stream Job runs as `admin` and recreates the streams and
their durable consumers empty; each service's own connection opens again by itself, and its consumer is pulled again once
the stream Job has declared it. ON AN ESTATE WHOSE STORE HOLDS NO SIGNER YET (the first switch), the fixture's servers
and signer wait for secrets that rask's own seed mints, so the order is: scale the bus to 0; install the fixture in
operator mode without waiting on it (`scripts/fixtures.sh nats -- --set nats.auth.server=true`, which makes the CA and
the TLS Secret at once and leaves the pods waiting for `rask-nats-auth`); upgrade rask, whose seed mints AUTH, the
sentinel, the signer's user and each session user's key in place; then have ESO read them
(`kubectl annotate externalsecret rask-nats-auth rask-nats-signer rask-nats-signer-keys force-sync=$(date +%s) --overwrite`),
after which the three servers and the signer start and the stream Job declares the streams.
Measured on the dev estate, 2026-11-15, helm revisions 13 and 14: the bus was away 23 minutes, most of it a signer that
could not read its own credential (497acf5d1); no service pod restarted, and each connected within a minute of the
signer's first answer. Operator mode stays on only while git declares it: `scripts/fixtures.sh nats` run by hand
installs with `--reset-values`, so a `--set` given on one command line is dropped by the next install, which turns
operator mode off and restarts the bus into an empty JetStream as above.

**A reload of the bus's config ends every session, and each is opened again at once.** When the server's config
changes (a changed row re-scopes a key, so the APP account's JWT in `resolver_preload` changes and the reloader signals
the servers), the server asks its signer about each open connection again, without the token that connection presented;
the signer refuses (`no token presented`) and the server closes the connection. A service opens a new one in-process the
same second (`bus_connection_ended`, then `bus_connected`); a maintenance worker ends its process and starts again (ADR
0198). Measured on the dev estate, 2026-11-15 10:30:59 and 10:31:06 UTC, nats-server 2.15.2: every session user refused
once per reload and connected again inside the second. ESO refreshes the fixture's Secrets every minute (`rask.refreshInterval` in
`deploy/fixtures/nats/chart/values.yaml`), so a changed row reaches the bus and the signer within about two minutes, or
at once with the `force-sync` annotation above.

**Revoking a service** is a change of the table: remove its row, or its `serviceAccount`, and the signer's key for it goes
at the next reconcile (the dev seed removes the key of a user that is no session user), which closes every session that
key signed; a new connect is refused. A deleted pod's token fails its TokenReview, so its next connect is refused, and a
session it holds ends within `sessionSeconds`.

**A consumer removal** (a consumer whose start sequence or `max_waiting` changed, which the bus refuses to edit in place:
RESILIENCE.md gap 5) needs `admin`, because nats-box runs as `monitor`.
Ask the bus for a session as `admin` the way the stream Job does, with a token for its ServiceAccount, without printing
it:

```
kubectl get configmap rask-nats-ca -o jsonpath='{.data.ca\.crt}' | kubectl exec -i deploy/rask-nats-box -- sh -c 'umask 077; cat > /tmp/ca.crt'
kubectl create token <release>-sa-jobs --audience rask-bus --duration 10m \
  | kubectl exec -i deploy/rask-nats-box -- sh -c 'NATS_TOKEN=$(cat) nats --no-context --server tls://rask-nats:4222 --connection-name admin --tlsfirst --tlsca /tmp/ca.crt consumer rm <STREAM> <consumer> -f'
kubectl exec deploy/rask-nats-box -- rm -f /tmp/ca.crt
```

**Reading it back.** On each node's monitoring port, `/connz?auth=true` lists every client connection with an
authorized user and none anonymous; `/connz?state=closed&auth=true` keeps short-lived ones; each connection's `name` is
its bus user. The signer's log (`kubectl logs deploy/rask-nats-signer`) names each decision: the user, its ServiceAccount
and granted, or the reason it refused. A connection with no token, or whose name matches no session user of the token's
ServiceAccount, is refused and leaves the stream's last sequence unchanged; a publish on a subject outside the user's row
is refused ("Permissions Violation") and the connection is kept.

**Residuals, named.** `admin`, `monitor` and the development object store receive their replies on the shared
`_INBOX.>`, so within the account each of the three could read the replies to another (answers about streams and
consumers, never a service's, which arrive under an inbox of its own). A publisher's read-back grant
(`$JS.API.STREAM.MSG.GET.<stream>`, with which it checks the stored copy a duplicate acknowledgement names) reads any
message of the stream it publishes into, since the bus scopes that call by stream and no finer. No service's user may
create a consumer (each catalog replica reads CATALOG_CONTROL by sequence instead): the bus holds a consumer's deliver
subject to no grant of its creator, so a create grant would let its holder have the bus copy a stream's messages onto a
subject it may not publish. Measured on nats-server 2.15.2, 2026-11-14: under a create grant on CATALOG_CONTROL, a
consumer delivering to `store.events` was created, and STORE_EVENTS kept its delivery. Port 8222 is
unauthenticated by design.

## 8 · Credentials: generated for the dev store, provisioned for a real one (XC-004)

No credential is a chart value (`templates/prod-credentials.yaml` refuses one by name), so none is in
`helm get values`, the manifest, a hook or a Job spec. The one exemption (owner, 2026-10-06) is the bundled dev Dex's
configuration (XC-025); the dev OpenBao's administrator token is generated in-cluster and mounted into its seed alone
(XC-165). A real-deployment render refuses both the bundled Dex and the dev OpenBao.

- **Dev (the openbao fixture).** Each generated credential is a Secret of its own, `<release>-dev-credential-<key>`
  for `object-store-secret-key`, `postgres-password` and the catalog database's issuer, `database-issuer-password`
  (`lance.devCredentials`, § 9). On a fresh install ESO's
  Password generator creates each once (`refreshPolicy: CreatedOnce`, `helm.sh/resource-policy: keep`), so a credential
  the chart adds later is generated on the next reconcile and the others never again. The OpenBao
  pod mounts them as one directory, and its seed writes the root to `secret/object-store-root` and each other generated field to its own
  secret (`postgres`, `database-issuer`) as `@file`, and the issuer's into its database engine's connection. No database
  role but the issuer has a password: each consumer's credential is issued by the store's engine (§ 9). No workload's object-store identity is a secret: each signs with
  sessions its own ServiceAccount token is exchanged for (ADR 0197). The Secret outlives an
  OpenBao replacement, so the development Postgres and the object store, which keep what they were initialised with, see
  the same values after a re-seed. The seed re-reads the mounted Secret every 5 s and re-seeds when it changes,
  so a rotation never needs the OpenBao pod replaced. The lakehouse uses no third-party credential; one a client
  uses (a model-download token, say) is that client's release's to provide (ADR 0189).
- **An estate whose stores already exist keeps its credentials.** If the development Postgres's or the object store's StatefulSet exists
  and the credential it holds (`postgres-password`, `object-store-secret-key`) has no Secret, the render refuses
  (`lookup`, so only against a cluster): generating beside live data would lock every consumer out of it. Create that
  credential's Secret, `<release>-dev-credential-<key>` with the one key `<key>`, from the value the estate holds first;
  a Secret that exists without an owner is operator-held and the chart generates nothing beside it.
- **Real deployment.** The platform's store holds every field docs/architecture/deployment.md lists, provisioned
  by its operator; the chart generates nothing.
- **Never delete the OpenBao pod to make it re-seed.** A replacement with no outgoing pod re-mints every signing
  pair (§ 6) and the NATS root (§ 7, an empty JetStream). The seed's loop is the re-seed path; a rollout restart
  (`kubectl rollout restart deploy/rask-openbao`, a surge) is the only safe replacement.
- **Rotating,** one class at a time, so a server learns a value only after the store and every ExternalSecret
  hold it and its consumers restart right after:
  1. Change the key of the credential's Secret, `<release>-dev-credential-<key>` (a real deployment: the field in the store), with a value
     generated in the cluster; wait for the seed's "the mounted credentials changed; seeding again".
  2. Force-sync each ExternalSecret that reads the changed credential (`kubectl get externalsecret` lists them)
     with the `force-sync`
     annotation, and wait for Ready. Their refresh is otherwise `externalSecrets.refreshInterval`, and a pod
     restarted before it takes the old value.
  3. Tell the server, when one holds the credential: `ALTER ROLE` inside the development Postgres (`rask-postgres`) from stdin for
     `postgres-password`;
     restart `rask-rustfs` for `object-store-secret-key`. RustFS signs every STS session token with the root secret, so
     rotating root invalidates every outstanding session at once: every workload's own and every vended one. Clients
     re-vend, and a long write in flight fails.
  4. Restart the consumers at once: OpenFGA reads its mounted config file at start, so nothing rolls on its own. Postgres: OpenFGA (its migrate Job reads it at its next run).
     The root: the catalog and maintenance, whose store sessions the old root signed and which exchange a new
     one at boot rather than at half a session's life.
  5. Read it back by refusal: one `ListBuckets` signed with the old root answers 403 `SignatureDoesNotMatch`, and the
     Postgres role refuses the old password over the pod's own IP (`password authentication failed`). The image trusts
     loopback, so a login from 127.0.0.1 succeeds with any password and proves nothing. Measured 2026-11-07, rotating
     the three values XC-164's read-back exposed.
- **No workload's store identity needs rotation (ADR 0170, ADR 0197).** None holds a key pair: the catalog
  and maintenance project a token for `objectStore.identity.audience`, which the kubelet replaces
  before it expires, and exchange it through STS `AssumeRoleWithWebIdentity` for a session. A service holds an hour's
  session and exchanges again once half of it is used. A service whose session
  cannot be renewed logs `store_session_renewal_failed`, then `store_session_expired` once the session runs out, and
  answers 503 (code 17) until an exchange succeeds. What the store grants each is the canned policy named by its
  ServiceAccount's subject, `system:serviceaccount:<namespace>:<release>-sa-<component>`, as
  `<release>-object-store-identities` declares it: the provisioning hook writes it on the dev store, and a platform
  store's owner provisions it.

## 9 · The catalog's database: what the platform's DBA creates, and what a pod says about it (ADR 0230)

The catalog keeps its governance records in a Postgres database of its own on the platform's server, beside OpenFGA's
database when the chart runs OpenFGA, each with roles of its own. The records move into it kind by kind
([ADR 0230](adr/0230-the-catalogs-governance-records-live-in-postgres.md)): the principals the estate admin offboarded,
the projects' roles, the tables' data contracts, the maintenance policies, the projects, the warehouses and the grants
git declares are its tables (`rask.principals`, `rask.roles`, `rask.contracts`, `rask.maintenance_policies`,
`rask.projects`, `rask.warehouses`, `rask.declared_grants`), and so is every control event the catalog owes the bus,
written with the change it announces and kept until the bus takes it (`rask.events_owed`). The chart creates no database, no role and no grant on a server: the release
applies the schema, and the platform's DBA creates the database and its roles once. In development the `postgres`
fixture's provisioning Job (`rask-postgres-provision-r<n>`) runs the same statements on every install of the fixture,
from `deploy/fixtures/postgres/chart/files/provision.sql`, which a DBA can run as it is (`psql -v migrator=... -v
catalog=... -v maintenance=... -v issuer=... -v ender=... -v database=... -v issuer_password_file=<the issuer's password
file> -f provision.sql`).

**The server is the newest Postgres major, 19** ([[XC-243]]): the development fixture runs `postgres:19.0`, the newest
release postgresql.org lists (19.0, 2026-11-19), and every offline suite run and lane runs the catalog on that server
(`.dagger/postgres.go`, `.dagger/catalog_database.go`, `.dagger/governed.go`). An older major is untested. Postgres 16 is
the hard floor, read from the statements below: the issuer's `GRANT ... WITH ADMIN TRUE, INHERIT FALSE, SET FALSE` (the
`INHERIT` and `SET` options of a grant), `createrole_self_grant`, and the rule that a `CREATEROLE` role grants, revokes
and drops only roles it holds `ADMIN` on all arrived in 16; before 16 the grant is refused as a syntax error, and a
`CREATEROLE` role could grant itself membership in any role but a superuser, so the issuer would not be bounded to the
three base roles.

**Every session is a credential the store issues** ([ADR 0230](adr/0230-the-catalogs-governance-records-live-in-postgres.md)
§8, [[LH-614]]). Nobody logs in as the three base roles: they hold the grants, and each consumer connects with a login role
of its own that the store's database secrets engine creates as a member of one of them, with a password and a `VALID UNTIL`
of its own, and drops at its lease's end (`postgres.catalog.credentials.ttlSeconds`, an hour). The engine logs in as the
issuer, the one role with a password, which only the store holds.

**The database, its three base roles and the issuer**, as the server's superuser, with the chart's default names
(`postgres.catalog.database`, `postgres.catalog.roles`) and the issuer's password the one the store's engine holds:

```sql
CREATE ROLE rask_migrator    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
CREATE ROLE rask_catalog     NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
CREATE ROLE rask_maintenance NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
CREATE ROLE rask_issuer      LOGIN NOSUPERUSER NOCREATEDB CREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '<the engine connection's password>';
GRANT rask_migrator, rask_catalog, rask_maintenance TO rask_issuer WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;
CREATE ROLE rask_session_ender NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
GRANT pg_signal_backend TO rask_session_ender;
CREATE DATABASE catalog OWNER rask_migrator;  -- any collation: every key column of the schema compares by code point (revision 0006, and each key a later revision makes)
REVOKE ALL ON DATABASE catalog FROM PUBLIC;
GRANT CONNECT ON DATABASE catalog TO rask_catalog, rask_maintenance, rask_issuer;
-- for each other database on the server, unless a role of another tenant relies on PUBLIC's CONNECT there:
REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
-- connected to the catalog's database (\connect catalog):
CREATE SCHEMA rask_revocation AUTHORIZATION rask_session_ender;
REVOKE ALL ON SCHEMA rask_revocation FROM PUBLIC;
GRANT USAGE ON SCHEMA rask_revocation TO rask_issuer;
-- then rask_revocation.end_sessions_of_dropped_roles(), exactly as provision.sql defines it: owned by
-- rask_session_ender, SECURITY DEFINER with search_path pinned, EXECUTE revoked from PUBLIC and granted to rask_issuer.
```

The issuer may grant the base roles (`ADMIN`) but neither acts as one (`SET FALSE`) nor holds what one may do (`INHERIT
FALSE`), and it is a member of no role it creates (leave `createrole_self_grant` unset for it), so its own login is
refused schema `rask`. The issuer holds no right to signal a session. At every revocation and every issue the engine drops
the credential's role (at a revocation) and then calls `rask_revocation.end_sessions_of_dropped_roles()`, the one function
the issuer may call: owned by `rask_session_ender`, a role nobody logs in as and the one holder of `pg_signal_backend`, it
ends the sessions on the catalog's database whose login role no longer exists and takes no argument, so the issuer names
no session it ends and reaches no other tenant's. The engine runs each statement set in one transaction, and a drop
refuses no login until it commits (Postgres takes no lock on a role at login), so a session that logs in while its
credential is being revoked outlives that revocation, acting as its base role, until the next issue or revocation of
any consumer ends it: at most `postgres.catalog.credentials.refreshSeconds` later, and at once in the early revocation
below, which issues straight after. The `ADMIN` it needs to issue credentials is the one strong right it holds: it could make itself a
login in a base role, which is why its password is the store's alone (rotate it into the store, below). The `REVOKE
CONNECT ... FROM PUBLIC` keeps a credential inside the catalog's database: PUBLIC holds `CONNECT` on every database by
default, and an issued role reached `postgres` through it in the same measurement. On a server whose other databases
other tenants' roles reach through PUBLIC, grant those roles `CONNECT` by name before revoking it from PUBLIC.

That is all the DBA grants. The migrator owns the database, creates schema `rask` and owns every object in it; every
other grant is made by the revision that creates the table, so least privilege is reviewed in git with the table
(`services/catalog/src/catalog/migrations/versions/`). The catalog's role writes the governance records, the provenance and
the events owed; maintenance's reads what it judges a table by, writes its own rows (its due list, its cadence stamps, each
pass's outcome) and the holds both services take, deletes the records of a commit's files once it has checked them, and owes
the bus its events in the same table as the catalog. `\dp rask.*`
on the server lists what stands.

A door that announces a change made in OpenFGA or the object store writes its events
`intended` before the change and marks them owed after it; the relay judges what a door that stopped left once the
lease has passed (`catalog_events_owed_oldest_intended_age_seconds`, alert `CatalogEventsIntendedPastLease`). A refused row an operator will not send again is ended at
`DELETE /management/v1/events-owed/{event_id}` (the estate's `can_replay_parked_events`) or with Remove on the
console's Events page, which takes it off the refused list and clears `CatalogEventsRefused`. A write's announcement is a
row the catalog owes the bus too, written right after its Lance commit. Neither may create or alter anything. Size the server's connection
limit for `postgres.catalog.pool.size` connections a catalog replica (6), `postgres.catalog.pool.rowsSize` a rows replica
(5; eight clients inserting and eight creating tables at once took no longer than on 8 connections, since a write holds one
for moments) and `postgres.catalog.pool.maintenanceSize` (one) a
maintenance replica, a readiness login of each pod beside them, one for each catalog timer whose tick a replica runs
(nine at most, each held while its tick runs: the timer's session lock, `<application name>-lock` in
`pg_stat_activity`), and one for each running migration Job. A pooler in front of the server must give the catalog
session connections: a transaction-mode pool hands a session's later statements to another backend, which drops the
timers' locks.

**The store's database engine** (the store operator's, once). Enable the database secrets engine at
`postgres.catalog.credentials.mount` (default `database`), write its connection to the catalog's database as the issuer,
and write each engine role the release renders, from the ConfigMap `<release>-secret-store-identities`:

```sh
bao secrets enable -path=database database
bao write database/config/<release>-catalog plugin_name=postgresql-database-plugin \
  connection_url='postgresql://{{username}}:{{password}}@<postgres.externalHost>:5432/catalog?sslmode=verify-full' \
  username=rask_issuer password=@<the issuer's password file> \
  allowed_roles=<release>-catalog,<release>-migrator,<release>-maintenance password_authentication=scram-sha-256
bao write database/roles/<release>-catalog @database-role-<release>-catalog.json      # and -migrator, -maintenance
bao write -f database/rotate-root/<release>-catalog                                    # then only the store knows the issuer's password
```

The last line replaces the issuer's password with one only the store holds. Run the provisioning statements again after
it without the issuer's `PASSWORD`, or rotate again, since setting the old one breaks every issue. The development store
does not rotate: it is re-seeded from the generated `database-issuer-password` at every start, and the fixture's Job sets
the issuer's password from the same credential. It also keeps its leases in memory, so a replaced development store
forgets them and never revokes the roles they issued: those stay in Postgres, and none logs in past its `VALID UNTIL`.

Each `database-role-<engine role>.json` holds the engine's creation and revocation statements (the chart's
`files/database-credential.json`, its base role filled in), `db_name` (the connection), and `default_ttl` and `max_ttl`
(`postgres.catalog.credentials.ttlSeconds` for the catalog's and maintenance's, the migration Job's deadline, 1800 s, for
the migrator's). The same ConfigMap holds each identity's store role and policy
(`role-*.json`, `policy-*.json`), the database credentials' among them: `<release>-database-catalog` (bound to
`<release>-sa-catalog`) reads `database/creds/<release>-catalog`, and `<release>-database-migrator` (bound to
`<release>-sa-catalog-migrate`) reads `database/creds/<release>-migrator`, and `<release>-database-maintenance` (bound to
`<release>-sa-maintenance`) reads `database/creds/<release>-maintenance`, each nothing else but its token's question about
itself; the migrator's token may also end itself (`update` on `auth/token/revoke-self`). Each of their tokens lives as
long as the credential it reads (`postgres.catalog.credentials.ttlSeconds`; the migrator's, the Job's deadline): the
store revokes a lease when the token that read it expires, so a token shorter than the credential would end it early
(measured live 2026-11-28 at 900 s against a 3600 s credential).

**How a credential reaches a pod.** ESO's `VaultDynamicSecret` generators `<release>-database-catalog` and
`<release>-database-maintenance` log in to the store AS the consumer (Kubernetes auth with a token for that consumer's own
ServiceAccount and `openbao.identity.audience`) and read its `creds` path, and the ExternalSecrets of the same names write
the answer's `username` and `password` into Secrets the catalog's pods and maintenance's mount as files at
`/var/run/secrets/rask/database`, never as environment. The migration Job logs in as `<release>-sa-catalog-migrate`, is
issued a credential that lives the Job's deadline, holds it in memory, and revokes its own login when it ends. No
migrator credential exists between releases and none is in a Secret. A run stopped by SIGTERM (the Job's deadline, an
eviction, a drain) revokes it as a failed run does; only one killed outright (SIGKILL, a lost node) leaves its credential
to live out its lease, at most the deadline after its issue, when the engine drops it. The Job asks again, for about two
minutes, while the store refuses its login's end: a release that changes the migrator's store identity can run its
migration before the store applies it (the development store applied it about 90 s after the release, measured at helm
rev 157). A store that never grants the end leaves each credential to live out its lease, and the Job's log says
`secret_store_login_not_ended`: grant `update` on `auth/token/revoke-self` in its policy. ESO issues a new credential every
`postgres.catalog.credentials.refreshSeconds` (900 s) and never renews or revokes one: each lives its lease out. ESO
v2.10.0 can issue two credentials at one refresh: its own write of the Secret queues a second reconcile, which can read a
stale `refreshTime` and call the generator again in the same second (reported upstream as external-secrets#7373). The first of the two is never delivered, so nothing
logs in with it, and it lives its lease out: at the chart's defaults a consumer holds up to eight live credentials where
four are expected, more for a lease after a refresh off the schedule (a change to its ExternalSecret, a force-sync), and
the engine drops each role when its lease ends (measured 2026-11-29 on revision 161: the catalog held four same-second
pairs and the one its release's changed ExternalSecret issued, nine). ESO stamps each credential with the time it
issued it (the file `issued_at`, the ExternalSecret's template), and each pool exports that time
(`database.credential.issued`) beside the refresh git declares (`database.credential.refresh`, given to the pod as
`RASK_DATABASE_CREDENTIALS_REFRESH_SECONDS`). `DatabaseCredentialNotRenewed` pages when the oldest replica's credential
is older than two refreshes for 5 minutes, about twenty-five minutes before its lease ends at the chart's defaults, and
`DatabaseCredentialUndated` warns when a pool exports no stamp at all. The stamp travels with the credential, so a pod
started during a stall reports the age the credential really has. The
kubelet updates the mounted files, and a catalog pod reads both from one snapshot of the mount at every new connection
and replaces a pooled connection after `postgres.catalog.pool.recycleSeconds` (900 s), so each connection is used inside
its credential's life with no restart; the render refuses `recycleSeconds + refreshSeconds + 120 +
catalog.requestDeadlineSeconds >= ttlSeconds`. Every connection acts as its base role
(`-c role=`, `RASK_DATABASE_ROLE`), so what the migrator creates belongs to `rask_migrator` and a dropped credential owns
nothing. Every connection requires SCRAM (`require_auth=scram-sha-256`): the server must authenticate the issued roles with
`scram-sha-256`, as the engine's `password_authentication=scram-sha-256` stores their verifiers, and the client refuses a
server that asks for the password in clear or admits a login with none. Every pod dials the platform's Postgres over TLS
it verifies (`sslmode=verify-full`, `RASK_DATABASE_SSLMODE`): the server must present a certificate valid for
`postgres.externalHost`, signed by a root in the image's trust store or by the CA the ConfigMap `postgres.tls.ca.configMap`
holds (key `postgres.tls.ca.key`), which each pod that dials it mounts (`RASK_DATABASE_SSLROOTCERT`); a server that
offers no TLS, or one whose certificate that root does not sign for the host, is refused before any credential is shown.
The image's trust store is its own `ca-certificates` bundle (`SSL_CERT_FILE`), which the OpenSSL psycopg-binary bundles
reads for `system`. An object store under a private CA replaces it in the catalog and worker containers with the bundle the
ConfigMap `objectStore.ca.configMap` holds, so that bundle carries the public roots beside the store's CA. The chart's own OpenFGA dials its store on the same server `verify-full` against its image's trust
store, and so does the development store's database engine; a private CA needs the platform's OpenFGA and secret store,
since those two cannot mount it, and the render refuses it beside them. The development fixture serves no TLS inside the
namespace and is dialled `disable` by every one of them (ADR 0220); a real deployment refuses it. Every session of the catalog's and maintenance's pools also carries `idle_in_transaction_session_timeout`
(`postgres.catalog.pool.idleInTransactionTimeoutSeconds`, 300 s): a process that stops driving an open transaction loses
its session, and the row and advisory locks it held, within that bound, and its write answers 503 with nothing applied.
They carry `statement_timeout` too (`postgres.catalog.pool.statementTimeoutSeconds`, 30 s): the server cancels a statement
nothing waits for any more (a request answered at its deadline leaves its statement running), and its door answers 503.
The migration Job's statements are bounded by its deadline instead, and each revision's change waits at most 10 s for a
lock another session holds, so a live table's first `ALTER` cannot queue behind a
long transaction and hold that table's readers behind it. Every connection keeps TCP alive (a first probe after 30 s
idle, three 10 s apart, and sent data unacknowledged for 60 s), so a server lost with no reset frees its pool slot in
about a minute, not the node's two hours. **Connect them to Postgres directly or through a pooler in session mode**: each
connection carries its base role, time zone and timeouts as startup options (`-c role=...`), which a transaction-mode
pooler drops, and psycopg prepares a statement on its connection after its fifth run, which a transaction-mode pooler
breaks (`prepared statement "..." does not exist`). To end a credential early, revoke its lease (`bao lease revoke -prefix database/creds/<release>-catalog`): its role
is dropped, its sessions end, and the catalog answers 503 until ESO writes the next one (its `force-sync` annotation
issues one at once, which also ends a session that logged in during the revocation).

**The migration Job**, `<release>-catalog-migrate-<revision>` (component `catalog-migrate`), runs with every release
(an Argo CD `Sync` hook under Argo CD) as the migrator: `python -m catalog.schema migrate`. It applies every pending
revision in one transaction behind an advisory lock, so two runs at once apply each revision once and a failed run
leaves the schema where it was. It logs in to the store before it migrates, asking again while the store has not yet
written its role, and the store issues it no credential while its engine cannot reach the server as the issuer (in
development, until the fixture's provisioning Job has run): that run fails and the Job runs it again within its
deadline. It retries a server that refuses its connection for 600 s. Its log ends in one line:

- `the catalog's database schema is at revision <n>`, the image's newest: done; a run that found the schema there applied nothing.
- `the catalog's database schema is at revision <r>` where `<r>` is newer than the image: a newer release migrated this
  database and its floor is at or below this image's head (a rollback's Job), so the Job applied nothing.
- the "does not know" refusal below: a newer release migrated this database past what this image is right for, and the
  Job applied nothing.
- `the migration was issued no database credential: ...`: the store did not admit the Job's login (its role
  `<release>-database-migrator`, bound to `<release>-sa-catalog-migrate` for `openbao.identity.audience`, or the network
  path `openbao.egress`), or its engine issued nothing (its connection as the issuer, or the engine role
  `<release>-migrator`).
- `stopped (SIGTERM) before it finished: what it had not committed was rolled back`: the Job's deadline, an eviction or
  a drain stopped the run; it applied no revision it had not committed (it commits them all in one transaction) and its
  store login was ended.
- `the catalog's database refused: canceling statement due to lock timeout ...`: another session held what a revision
  changes past the migration's 10 s bound; nothing was applied, and the Job runs the migration again.
- a connection error (`password authentication failed for user "v-..."`, `connection refused`): the issuer, the store's
  engine connection or roles, or the network path (`postgres.egress`) is not in place.

There are no down migrations. **A rollback** is a git revert of the release's image to an image whose head is at or
above the schema's floor (`SELECT serves_from FROM rask.schema_floor`): its Job applies nothing and its pods start
against the newer schema. An image below the floor, or one built before revision `0033` (which has no floor code and
refuses every schema ahead of it), refuses to start, as below, until a release at least as new as the floor is applied.

**The previous release's pods serve against the new schema until they are replaced.** The Job and the Deployments are
applied together, a new pod waits in its init step for the schema, and the replicas already running keep serving
(`maxUnavailable: 0`) against the schema the Job applied, since a running pod checks its revision only when it started.
The upgrade that first brings the rows pods is the exception: until one of them is Ready, the row doors answer 503 with
`Retry-After: 5`, and on a cluster that cannot place them they stay so (`CatalogRowsPodsNotAnswering`).
Every revision therefore follows the expand/contract rule of
[ADR 0230](adr/0230-the-catalogs-governance-records-live-in-postgres.md) § 11: the previous image stays correct for its
reads and writes until its pods are gone, and what it stopped needing is removed one release later. A revision that
breaks the rule shows during the roll as refused writes or 500s from the replicas not yet replaced, not as a failed Job;
a revision two images cannot share says so in its docstring and is deployed inside a read-only window (`readOnlyWindow:
true`). Revisions `0039` and `0040` are the two, and every published release that has a schema is at `0040` or later;
the schema-compatibility lane (`make schema-compat`) runs the previous release's image against the new schema. It fails a
revision that breaks what the previous release's lifecycle e2e module drives (namespace and table create, insert, read,
update, tag and drop, with authentication off); its restart has only taken the refusal branch (the pinned image
predates the floor), and its wall time is 47 to 92 s on warm caches (cold unmeasured). The upgrade lane
(`make upgrade-from-previous`) upgrades a whole release the way this section describes: the pinned commit's chart,
fixtures and image installed on an empty k3s with authentication on, an estate made through its doors (tables with
versions and a tag, tables in the trash, a role with an assignee, direct grants, a label, a contract, commits naming
their run and inputs), then `helm upgrade --reset-values --wait --wait-for-jobs` to this tree with the maintenance
worker's rollout paused before it and the catalog's paused at its first new pod. So after the migration Job a
previous-release catalog pod and a new one serve side by side while only the previous maintenance image runs. Each
catalog pod reads everything the estate holds and writes (an insert, a grant, a commit naming its run and input; the new
pod an undrop and a drop), and the other reads each write, grants compared holder by holder and the commit's provenance
and upstream link; a previous maintenance pod's audit on the new schema is kept; and every held pod's log since the Job
must hold no error and no report of a record left unwritten, since an old pod's commit answers 2xx when its event row
or provenance was refused. After the rollout a new pod reads it all again and undrops a trashed table, and neither the
kept audit nor this tree's may report drift the audit after the seed did not. It does not see a value a new pod holds
only inside its own door (as `0032`'s `judge`), one a door the step does not drive writes, or a row only the converge or
a timer writes. Measured 2026-12-12 on aarch64 with warm caches: 10 m 4 s, 6 m 42 s of it the previous release's install. Both lanes are CI legs; the upgrade
lane's took 8 to 14 minutes on the x86_64 runner (11 green runs, 2026-12-21 and 22). Since rows reach `main` without waiting for CI,
they report a break after the push. A previous-release pod that
restarts during the roll starts when its image carries revision `0033` or later and the schema's floor is at or below
its head, which it is unless a revision of the release contracted (raised the floor past it).

**What a catalog or maintenance pod prints when it will not start.** Its init container `schema` (`python -m
catalog.schema wait`, as its own base role) waits up to `postgres.catalog.schemaWaitSeconds` (600 s) for the database
to hold its image's revision, or a newer one whose floor is at or below the image's head, and a catalog checks again
before it serves. Either refuses with one of two lines:

- `the catalog's database schema is at revision none and this image needs <n>: the migration Job has not applied it`
  (or `at revision <older>`): the schema is BEHIND the image. The migration Job has not run, is still running, or
  failed; read its log.
- `the catalog's database schema is at revision <r>, which this image does not know (its newest is <n>), and serves
  images from revision <f> on: a newer release migrated this database past what this image is right for; run a release
  at least as new as that revision`: the schema is AHEAD of the image and its floor `<f>` above it, after a rollback past
  a contract step or a stale image. The init step refuses at once rather than wait, since no migration makes a schema
  older or lowers its floor. An image built before revision `0033` says the older line `... (its newest is <n>): a newer
  release migrated this database; run a release at least as new` for every schema ahead of it.

A pod whose database never answered in that time prints `the catalog's database did not answer`; a request a
running catalog cannot get a connection for is answered 503 (code 17), with one WARN line `database_unavailable` naming
its method, path and error, and readiness reports `database: unavailable` as `degraded`. A commit reads its table's
contract where it is judged, so while the database does not answer every commit is answered 503 too (pylance reports it
as a commit whose outcome it does not know), as is every door that reads or writes a role, a contract or a policy, and
every door on a tenant's warehouse, which routes by that warehouse's row; only a door on the estate's own warehouse
(`lance_catalog`) that commits nothing (a table's describe, a vend, a query) answers as it does with the database up. Each such 503 is
titled `DatabaseUnansweredError`. Maintenance's readiness reports the
database the same way, and a pass whose policy read it does not answer logs `maintenance_policy_unreadable`, decides
nothing and is tried again after `MAINTENANCE_RETRY_SECONDS`.

## 10 · A client's own objects in the secret store: what the store's operator creates for it (XC-230, XC-231)

A client of the lakehouse (a workload in a repository of its own) may need the platform's secret store for itself: a
Kubernetes login for its pods, a leased login to its own Postgres, a transit key. The store's operator creates those, and
every one of them is the client's own: named after the client, reachable only by the client's identities, and nothing
the lakehouse reads. The lakehouse declares none of them and reads none of them; it states the shape here so a client
can ask for it in the same words in production and in development.

In development, the `openbao` fixture takes the same request from the client's own values file, `clients.<id>`, passed
with `K3S_OPENBAO_EXTRA_VALUES=<the client's file>` on `make k3s-fixtures` / `make k3s-up`; its seed converges the store
onto the map, and an entry the map stops naming is removed by the next seed, its mounts disabled (which revokes every
lease they issued), its roles, policies, connections and keys deleted; a login role an entry stops naming has its issued
logins revoked before it is deleted. One client whose objects cannot be converged is reported and retried each minute
while the others are converged. The client's file declares `clients` and nothing else: `make` refuses one that sets any
other key of the fixture, whose bounds and seed scripts are the lakehouse's. The render refuses an entry that reaches outside
the names below or past the fixture's bounds (`clientBounds`), so a client's file can create nothing the lakehouse holds.

**What the operator creates for client `<id>`, in the client's namespace `<ns>`:**

| Object | Name | What it holds |
| --- | --- | --- |
| Kubernetes auth role, one per declared role | `auth/<kubernetes mount>/role/client.<id>.<role>` | one ServiceAccount of `<ns>` (never the store's own namespace), one token audience, the client's own policies only, `token_no_default_policy`, `token_ttl` and `token_max_ttl` no longer than the store's bound for clients (the fixture's `clientBounds.tokenMaxTtl`, an hour) |
| Policy, one per declared policy | `client.<id>.<policy>` | capabilities from `create read update patch delete list deny` (never `sudo`) on paths under `clients/<id>/` and the token's own `auth/token/lookup-self`, `renew-self`, `revoke-self` |
| Database secrets engine | mount `clients/<id>/database` | one connection per declared database, `clients/<id>/database/config/<conn>`: the client's own Postgres URL with the engine's `{{username}}`/`{{password}}` placeholders, as an issuer role the client's DBA created, `password_authentication=scram-sha-256`; one role per declared login, `clients/<id>/database/roles/<role>`, with the client's creation and revocation statements and a lease no longer than the store's bound (`clientBounds.leaseMaxTtl`, an hour). Its pods read `clients/<id>/database/creds/<role>`. One static role per declared login the client's Postgres already holds, `clients/<id>/database/static-roles/<role>`, whose password the store rotates every `rotationPeriod` (no longer than the same bound, no shorter than 5 s); its pods read `clients/<id>/database/static-creds/<role>`. A connection declared with `caFrom` verifies the client's Postgres with `sslmode=verify-full` against the client's own CA |
| KV v2 engine | mount `clients/<id>/kv` | `clients/<id>/kv/<conn>-issuer`, field `password`: the issuer's password, generated by the store and kept there, which the client's DBA reads once (with a policy granting `read` on `clients/<id>/kv/data/<conn>-issuer`) to create the issuer role; no password is in a values file. The mount is the store's: a client's policy may read and list it and write nothing there, as under every path of the client's but a transit key's operations (`clients/<id>/transit/sign/<key>` and the like), since the store alone writes an engine's config, roles and keys; anything else in the mount is removed |
| Transit engine | mount `clients/<id>/transit` | one key per declared key, of the declared type; a key's type never changes in place. A key rotates every `autoRotatePeriod` (an hour or longer; none when not declared) and decrypts with no version older than `minDecryptionVersion` (1 when not declared) |

A client entry in the fixture's values, written in the client's repository:

```yaml
clients:
  acme:
    namespace: acme
    roles:
      app: {serviceAccount: acme-app, audience: acme-store, policies: [logins], tokenTtl: 15m, tokenMaxTtl: 1h}
    policies:
      logins: {"clients/acme/database/creds/writer": [read]}
    databases:
      main:
        url: "postgresql://{{username}}:{{password}}@acme-postgres.acme:5432/acme?sslmode=verify-full"
        username: acme_issuer
        caFrom: {secretKeyRef: {name: acme-postgres-ca, key: ca.crt}}
        roles:
          writer:
            creationStatements: ["CREATE ROLE \"{{name}}\" LOGIN PASSWORD '{{password}}' VALID UNTIL '{{expiration}}' IN ROLE acme_writer;"]
            revocationStatements: ["DROP ROLE IF EXISTS \"{{name}}\";"]
            defaultTtl: 15m
        staticRoles:
          authz: {username: acme_authz, rotationPeriod: 1h}
    transitKeys:
      sign: {type: ed25519, autoRotatePeriod: 720h}
```

The issuer's password is the store's, so in development the client's own provisioning reads it from
`clients/<id>/kv/<conn>-issuer` (as a role whose policy grants that read) and creates the issuer with it, as the
lakehouse's own fixture creates `rask_issuer` with the password its seed holds (§ 9). A connection is written with
`verify_connection=false`, so the store takes it before the issuer exists and the first issue connects. Pinned by
`tests/chart/test_the_dev_store_converges_what_a_clients_values_declare.py`, which converges a client's file against a
real store and Postgres and removes it again.

**The database's CA.** OpenBao 2.2.0's PostgreSQL plugin takes no CA in its configuration: it reads `sslrootcert` from
the connection URL as a file on the store's own server (`api-docs/secret/databases/postgresql.mdx` at v2.2.0). So after
the host and database a client's URL carries only `key=value` pairs of `sslmode`, `connect_timeout`, `application_name`
and `target_session_attrs`, each once, with no `%`, `#` or second `?` (a percent-encoded `sslrootcert` is still the
file the server opens, measured), and a connection with `caFrom` gets `sslrootcert=<clientCasPath>/<id>.<conn>.pem`
appended, a file ESO copies from the client's own namespace. A namespace is one client's: two entries naming it are
refused. Per client that declares a CA, the fixture renders its own ServiceAccount, SecretStore, ExternalSecret and
Secret, each `rask-openbao-client-cas-<id>`: the SecretStore reads the client's namespace (Kubernetes provider, the API
server verified against `kube-root-ca.crt`) as that ServiceAccount, which holds no other grant, and the store's server
and its seed mount every client's Secret as one optional source of a projected volume, so a client whose copy has not
arrived holds up no other. A copy that holds a private key is refused. **The client's own repository grants that read**
to its own reader, on its one CA Secret and nothing else:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: rask-openbao-reads-the-postgres-ca, namespace: acme}
rules:
  - {apiGroups: [""], resources: [secrets], resourceNames: [acme-postgres-ca], verbs: [get]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: rask-openbao-reads-the-postgres-ca, namespace: acme}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: Role, name: rask-openbao-reads-the-postgres-ca}
subjects:
  - {kind: ServiceAccount, name: rask-openbao-client-cas-acme, namespace: default}
```

Until the copy arrives, the connection is written and issues nothing (the engine cannot verify the server), and the
seed reports the pass unconverged and retries each minute. A CA the client rotates reaches the engine within the
copy's refresh (`clientCasRefresh`, 10 minutes) and the kubelet's sync of the mounted Secret; the engine reads the file
on each connection it opens.

**A static role** needs the login to exist and the issuer to administer it (`GRANT <login> TO <issuer> WITH ADMIN
OPTION`), and the client's Postgres reachable: writing it sets the login's password at once, so until then the seed
reports the pass unconverged and retries. Writing it again on each pass keeps the password (measured on OpenBao 2.2.0);
`clients/<id>/database/rotate-role/<role>` rotates it now. A static role declared with another login is deleted and written
again (2.2.0 refuses to change a static role's login in place). A connection's leased and static roles share one set of names (2.2.0:
"Role and Static Role names must be unique"), so the seed deletes the roles an entry stops declaring before it writes
any, and a role moved from leased to static, or back, is written on the same pass; the logins the leased role issued are
revoked first. A static role the entry stops declaring is deleted, and the
login stays the client's, with the last password the store set. The store is in memory, so a new store pod sets a new
password when it writes the role; a consumer reads `static-creds` again when a login is refused.
