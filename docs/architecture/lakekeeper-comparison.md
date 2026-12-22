# Comparison with Lakekeeper

**Have we missed something? Yes: 107 things. 62 are fixed and 45 are open.** None of the 45 loses committed data or
gives a caller data they were not granted. The two that matter most: every credential handed to a client costs a call
to the store's token service, and a release can be published from a commit whose tests failed.

Lakekeeper is a REST catalog for Iceberg tables, written in Rust. rask governs Lance tables, so much of Lakekeeper
answers questions rask does not have. This page takes Lakekeeper crate by crate, then its charts, operator, console,
Terraform provider and client libraries. For each thing it does, the page says where rask does it, why rask does it
differently, or that it is missing. Small matching pieces share a row, so the counts are rows of this page, not a
measure of code. The reading also turned up defects of rask's own that Lakekeeper has no counterpart to; most are not
listed here.

rask needs neither a Terraform provider nor a client library of its own. Its operator declares the same objects from
git, and the stock Lance clients are enough.

Compared: Lakekeeper `015778e` (2026-12-21) with its charts at `f8731d4`, its operator at `f617759`, its
console at `32f194e` with the components at `d4641ab`, its Terraform provider at `72592d2` and its client libraries at
`006212d`, against rask `e886b4569` with the fixes that followed.

## What is still open

These gaps are open today. "Do it?" is the reviewers' recommendation.

### Worth doing

| Gap | What it would take | Do it? |
| --- | --- | --- |
| A release does not check that its commit passed CI, and publishes images no lane has run | A first job in `release.yml` that refuses a commit without a green `ci.yml`. Then a run of each architecture's image before it is published | Yes, the first job now |
| No cache for vended credentials: each vending describe is one call to the store's token service, and a burst on one table is one call each. When the call fails, a describe that did not ask for a credential answers 200 without one, and one that asked answers 503 | A short per-replica cache that joins identical requests, keyed by the caller as well as the table so the store's log still names who holds the credential | Measure on the production token service first. The only reason against it is written in a skill (`rask-rustfs`), and no decision record settles it |
| A namespace or table that lost its link to its container in the permission store is not repaired. The hourly report names a table only when it holds no grant at all, and a namespace never. People whose right comes from the container are then refused. It takes a restore of the permission store to another moment than the database's, or a link deleted by hand | A finding of its own in the hourly report. Then a repair that writes the link back from what the catalog knows | Yes, the finding first |
| A declared warehouse cannot say who may hand out access in it. The switch for that, managed access, is set by hand, and git does not notice when somebody flips it | A field on the operator's warehouse resource, and a refusal of a change made by hand | Yes |
| A declared project cannot state its maintenance policy, which says how long old versions are kept. A new install from git keeps the estate's default until somebody sets the policy by hand | A field on the operator's project resource. The door must also accept a policy before the project has an active warehouse, or each would wait for the other | Yes, with the row above |
| A tenant resource the catalog refuses does not turn its Argo CD application red, and no alert fires. Only somebody who looks at the resource learns of it | A health check for the four kinds that the platform loads into Argo CD, a count of resources that are not ready, and an alert on it | Yes |
| While the catalog does not answer, a resource that was ready goes on saying so. After a long outage the next try can come up to 17 minutes later, though the normal check runs every 5 to 6 | A second condition on the resource that says whether the catalog answered, and a limit on the wait between tries | Yes |
| The order for deleting a tenant's Kubernetes namespace is not written down. The operator's rights live in that namespace. If Kubernetes removes them first, the resources can no longer be released and the deletion hangs. This was read in the source and not tried | The order and the way out in `docs/OPERATORS.md`, tried once on a test cluster | Yes, small |
| Only a project's security admins can change who is in a role. The person who made the role cannot, and nobody can be given that right for one role | An owner of each role in the permission model, written for whoever makes the role | A product choice: yes, if teams are to run their own groups |
| A list of grants does not say since when each one stands, so a review cannot pick out the old ones | The time, which the permission store already sends, as a field of the answer and a column in the console | Yes, small |
| The console's preview shows the current version only, with every column | A choice of version or tag and of columns. The catalog's query door takes both already | Yes, small |
| No page shows everything one person holds, or takes it all away | The list on the access page, and a button for the door that already removes it all | Yes |
| The Connect tab asks for a token and nothing gives one | A button that copies the person's own token and says when it ends. The trade: the token leaves the page's memory for the clipboard and carries all that person's rights until it ends. A sign-in from a terminal would avoid that and needs a sign-in client of its own | Yes, once the owner accepts the trade |
| Home counts the events the bus refused, and no page lists them | A list with a retry button. Both doors exist | Yes, small |
| No page shows how to use rask from Python: how a long job stays signed in, how it names its run, and what to do when a refused write is reported as "may or may not have been applied" | One page of recipes whose code a test runs | Yes |
| The operations in the API document have long automatic names, and none matches the Lance specification's | Set each name, and regenerate the operator's client and the console's types | Yes, before anyone else generates a client |
| No published schema of the audit record, and no id on a record. A consumer cannot learn which fields an action carries, or tell a record stored twice from two events | A model of the fields per action, a generated JSON Schema, an id per record, and a test that fails when the file is stale | Yes, small |
| A client cannot ask which version of the catalog it talks to, or whether the read-only window is open | Both on `GET /management/v1/me` | Yes, small |
| The description of a role made at the doors cannot be changed; one that git declares takes it from git. Deleting and recreating a role loses its grants | An update of the description only; the name stays the role's key | Yes, small |
| Who attached a label, and when, is stored but not shown | Two fields on the label answer | Yes, small |
| A label definition cannot be renamed, and one in use cannot be deleted. A misspelt label has to be defined again and attached everywhere | A new name at the door that defines labels. The objects keep the label | Yes, small |
| A listing of tables does not say which of them are protected | One more field in the search door's answer | Yes, small |
| No answer is compressed. The console's files are 2.0 MB in all | For the console, compress the files when it is built. For the API, a setting of the platform's Gateway | Yes for the console, small |
| No `SECURITY.md`: a stranger who finds a hole has no address to report it to | One page, with an address the owner chooses | Yes |

### When somebody needs it

| Gap | What it would take | Do it? |
| --- | --- | --- |
| One KMS key for the whole estate. A bucket encrypted with another customer key cannot be used through a vended credential | A key on the warehouse record, granted by that warehouse's session policy | A product choice: only if tenants bring their own keys |
| Label definitions, a namespace and a role inside a role cannot be declared in git. The rule that every write names its run can be set only when a namespace is created | Fields on the project and role resources, and a namespace resource | Each when a tenant asks |
| A stock Lance commit cannot name its run in request headers. LanceDB's `add` has no other way to name one, so it is refused where a run is required | The catalog takes the run from the commit request's headers | Later, when somebody must write that way. The catalog's insert and merge doors take the headers today |
| The console lacks some controls whose doors exist: test a warehouse's storage again, choose how long its drops can be undone, protect a project, warehouse or namespace, move a table to another namespace, and register a table. It also has no chart of table counts over time and no CSV download | A form or button each. The chart needs a door that stores past counts | The controls when a person asks. The chart and the download: no |
| One token audience for all sign-in providers, and one issuer for each. A provider that signs under two issuers makes two principals of one person | An optional audience and a list of issuers on each provider | Before a second provider is configured |
| No required claims or scope per sign-in provider | A list of claims on each provider, and a scope | When a provider shared by several organisations is configured. Until then OpenFGA refuses a stranger |
| Tokens signed with the EdDSA and PS algorithms are not accepted | More cases in the token verifier | When a provider needs them |
| A person or machine whose token carries no name is shown by its key | A template on each provider that makes a name from other claims | When a provider sends no name. It changes what is shown and nothing else |
| The console works only at the root of a host name, never under a path | A base path in its build and a value in the chart | When a platform puts several tools on one host name |
| A caller cannot narrow one request to a single role they hold | A header the authorization layer honours | When a client asks |
| Amazon's China and government partitions: the ARNs in a vended policy always say `arn:aws` | Take the partition from the region | When somebody deploys there. It fails closed |
| A vended credential does not allow `GetBucketLocation` or `ListMultipartUploadParts` | Two more statements in the session policy | When a client fails without them |
| Data moves run inside the schema migration's transaction | A second phase after the migration commits | When a revision has to move many rows |

### Recommended against

| Gap | What it would take | Do it? |
| --- | --- | --- |
| A connection that never finishes its request header stays open | uvicorn has no setting for it | No: the Gateway's own limit is the place |
| The audit record does not say that a drop was forced, or which client program sent the request | Two fields | `force` with the audit schema above; the program's name is whatever the caller writes, so no |
| A table cannot be found by its storage path | A filter on the search door | No known user |
| Labelled objects cannot be filtered by the label's value or by date, nor labelled namespaces by warehouse, roles cannot be searched, and several objects cannot be restored in one call | One listing parameter or batch door each | No: the lists are short, and restoring a namespace restores what fell with it |
| A request grants or revokes one right. Lakekeeper takes up to 100 in one, and can revoke everything below a container after a dry run | A batch door | No: grants made in bulk belong in git, and Lakekeeper's revoke below a container does not work with OpenFGA |
| Every read goes to the one database address; reads cannot be sent to a replica | A second address and pool for reads | No: the load on one primary is not measured, and a replica that lags would still serve a warehouse that was just deactivated |
| The test of a warehouse's storage has no time limit of its own. A store that takes the connection and never answers is reported after about three minutes (worked out from the settings, not measured) | A limit per step, and the address that was tried in the answer | Not now: it is rare, and nothing is lost by the wait |

## How to read the tables

Lakekeeper paths are relative to the `src` directory of the crate the section names, and rows cite the line. rask paths
use three shorthands: `C/` is `services/catalog/src/catalog/`, `L/` is `packages/lakehouse/src/lakehouse/` and `M/` is
`services/maintenance/src/maintenance/`. The decision records are listed in the [index](../adr/README.md).

| Verdict | Meaning |
| --- | --- |
| Same | Both do it, to the same effect |
| Different on purpose | rask answers the same need another way, for the reason given |
| Was missing, fixed | The comparison found it missing or wrong in rask, and it is now corrected |
| Missing | Open; it is in the table above |
| Not needed | Something in rask or in Lance makes it moot |

## `lakekeeper`: `api`

The router and the management API.

### Router and server limits

What wraps every request before a door sees it.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Request timeout, body cap, panic handling, request id | `api/router.rs:300` | `L/service_app/{deadline,body_limit,panic_catcher}.py`, `L/process/correlation.py` | Same | A rask door that passes its deadline runs on, so the outcome of a commit is still recorded |
| Cap on request headers | `api/router.rs:597,610` | `rask.headerLimitArgs` in the chart | Was missing, fixed | The HTTP parser took a header of any size before it authenticated the caller. uvicorn now runs its `h11` parser and refuses a header past 64 KiB |
| Time limit for sending the header | `api/router.rs:592` | none | Missing | Left to the Gateway |
| Close idle connections | `api/router.rs:723`, after 75 seconds | `backendKeepAliveSeconds` in the chart, 3,700 seconds | Different on purpose | rask's connections come from the Gateway. One the catalog closes first is a request the Gateway loses, so the catalog waits longer than the Gateway does |
| Cross-origin requests | `api/router.rs:133` | none | Not needed | The console is served from the same origin as the API (ADR 0165) |
| Keep answers out of shared caches | `api/router.rs:66` | `L/service_app/no_store.py` | Same | |
| Hide the cause of a server error, and name its log line | `iceberg-ext/src/catalog/rest/error.rs:475` | `L/problems/{envelope,ns_errors}.py` | Same | rask answers the trace id |
| Published API description, checked against the routes | `api/endpoints.rs`, `api/management/v1/openapi.rs` | `docs/catalog-openapi.json`, `scripts/gen_openapi.py` | Same | CI fails when the file is stale |
| Compress answers | `api/router.rs:289`, `lakekeeper-bin/src/ui.rs:195` | none | Missing | |
| Serve the console under a path | `lakekeeper-bin/src/ui.rs:94,123` | `chart/templates/console.yaml`, the root only | Missing | |
| Which status a store's failure gets | `iceberg-ext/src/catalog/rest/error.rs:332` | `L/problems/ns_errors.py` | Different on purpose | Both answer 503 when the store does not answer. When it refuses, Lakekeeper mostly answers 412. rask answers 500 with the cause in its log, since the caller cannot mend it, and 507 when the bucket is full (ADR 0234) |
| Routes added by a plug-in | `api/management/v1/extension.rs:36` | none | Not needed | rask is one program with one set of doors |
| Demand endpoint for an autoscaler | `api/task_queue_demand.rs:76` | `M/services/queue_sampler.py` | Not needed | The queue is a NATS consumer, and a scaler can read its backlog from NATS |

### Management API

The doors that administer the catalog.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Projects and warehouses: create, read, list, delete, deactivate, protect | `api/management/v1/project.rs:114`, `warehouse/mod.rs:560` | `C/api/v1/endpoints/{projects,warehouses}.py` | Same | |
| Rename a project or a warehouse | `api/management/v1/project.rs:187`, `warehouse/mod.rs:1526` | none | Different on purpose | A warehouse's id is the first part of every table's name. A project has an id and no other name |
| Mark a warehouse as managed by a provisioning tool | `api/management/v1/warehouse/mod.rs:1487` | `managed_by` on a project and a warehouse, `C/api/declared.py` | Same | rask also refuses other callers at the doors git declares |
| Warehouse delete while dropped tables can still be restored | `api/management/v1/warehouse/mod.rs:1287` | `C/api/v1/endpoints/warehouses.py` | Was missing, fixed | It ended their recovery without a word. It is now refused, unless the caller sends `cascade=true` |
| Change a warehouse's storage or its credentials | `api/management/v1/warehouse/mod.rs:1843,1956` | none | Different on purpose | Moving a warehouse would leave the data in its old bucket held by nothing. rask stores no credentials to change (ADR 0197) |
| Change how long a drop can be undone | `api/management/v1/warehouse/mod.rs:1592` | `POST /management/v1/warehouses` again | Same | A deadline already given does not move |
| Tell others that a warehouse's settings changed | `service/events/types/warehouse.rs:62` | `C/api/v1/endpoints/warehouses.py` | Was missing, fixed | rask announced the change as a create. The event now also gives each changed setting before and after |
| Table and namespace counts of a warehouse | `api/management/v1/warehouse/mod.rs:1242` | `GET /management/v1/warehouses/{id}/statistics` | Was missing, fixed | rask counts at the request; Lakekeeper keeps hourly counts |
| People: sign-in record, names, search, delete | `api/management/v1/user.rs:294` | `C/services/principal_profiles.py`, `POST /management/v1/principals/{names,search}` | Was missing, fixed | A person removed from rask is not written back at a later sign-in. Lakekeeper brings them back |
| Roles and their members | `api/management/v1/role.rs`, `role_membership.rs:812` | `C/api/v1/endpoints/{roles,members}.py` | Same | |
| A role cannot outlive its project | migration `20241009122911_users_and_roles.sql:25` | `C/services/roles.py` | Was missing, fixed | A role made while its project was being deleted stood on, and a new project of the same id would have had it |
| Change a role's name or description | `api/management/v1/role.rs:326` | the description only, and only of a role git declares, `C/services/roles.py` | Missing | Grants name a role by its id, so a rename would break none |
| List grants on an object, below a container and by principal | `api/management/v1/grant.rs`, `authz-openfga/src/grant.rs:536` | `C/services/scoped_grants.py`, the `/grants` doors | Was missing, fixed | Lakekeeper answers "not implemented" for the container and principal listings when OpenFGA is its authorizer. A rask listing also shows when a time-limited grant ends |
| Several grants in one request, and revoke all below a container | `api/management/v1/grant.rs:106,1982` | none | Missing | |
| Refuse a grant to a role that does not exist | `api/management/v1/grant.rs:949` | `C/api/authz/grant_authority.py` | Was missing, fixed | Such a grant answered "granted" and reached nobody. Refused by id; a name is read as an estate-wide role and still accepted |
| Grants on a dropped table | `service/authz/grant.rs:510` | `C/services/scoped_grants.py` | Was missing, fixed | They were left out of the listings and could not be revoked, and a restore brought them back. They are now listed as trashed and can be revoked |
| "What may I do here", one object or many | `api/management/v1/lakekeeper_actions.rs:662`, `check.rs:864` | `POST /management/v1/access/my-permissions`, `C/api/v1/endpoints/decisions.py` | Same | |
| Fail a check on an object that does not exist, when asked | `api/management/v1/check.rs:347` | `C/api/v1/endpoints/access.py` | Different on purpose | rask answers the same for a missing and a hidden object, so nobody learns which it was |
| Labels (Lakekeeper: tags) that a project defines | `api/management/v1/tag.rs` | `C/api/v1/endpoints/labels.py` | Different on purpose | rask labels tables and namespaces only, never columns, and a label is not inherited (ADR 0211) |
| Characters and size of a label | `api/management/v1/tag.rs:55` | `C/core/display_text.py`, `C/services/object_labels.py` | Was missing, fixed | A definition's description and its list of allowed values are bounded, because every labelled object answers them |
| Who attached a label, and when | `api/management/v1/tag.rs:239` | none | Missing | The row holds both. Lakekeeper shows only when |
| Set a label to the value it already has | `lakekeeper-storage-postgres/src/tag.rs:489` | `C/services/object_labels.py` | Was missing, fixed | rask recorded a new setter and announced a change that did not happen |
| Rename a label definition | `api/management/v1/tag.rs:140` | none | Missing | |
| Search for a table by name or id | `api/management/v1/tabular.rs:40` | `GET /management/v1/tables` | Was missing, fixed | |
| Search by storage path | `api/management/v1/tabular.rs:141` | none | Missing | |
| Label filters, role search, batch restore | `api/management/v1/{tag,role}.rs`, `warehouse/mod.rs:2077` | `GET /management/v1/tables` filters by label, warehouse and namespace; `.../labels/objects` by label only | Missing | |
| Move a namespace | `api/management/v1/namespace.rs:369` | none | Not needed | Lance Namespace has no such operation, and a move would change who inherits access |
| Task list, cancel, run now, queue settings | `api/management/v1/tasks.rs:698,798,895` | `C/api/v1/endpoints/tables.py` (a table's last pass), `maintenance.py` | Different on purpose | rask shows each table's last maintenance result and keeps no history (ADR 0230). An owner can delete a table's old versions at once, after a preview |
| The settings in force, beside the stored ones | `api/management/v1/task_queue.rs:244` | `C/api/v1/endpoints/policies.py` | Was missing, fixed | A table owner could not read which maintenance policy governs the table when it comes from a namespace or project. The table's policy now answers it |
| Server version and state | `api/management/v1/server.rs:90` | none | Missing | |
| First administrator | `api/management/v1/server.rs` (bootstrap) | `chart/templates/bootstrap-inputs.yaml`, `C/api/declaration_converge.py` | Different on purpose | The administrator is declared in git. A production install without one is now refused (ADR 0235) |

## `lakekeeper`: `server`

The Iceberg REST catalog. rask's counterpart is the Lance Namespace doors.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Namespaces: create, list, describe, drop | `server/namespace.rs:212,497` | `C/api/v1/endpoints/namespaces.py` | Same | |
| Change a namespace's properties | `server/namespace.rs:634` | none | Not needed | Lance Namespace sets them at create and has no operation to change them |
| Skip the recovery window with a right of its own | `server/mod.rs:123` | `can_skip_recovery_window` in `L/governed/auth/model.fga` | Same | Both take it from the warehouse, so the right to drop a table is not enough |
| Refuse to drop a namespace that holds only dropped tables | `lakekeeper-storage-postgres/src/namespace.rs:1291` | `C/api/v1/endpoints/namespaces.py` | Was missing, fixed | The drop succeeded and ended their recovery |
| Tables: create, register, load, list, drop, exists | `server/tables.rs:220,322,644,810` | `C/api/v1/endpoints/tables.py` | Same | |
| Take in files that already lie in the bucket | `server/tabular.rs:38` | `can_register_table` in `L/governed/auth/model.fga` | Different on purpose | Lakekeeper asks for a right on the warehouse as well as on the namespace. rask asks for the modifier's right on the namespace (ADR 0227), so a modifier of one namespace can take in any files of the warehouse's bucket that no table holds and the catalog did not lay out |
| Say in a listing which tables are protected | `api/iceberg/v1/tables.rs:68` | one call per table | Missing | |
| Undo a failed create without touching what another request wrote | `server/tables/create_table.rs:93` | `C/api/v1/endpoints/tables.py`, `C/services/tables/creation.py` | Was missing, fixed | A failed declare could drop a table another caller had filled meanwhile, and a failed create into a declared table could leave one that nobody could drop |
| Finish what a stopped request left behind | `server/io.rs:41`, best effort | `C/api/{owed_steps,name_steps}.py` | Different on purpose | rask writes what a request still owes as a row, and a timer finishes it (ADR 0230) |
| Rename a table, and refuse when the target namespace was replaced meanwhile | `server/tables/rename_table.rs:38` | `C/services/tables/rename.py` | Was missing, fixed | The table could land in a new namespace of the same name |
| Commit to one table, with a retry after a lost race | `server/tables.rs:747,120` | `C/services/managed_versions.py`, `C/services/commit_turns.py` | Different on purpose | A Lance commit is decided by the store, when the table's manifest is written. The catalog judges the staged manifest first (ADR 0157) |
| Answer a lost race as a conflict the client may retry | `server/tables.rs:1376` | `C/core/lance_refusals.py` | Was missing, fixed | rask answered 500 for an insert that had committed nothing |
| Detect a schema change that lands during a write | `server/tables.rs:1554` | `C/services/tables/writes.py` | Was missing, fixed | An overwrite could silently undo it, on the insert door and on a create with `mode=overwrite` |
| Commit to several tables at once | `server/tables.rs:1046` | none | Different on purpose | Each table's manifest is its own commit point, and no Lance backend offers more (ADR 0157, ADR 0230) |
| Limits on how much metadata one request may load | `server/compression_codec.rs:40`, `manifest/src/parse_gate.rs:9` | `C/services/managed_versions.py`, `L/arrow_ipc.py`, `C/core/query_bounds.py` | Was missing, fixed | One large manifest, Arrow body or SQL expression could exhaust or stop the process. Each has a bound now |
| Idempotency keys | `service/idempotency.rs:9` | `C/api/idempotency.py` | Same | |
| Credentials for one table | `server/tables.rs:653`, `server/generic_tables/credentials.rs:25` | `C/api/v1/endpoints/credentials.py`, `C/core/vending.py` | Same | rask's are narrower: see `service/storage` |
| Tables of other formats, Lance among them | `server/generic_tables/create.rs:148` | the namespace doors | Different on purpose | Lakekeeper records a name and a location for these and does not take part in their commits. rask stores Lance only, and judges every commit |
| `ETag` on a table load | `server/tables/etag.rs:156` | none | Not needed | An Iceberg load carries the whole metadata. A Lance client reads the manifest from the store |
| Client configuration endpoint | `server/config.rs:30` | none | Not needed | Lance Namespace has none |
| Signing each store request for a client | `server/s3_signer/sign.rs:154` | `C/services/blob_serving.py` | Not needed | An Iceberg protocol. Clients of rask get a credential, and a browser reads blobs through the catalog (ADR 0019) |
| Views | `server/views/commit.rs:63` and its siblings | `C/api/v1/endpoints/views.py` answers 406 | Not needed | Lance's directory backend has no views |
| Labels on a loaded table | `server/labels.rs:28` | `POST .../labels/describe` | Different on purpose | Lakekeeper sends them with the load, so that an engine can mask what they mark, inherited and column labels included. In rask a label decides nothing (ADR 0211), and a door of its own answers it |

## `lakekeeper`: `service`

### Sign-in and secrets

Files `service/authn.rs`, `admission.rs` and `secrets.rs`.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Verify a person's token, from several providers | `service/authn.rs` | `L/governed/oidc.py`, `L/governed/idp_identity.py` | Same | Both name a person by provider and subject (ADR 0208) |
| Token audience and further issuers per provider | `service/authn.rs:134,141` | one audience for all, one issuer for each, `L/governed/settings.py` | Missing | |
| Required claims and a required scope per provider | `service/authn.rs:144,181` | none | Missing | |
| EdDSA and PS signatures | the external crate `limes`, `jwks/keys.rs:88` | `L/governed/oidc.py` | Missing | Both need a key with a `kid`. rask takes ES512, which `limes` does not |
| Verify a workload's Kubernetes token | `service/authn.rs:416` | `L/governed/oidc.py` | Different on purpose | Lakekeeper asks the Kubernetes API. rask checks the signature itself, so no pod needs the right to review tokens (ADR 0083) |
| Kubernetes clusters whose token issuer is public | `service/authn.rs:416` | `auth.serviceAccountIssuerPublic` in the chart | Was missing, fixed | On such a cluster every service would have been refused |
| Record why a token was refused | `service/authn.rs:803` | `L/governed/door_caller.py` | Was missing, fixed | An expired token and a wrong audience left the same record |
| Start while a sign-in provider cannot be reached | `service/authn.rs:172`: refuses, unless told otherwise | `L/governed/oidc.py`, `refresh` | Different on purpose | rask starts. Workloads sign in with Kubernetes tokens meanwhile, and a person is answered 503 until the provider is back |
| A name for a token that carries none | `service/authn.rs:169` | the name claims only, `C/services/principal_profiles.py` | Missing | It changes what is shown and nothing else |
| Act under one role only | `service/authn.rs:44` | none | Missing | |
| Roles read from the token | `service/authn.rs:158` | none | Not needed | Only Lakekeeper's other authorizers use them. With OpenFGA they decide nothing there either |
| Admission gate after sign-in | `service/admission.rs:85` | none | Different on purpose | Lakekeeper can ask an outside permission service. In rask OpenFGA is the one that decides |
| Stored secrets, cached | `service/secrets.rs:38` | `L/governed/secrets.py` | Different on purpose | Lakekeeper can store a warehouse's keys. rask stores none: each session comes from the pod's own token (ADR 0170, ADR 0197) |

### Authorization

Files `service/authz/*`, `requested_objects/*` and `identifier/*`.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Actions per level, batch checks, an outage that is never read as "no" | `service/authz/mod.rs:2739` and its siblings | `C/api/authz/{rungs,decisions,route_guard}.py`, `L/governed/fga_resilience.py` | Same | |
| Hide what the caller may not see: 404 or 403 | `service/authz/hiding_rules.rs:24` | `C/api/authz/{decisions,door_gates}.py` | Same | |
| A rename answers alike for a missing and a hidden target | `hidden_parent.rs:845` (test) | `C/api/v1/endpoints/tables.py` | Was missing, fixed | The two answers differed, so a rename told which names exist |
| Load an object once and decide on what was loaded | `service/requested_objects/mod.rs` | `C/api/dependencies.py`, `C/api/authz/objects.py` | Same | Another shape for the same rule |
| Instance administrators from configuration, who bypass the authorizer | `service/authz/instance_admin.rs:88` | the estate rung in `L/governed/auth/model.fga` | Different on purpose | An administrator is a grant like any other, so it can be listed, audited and revoked |
| A choice of authorizers | `service/authz/implementations` | OpenFGA | Not needed | rask has one |
| Refuse a malformed id at the door | `service/identifier/project.rs:46` | `C/core/identifiers.py`, `L/governed/fga_ids.py` | Was missing, fixed | Some doors passed it on to OpenFGA and answered 503, which told the client to try again |
| Refuse a grant whose subject the model cannot hold | `authz-openfga/src/entities.rs:81` | `C/api/v1/endpoints/{access,access_admin,members,roles}.py` | Was missing, fixed | Four doors answered 503, "try again" |
| Refuse invisible characters in names | `io/src/location.rs:346` | `C/core/display_text.py` | Was missing, fixed | rask refused control characters only, so two names could look alike |
| Decide on the stored spelling of a name | `service/authz` with `server/namespace.rs` | `C/core/identifiers.py` | Not needed | Lakekeeper's names ignore case. rask compares names exactly and grants on ids (ADR 0173) |

### Storage

Files `service/storage/*`.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Session policy for one table | `service/storage/s3.rs` | `C/core/vending.py` | Same | rask's follows the table's directory layout, so a writer gets no right to replace a committed manifest |
| A long table path still fits the policy | `service/storage/s3.rs:5408` (test) | `C/core/vending.py` | Was missing, fixed | rask's policy names each directory of a table, so a registered path has room for about 120 characters. A longer one was accepted and then got no write credential; it is now refused when it is registered. A path the catalog lays out itself always fits |
| Characters in a path that mean something in a policy | `service/storage/s3.rs:1737` escapes them | `C/services/table_bases.py:137` refuses them | Different on purpose | `*` and `?` would widen the credential to other tables, and `${` starts a variable |
| Name of the session a credential comes from | `service/storage/s3.rs:1199`, always the same | the caller, `C/core/vending.py:276` | Different on purpose | The store's own log then says who holds each credential |
| Cache of vended credentials | `service/storage/cache.rs:197` | none | Missing | Lakekeeper joins identical requests and keeps a credential for half its life, an hour at most. Everyone with the same right on a table gets the same one |
| Encryption key per warehouse | `service/storage/s3.rs:197,657` | one estate key, `C/core/vending.py` | Missing | |
| Cloud partition in ARNs | `service/storage/s3.rs:1412` | none | Missing | |
| Bucket location and multipart listing in the policy | `service/storage/s3.rs:1399,1497` | none | Missing | |
| Check a warehouse's storage before accepting it, and on request later | `service/storage/mod.rs:728`, `validation.rs:435`, `api/management/v1/warehouse/mod.rs:772` | `C/services/{storage_probe,vend_probe}.py`, `POST /management/v1/warehouses/{id}/validate` | Same | rask also checks that the store honours a conditional write, which Lance's commits rest on |
| Say why a new warehouse's store was refused | `service/storage/error.rs:331` | `C/api/v1/endpoints/warehouses.py` | Was missing, fixed | The answer said to try again, and the log named the failed check without its cause. The log now holds what the store said |
| A time limit for that test, and the step that hung | `service/storage/validation.rs:425` | the store client's, 60 seconds and three attempts a call, `L/storage/client.py:152` | Missing | |
| Several warehouses in one bucket | `service/storage/s3.rs:96` | one bucket per warehouse | Different on purpose | A bucket is the boundary between tenants (ADR 0015) |
| Clean up after a refused warehouse create | `api/management/v1/warehouse/mod.rs:501` | `C/services/warehouses.py` | Was missing, fixed | The bucket stayed reserved for a warehouse that was never made |
| Lifetime limits on a vended credential | `service/storage/s3.rs` | `L/storage/store_session.py`, `chart/values.schema.json` | Was missing, fixed | 15 minutes to 12 hours. A value outside that used to fail at the store |
| Checks of a store's cross-origin rules and bucket policy | `service/storage/cors.rs:27`, `bucket_policy.rs:51` | none | Not needed | The browser never calls the store. The bucket-policy check is for one provider |
| Table directories named by a template | `service/storage/storage_layout.rs:54` | `L/table_paths.py` | Different on purpose | A table lives under its own id, so a rename or a reused name moves nothing (ADR 0173) |
| Azure and Google storage | `service/storage/az`, `gcs` | none | Not needed | rask speaks S3 only |

### Tasks and table health

Files `service/tasks/*` and `table_health/*`.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Work queue with retries, heartbeats and drain | `service/tasks/heartbeat.rs:5`, `task_drain.rs:181` | `M/services/{queue,queue_worker,drain}.py` | Different on purpose | NATS holds the queue; Lakekeeper's is a table (ADR 0198) |
| Schedules | `service/tasks/task_schedule.rs:44` | `M/services/queue.py` | Different on purpose | A commit starts a table's maintenance, and NATS holds the delay |
| Delete dropped tables when their time is up | `service/tasks/tabular_expiration_queue.rs:22`, `tabular_purge_queue.rs:23` | `M/services/{purge,trash_task}.py`, `C/services/trash_reclaim.py` | Same | |
| Record an attempt whose worker died | `lakekeeper-storage-postgres/src/tasks.rs:948` | `L/records/maintenance_outcomes.py` | Was missing, fixed | A table whose maintenance kept killing its worker went on showing its last good result. The task's last delivery now records a failed pass |
| Say that a table was not measured, and why | `service/table_health/mod.rs:131` | `L/records/maintenance_outcomes.py` | Was missing, fixed | A pass that declined a table read as "ok". The table's tasks door now answers "declined", with the reason |
| Find small files and many deleted rows | `service/table_health/findings.rs:441,599` | `M/services/due.py`, `GET /management/v1/maintenance/due` | Same | Lance's own planner decides. rask also lists index work |
| The other findings: snapshot summaries, manifest lengths, partitions | `service/table_health/findings.rs:178,234,540` | none | Not needed | Lance has one manifest per version and no partitions |
| Health ranking and totals of a warehouse | `api/management/v1/table_health.rs:340,477` | metrics | Different on purpose | The platform's telemetry store answers it (ADR 0215) |
| Clean-up of the task log | `service/tasks/task_log_cleanup_queue.rs:26` | none | Not needed | One row per table, deleted with the table |

### Events and audit

Files `service/events/*`.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Tell others about a change | `service/events/publisher.rs:582`, `dispatch.rs:118` | `C/services/events_owed.py`, `C/api/events_relay.py`, `GET /management/v1/commit-events` | Different on purpose | Lakekeeper sends from memory, waits 50 ms and drops the event if the channel is full. rask writes the event with the change and sends it until the bus confirms. Clients read a feed (ADR 0233) |
| Audit record of every decision, and of the operation | `service/events/backends/audit/emitter.rs` | `L/governed/audit.py`, `C/api/audited_route.py` | Was missing, fixed | rask's record did not name the operation. Both now do |
| Say in each record who and what was asked | `api/management/v1/grant.rs:1523`, `service/events/types/authorization.rs:30`, `service/events/context.rs:475` | `L/governed/audit.py`, `C/api/authz/grant_authority.py`, `C/api/v1/endpoints/{access,access_admin}.py` | Was missing, fixed | A refused grant did not say who it was for. An access check left out the question and the answer. A decision named a table by its id only |
| Tell a replayed answer from a new request | `service/events/backends/audit/mod.rs:395` | `C/api/idempotency.py` | Was missing, fixed | Both left the same record, so the trail counted one write twice |
| Several destinations for audit records | `service/events/backends/audit/sink.rs:29` | one log scope, `lance.audit` | Different on purpose | The platform's gateway routes it (ADR 0215) |
| Published schema of the audit record, and an id on each | `service/events/backends/audit/schema.rs:1`, `shapes.rs:48` | none | Missing | |
| Forced drops and the client program in the audit record | `service/events/backends/audit/shapes.rs:64` | none | Missing | |
| Names and email addresses in audit records | `service/events/backends/audit/enrichment.rs` | ids only | Different on purpose | The trail leaves for the platform's store as logs (ADR 0215), and a principal's id is enough to look the name up |

### Process, caches and hooks

The remaining files of `service`.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Health of each dependency | `service/health.rs:61` | `L/process/{health,probes}.py` | Same | Both answer from memory (ADR 0203) |
| Read-only mode | `service/maintenance_mode.rs:29` | `C/api/maintenance_mode.py`, `readOnlyWindow` in the chart | Different on purpose | rask's is a value in git that covers every replica. Lakekeeper also has a switch per process |
| Caches of rows, emptied through a change log | `service/cache_invalidation/mod.rs`, `service/catalog_store` | none | Different on purpose | rask reads the row at each request, so a revoked right or a deactivated warehouse holds at once on every replica. Describing a table in a project's warehouse costs three short database reads and one permission check. With a credential it adds one to three checks and the token service call. This is counted in the code, not measured (ADR 0230) |
| Usage counts per endpoint | `service/endpoint_statistics.rs:63` | `http.server.request.duration` | Different on purpose | A metric in the platform's telemetry store (ADR 0215) |
| Ask an outside service whether a schema change is allowed | `service/contract_verification.rs:13` | `C/services/contracts.py` | Different on purpose | rask holds the table's data contract itself and checks it on every commit (ADR 0212). Lakekeeper also asks before a drop or a rename; in rask, protection is what stops those |
| Work after a schema migration | `service/post_migration_hooks.rs:42` | none | Missing | Lakekeeper's hooks write built-in roles and schedules and repair the casing of names, and rask has none of these. What rask lacks is a step after the migration for moving many rows |

## `authz-openfga`

The authorizer that keeps grants in OpenFGA.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Create the store, write the model, bind to it | `migration.rs:270` | `L/governed/fga_provision.py`, `L/governed/auth/write_model.py` | Same | |
| Rewrite tuples when the model changes | `migration.rs:270` | `L/governed/auth/tuple_migrations.py` | Was missing, fixed | |
| Read the OpenFGA token from a file | `token_file.rs:91` | `L/governed/projected_token.py` | Same | rask reads it at each request |
| Checks, and grants as tuples | `check.rs:618`, `grant.rs:393` | `L/governed/{fga_reads,fga_writes}.py`, `C/api/authz/grant_authority.py` | Same | rask adds grants that end at a set time. The comparison found holes in those, now closed |
| A new project or warehouse starts without old grants | `authorizer.rs:1602`: refuses the create | `C/services/granted_creates.py` | Was missing, fixed | A create that stopped half-way left its grants, and the next create of the same id kept them, another project's included. The create now removes them first |
| Someone of its own who may fill a role | `authorizer.rs:804` | the project's security admins, `L/governed/auth/model.fga:42` | Missing | |
| Say since when a grant stands | `grant.rs:580` | none | Missing | |
| Read or write rights over a whole project | the model's `project.fga` | `modifier` on a project, `L/governed/auth/model.fga:70` | Different on purpose | rask gives reading and writing together, with the lifecycle. It gives neither alone over a whole project (ADR 0227) |
| A right to apply one label | the model's `lakekeeper_catalog_tag.fga` | none | Different on purpose | An object's owner or modifier attaches any label of its project (ADR 0211) |
| Every role in the model can be granted at a door | `grant.rs:393` | `L/governed/auth/model.fga` | Was missing, fixed | Three could not: the tagger, the security admin and the role creator |
| A right over the whole server is not given to a project's role | `lakekeeper/src/api/management/v1/grant.rs:981` | `C/api/authz/grant_authority.py` | Was missing, fixed | rask refused it at the grant doors and not at the estate administrator's tuple door. Lakekeeper refuses it where its database holds the grants, and still allows it under OpenFGA |
| Managed access: owners inside a container lose the right to grant | `api.rs:1061,1106` | `C/api/v1/endpoints/access.py` | Same | |
| Chains of roles inside roles | `lakekeeper-storage-postgres/src/role_assignment.rs:1244`, only without OpenFGA | `C/services/project_admins.py` | Was missing, fixed | OpenFGA stops resolving a long chain and the member's request failed. rask refuses a chain above ten and a ring. Lakekeeper refuses both (ten by default) only while its own database keeps the members; with OpenFGA it checks neither |
| Repair of missing or stray tuples | `reconcile.rs:174,216` | `C/services/grant_reconcile.py`, `M/services/{reconcile,rebuild}.py` | Missing | In part. Lakekeeper's is a command somebody runs, and it rebuilds every link between an object and its container. rask's maintenance reports drift every hour. It can repair leftover grants and the link of a warehouse to its project, and both repairs are off until the chart turns them on. The link of a namespace or table is not repaired, and its loss is reported only for a table that holds no grant at all |

## `lakekeeper-storage-postgres`

The catalog's database.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Governance records as rows, a change in one transaction | the crate | `C/core/rows.py`, `C/services/*`, `L/records/*` | Same | Lakekeeper's tables and commits are rows too. In rask a commit stays in the store (ADR 0230) |
| Migrations, one at a time, as their own step | `migrations/mod.rs:344` | `C/migrations`, `chart/templates/catalog-migrate.yaml` | Same | |
| Start an older program on a newer schema | `lakekeeper-bin/src/main.rs:86` (`force_start`) | `C/core/schema.py` | Was missing, fixed | The schema records the oldest image it serves. rask has no switch to override that |
| Models checked against the migrated schema | queries checked at compile time | `services/catalog/tests/test_the_row_models_declare_the_migrated_schema.py` | Was missing, fixed | |
| Database timeouts | `docs/docs/production.md:15` asks the operator to set them | `L/database.py` | Same | rask sets them on every session |
| A deadlock answered as a conflict to retry | `dbutils.rs:61` | `L/database.py` | Was missing, fixed | rask answered 500 |
| A commit whose answer was lost is not cleaned up | `dbutils.rs:14` | `L/database.py`, `C/services/granted_creates.py` | Same | |
| A record goes with its object | foreign keys, `grant.rs` | `C/migrations/versions/r0042_a_contract_goes_with_its_tables_row.py` | Was missing, fixed | A data contract set during a drop could outlive its table |
| A restored table whose name was taken meanwhile | `tabular/mod.rs:1984` | `C/api/v1/endpoints/{tables,namespaces}.py` | Was missing, fixed | rask answered "restored" and the dropped table was lost |
| Listings paged in the database | `pagination.rs` | `C/services/registries.py`, `C/services/maintenance_policies.py` | Was missing, fixed | One project's policy list read every policy of the estate |
| Limit on the length of a location | `io/src/location.rs:25` | `C/services/table_bases.py` | Was missing, fixed | A location longer than an S3 key could be registered, and each directory above it was locked in a statement of its own |
| Protection judged in the drop's own transaction | `namespace.rs:1053` | `C/services/{table_rows,namespace_fences}.py` | Was missing, fixed | A table's drop did. Its deregister and a namespace's drop read the protection first and could miss one set meanwhile |
| Emptiness judged in the drop's own transaction | `namespace.rs:1053` | `C/api/v1/endpoints/namespaces.py` | Was missing, fixed | Lance counts what a namespace holds and does not count again when it commits, so a table made meanwhile was left in no namespace. Every drop now raises a fence that a create meets |
| Advisory locks, pool metrics | `advisory_lock.rs:58`, `pool_metrics.rs:46` | `C/services/{row_locks,timer_windows}.py`, `L/database.py` | Same | The chart also refuses a release that could open more connections than Postgres allows |
| Separate database addresses for reads and writes | `lib.rs:70`, `config.rs:17` | one address, `L/database.py` | Missing | |

## `lakekeeper-secrets-kv2`

The client of an external secret store.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Log in to the secret store and read secrets | `lib.rs:174` | `L/governed/secrets.py` | Different on purpose | Lakekeeper logs in with a user name and password. A rask service uses its own Kubernetes token (ADR 0169) |

## `io`

The object store client.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Read, write, list and delete objects in batches | `s3/s3_storage.rs:1972` | `L/storage/stored_objects.py` | Same | |
| Use one spelling of a location everywhere | `location.rs`, `s3/s3_storage.rs` | `L/table_paths.py`, `L/lancekit/base_refs.py` | Was missing, fixed | With a `%` in a table's path, the check that protects a clone's source looked in the wrong place, and the files could be deleted |
| List and delete old versions of objects | `s3/s3_storage.rs:368` | `L/storage/stored_objects.py` | Was missing, fixed | A warehouse's bucket could not be emptied when the bucket keeps versions |
| Limit on parallel deletes | `delete_limit.rs:24` | `L/storage/stored_objects.py`, `M/worker.py` | Not needed | A maintenance worker runs one task at a time, and a delete sends one request of up to 1,000 keys at a time |
| Private certificate authority for the token service | not compared | `L/storage/sts.py` | Was missing, fixed | The store's client honoured it and the token exchange did not |
| Azure, Google and in-memory stores, the Iceberg bridge | `adls.rs`, `gcs.rs`, `memory.rs`, `iceberg_bridge.rs` | none | Not needed | S3 only |

## `lakekeeper-events-nats` and `lakekeeper-events-kafka`

The two message buses.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Publish to NATS | `lakekeeper-events-nats/src/lib.rs:78` | `L/events/bus.py` | Different on purpose | Lakekeeper does not wait for the bus to confirm. rask does, and signs each event |
| Start while the bus is away | `lakekeeper-events-nats/src/lib.rs:60`: refuses | `L/events/bus.py` | Different on purpose | rask starts, keeps each event with its change, and sends it once the bus is back (ADR 0230) |
| Publish to Kafka | `lakekeeper-events-kafka/src/lib.rs:28` | none | Different on purpose | NATS is the one bus (ADR 0199). A client on another bus follows the commit feed, and orders a table's events by version |

## `maintenance-rules` and `manifest`

What decides that a table needs maintenance, and the reader of Iceberg manifests.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Minimum age before a version may expire | `maintenance-rules/src/expire_snapshots.rs:21` | `M/services/{plan,expiry}.py` | Was missing, fixed | "Keep the last N versions" could remove a version a reader had just opened. This crate only judges: the program that expires Iceberg snapshots is a paid product with no public code |
| When to compact and rewrite manifests | `maintenance-rules/src/compaction.rs` | `M/services/due.py` | Different on purpose | rask reports the work, and the user's own compute does it (ADR 0162) |
| Read Iceberg manifests | `manifest` | none | Not needed | pylance reads Lance's |

## Glue, build and test crates

`iceberg-ext` holds Iceberg's wire types and has no counterpart. `audit-macros` generates the audit schema, which is the
gap above. `test-macros` gives each test a database, as `tests/postgres_fixtures.py` does.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Commands to migrate, serve and check health, and a wait for the database | `lakekeeper-bin/src/main.rs:42`, `wait_for_db.rs:10` | `C/schema.py`, `C/main.py`, `L/process/probe_server.py` | Same | |
| Memory allocator settings | `alloc/src/lib.rs:63` | `lance.allocatorEnv` in the chart | Not needed | Huge pages cost little here: 438 MB with them and 418 MB without, after 72 Lance appends and reads. rask limits the number of glibc's arenas instead |
| Integration tests | `lakekeeper-integration-tests`, `tests/` | `services/catalog/tests`, `tests/integration`, `tests/e2e-py` | Different on purpose | Lakekeeper tests Spark, Trino and other Iceberg engines on several stores and Postgres versions. rask proves Lance clients on RustFS and Postgres 19, and no other store |
| Upgrade from the last release, with data | `tests/migrations` | `.dagger/upgrade_from_previous.go` | Was missing, fixed | rask also tests the last image on the new schema, and a restore from backup |
| Tested images before a release | `.github/workflows/release.yml:290` | `.github/workflows/release.yml` | Missing | |
| How to report a vulnerability | `SECURITY.md` | none | Missing | |

## The Helm charts

Paths are relative to `charts/lakekeeper` in the charts repository.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Deployment, service, disruption budget, migration job | `templates/catalog`, `templates/db-migration.yaml:13` | `chart/templates/{services,ha,catalog-migrate}.yaml` | Same | rask's chart also renders network policies |
| Every image can come from a private registry | a value per image | `chart/templates/nats-stream-job.yaml` | Was missing, fixed | One job had a fixed image and no pull secret |
| Ingress and autoscaler | `templates/catalog/catalog-ingress.yaml`, `catalog-hpa.yaml` | `chart/templates/route.yaml`; fixed replicas | Different on purpose | The platform's Gateway is the edge (ADR 0165) |
| Bundled Postgres | subchart | none | Different on purpose | The platform's Postgres is named, not bundled (ADR 0228) |
| Bridge that lets Trino ask for permissions | `templates/catalog/opa-bridge-service.yaml` | none | Not needed | Trino reads Iceberg |
| Workers for paid table maintenance | `templates/optimize`, `templates/task-workers` | none | Not needed | See `maintenance-rules` |

## The operator

Lakekeeper's operator runs the catalog. rask's declares what is in it.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Run the catalog: deployment, services, migration | `internal/controller/lakekeeper_controller.go:226,425,537` | none | Different on purpose | Helm and Argo CD do this (ADR 0235) |
| Claim the first administrator | `internal/controller/lakekeeper_controller.go:702` | the chart's declaration | Different on purpose | See the management API above |
| Read secrets | `internal/controller/lakekeeper_controller.go:86`, cluster-wide | none | Different on purpose | rask's operator has no right to read a secret (ADR 0235) |
| Rights in the cluster | `internal/controller/lakekeeper_controller.go:84`: deployments, services and jobs in every namespace | `operator/charts/rask-operator/templates/rbac.yaml` | Different on purpose | rask's operator starts no workload. It may touch its own resources, their events and its lease, and only in the namespaces it watches (ADR 0235) |
| Say on the resource what is wrong | `internal/controller/lakekeeper_controller.go:52` | `operator/internal/controller/declaration.go:35` | Same | rask's gives a reason, with the catalog's own words when it refused the change |
| Show a refused resource in Argo CD, and raise an alert | none | none | Missing | Argo CD judges only the kinds it has a health check for |
| Say that the catalog has stopped answering | `internal/controller/lakekeeper_controller.go:723`, only until the first administrator is claimed | `operator/internal/controller/declaration.go:238` | Missing | A ready resource stays ready on purpose, so that those that depend on it do not stop. Only the operator's log says that nothing is being checked |
| Correct a change made behind its back | `internal/controller/lakekeeper_controller.go:1511`, at once | `operator/internal/controller/declaration.go:221`, every 5 to 6 minutes | Different on purpose | Kubernetes reports a changed deployment. The catalog does not report a changed warehouse, so rask's operator reads it again, and says what differed before it corrects it (ADR 0235) |
| Delete a resource | `internal/controller/lakekeeper_controller.go:325` | `operator/internal/controller/declaration.go:327` | Different on purpose | Lakekeeper's lets go at once. rask's waits until the catalog has released or deleted the object, and until nothing else names it. By default the data stays (ADR 0235) |
| Delete a tenant's Kubernetes namespace | cluster-wide rights, so the question does not arise | `docs/OPERATORS.md` § 2 covers only the whole estate | Missing | |
| Take over when a copy stops | `cmd/main.go:186`, one copy | `operator/internal/app/app.go`, two copies | Same | |
| Metrics, traces and logs | `cmd/main.go`, metrics that are fetched from it | `operator/internal/telemetry/telemetry.go` | Different on purpose | rask's sends all three to the platform's gateway, as its services do (ADR 0215) |
| Publish a release | `.github/workflows/docker.yml`, an image on each push to `main`; its chart is not published | `.dagger/release.go` | Same | rask publishes on a version tag: the image and both charts, signed, with a list of what the image contains |

rask's operator declares projects, warehouses, roles and grants, which Lakekeeper's does not. Lakekeeper's Terraform
provider does that, and has its own section below. Two faults found in rask's operator are corrected: a grant could
outlive its deleted declaration, and the operator could not run under the lakehouse's network policies.

rask's operator should not run the catalog too. The chart already migrates the database before new pods start and
refuses a release older than the schema allows. An operator would need rights over workloads and secrets for that, and
would write to the same objects as Argo CD.

## The console

Lakekeeper's paths are relative to `src/components` of its `console-components` repository, and `W/` is rask's
`frontend/console/src/lib/`.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Preview a table's rows | `TablePreview.vue:76` | `W/data/TablePreview.svelte` | Was missing, fixed | A table whose rows average more than about 330 KB could not be previewed, and the page said the catalog had not answered. It now asks again for as many rows as fit in one answer, and shows any other refusal in the catalog's own words |
| Preview an older version, or chosen columns | `TablePreview.vue:84,101`, by branch and version | none | Missing | |
| Everything one person holds, and take it all away | `PrincipalGrantsPanel.vue:16,117` | `DELETE /management/v1/access/principals/{principal}`, no page | Missing | Lakekeeper's page answers "not available" when OpenFGA is its authorizer |
| Open a person on the access page | `UserManager.vue:118` | `W/access/Inspector.svelte` | Was missing, fixed | The page said that nothing was stored for a person who did hold a grant |
| List the tables of a project | by namespace, `NamespaceContents.vue` | `W/data/TableRegistry.svelte` | Was missing, fixed | The page read every table its reader may see and picked out the project's in the browser. It now asks the catalog for the tables of the project's warehouses only |
| Give a person a token for a script | `AppBar.vue:166`, `TokenDialog.vue` | `W/data/ConnectSnippets.svelte` only names it | Missing | |
| List the events the bus refused | none | `W/home/NeedsAttention.svelte` only counts them | Missing | |
| Smaller controls: test storage again, days to undo a drop, protection, move or register a table, counts over time, CSV | `WarehouseAddDialog.vue:347`, `EntitySettingsDialog.vue`, `MoveTabularDialog.vue`, `TableRegister.vue`, `HomeStatistics.vue` | the doors only | Missing | Only a table's protection has a control in rask |
| Versions, branches, tags and going back to a version | `TableVersioningVisualization.vue:177` | `W/data/{TableHistory,TableRefs,CommitPanel}.svelte` | Same | rask also shows who made a version and in which run, and can restore a deleted branch |
| Compare two versions | `SnapshotCompare.vue` | `W/data/table-detail/SchemaDiff.svelte` | Same | Lakekeeper compares the figures of two versions, rask their schemas |
| Find a table by name | `WarehousesNavigationTree.vue:756` | `W/search/TablePalette.svelte` | Same | Lakekeeper also lets a person pin objects |
| Restore what was dropped | `NamespaceContents.vue:115` | `W/data/WarehouseTrash.svelte` | Same | |
| Who has access to an object, and through what | `GrantsReviewPanel.vue`, `PermissionMatrixDialog.vue` | `W/access/grants-panel` | Same | |
| Code to connect from an engine | `ComputeConnectPanel.vue:339` | `W/data/connect.ts` | Same | Lakekeeper writes the person's token into the snippet. rask's reads it from the environment |
| Keep the tokens | `src/stores/user.ts:77`, in browser storage | `W/auth.svelte.ts`, in memory | Different on purpose | A token kept in memory ends with the page. A reload signs the person in again |
| Run SQL in the browser | `SqlExplorer.vue` | none | Different on purpose | Queries run on the user's own compute (ADR 0154) |
| Browse, upload and delete files in the bucket | `StorageExplorer.vue` | none | Different on purpose | A file changed past the catalog is neither judged nor announced |
| Charts of requests by status | `HomeStatistics.vue:82` | none | Different on purpose | The platform's telemetry store holds them (ADR 0215) |
| Run, move or cancel background jobs, and see past attempts | `TaskManager.vue:226`, `TaskDetails.vue:229` | `W/data/table-detail/{TableHealth,GarbageCollection}.svelte` | Different on purpose | rask shows the last pass and what is due (ADR 0230). Compaction and indexing run on the user's compute (ADR 0162) |
| Pages another application can reuse | the whole repository is such a library | none | Different on purpose | Code with one user stays with that user (ADR 0201) |

## The Terraform provider

rask needs no Terraform provider of its own. Its operator declares the same objects from git, and a team without
access to the cluster only needs to commit a file. A provider would hold a powerful credential outside the cluster,
and would compete with the operator over the same objects.

Terraform is a tool that creates what a file describes when somebody runs it, and its provider is the part that knows
Lakekeeper. Lakekeeper calls its own a preview that is not ready for production. Its paths are relative to
`internal/provider`.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Declare projects, warehouses, roles and grants | `resource_{project,warehouse,role}.go`, `assignment_resource.go` | `operator/api/v1alpha1` | Same | On a namespace the provider grants to roles only. rask's operator also grants to people |
| Take over an object that already exists | `resource_warehouse.go:367` | `adopt: true` on the resource | Same | |
| Correct what was changed by hand | when somebody runs Terraform | the operator, every 5 to 6 minutes | Different on purpose | Nobody has to run a command. The catalog also refuses a hand change of what git declares (ADR 0235) |
| Who may hand out access in a warehouse (managed access) | `resource_warehouse.go:146,311` | `POST /management/v1/warehouse/{id}/managed-access/set`, by hand | Missing | |
| A project's maintenance policy | none | `POST /management/v1/project/{id}/policy/set`, by hand | Missing | Found while listing what git cannot declare in rask |
| Namespaces, roles inside roles, label definitions | `resource_namespace.go`, `resource_role_role_assignment.go`; no labels | the doors, by hand | Missing | |
| A bucket the platform makes itself | `warehouse/storage_profile_schema.go:71` | `C/services/warehouses.py`, `provision_bucket` | Was missing, fixed | rask takes a bucket that carries the tag `rask.warehouse=<warehouse id>`, with no step by hand. `docs/OPERATORS.md` said an administrator had to adopt it first |
| Send the same request again | `assignment_resource.go:317` sends nothing | the catalog's doors | Was missing, fixed | A repeated grant, policy, contract, protection or managed access was announced as a new change, so a person could be told twice |
| Storage address and keys of a warehouse | `warehouse/storage_profile_schema.go` | none | Different on purpose | rask has one store for the estate and holds no key to it (ADR 0170) |
| Rights over the whole server | `resource_server_{user,role}_assignment.go` | `auth.bootstrapAdmin` in the chart, `C/api/declaration_converge.py` | Different on purpose | The estate's own grants belong to the chart, so the operator cannot give itself rights (ADR 0235) |
| Tables | `resource_generic_table.go:139`, `resource_table_protection.go` | none | Different on purpose | Tables belong to the pipelines that write them (ADR 0235). In Lakekeeper's, a changed description replaces the table |
| Sign in | `provider.go:89`: a client secret, a fixed token or a pod's token | the operator's pod token | Different on purpose | The operator holds no secret (ADR 0235) |
| People created before they sign in | `resource_user.go` | none | Not needed | A grant names a person by provider and user id, before or after they first sign in |
| Look up existing objects | 21 files `datasource_*.go` | `GET` doors, `kubectl get` | Not needed | They feed other Terraform files |

## The client libraries

rask needs no client library of its own. The stock Lance clients, pylance and LanceDB, reach its tables, commit through
the catalog and renew their store credentials by themselves. What is missing is instructions. Lakekeeper wrote a library
because its catalog keeps Lance tables behind an API of its own, which no stock client speaks.

`P/` is `python/src/pylakekeeper/` of Lakekeeper's client repository. What the stock clients do was measured with
pylance 15.0.0 and LanceDB 0.42.1 against the real catalog, on a stand-in for the store.

| What it does | Lakekeeper (file) | rask (file or door) | Verdict | Why, or what came of it |
| --- | --- | --- | --- | --- |
| Create, open, list and drop Lance tables | `P/generic_tables.py:54` | the Lance Namespace doors | Different on purpose | rask speaks the Lance specification, so the stock client is the client. pylance has 51 of its 54 operations (`lance_docs/PROVENANCE.md`) |
| Write to a table | `python/examples/generic_tables_lance.py:91`, straight to the store | `C/services/managed_versions.py` | Different on purpose | rask judges and announces every commit (ADR 0157). Lakekeeper's catalog does not see the write |
| Keep store credentials fresh during a long write | `P/lance.py:16`: the end time is dropped | the credential carries `expires_at_millis` | Not needed | Lance renews it. A write of 60 seconds used three credentials in turn, and none was refused |
| Keep a long job signed in | `P/auth.py:67` | `docs/MAINTENANCE-JOBS.md`, `scripts/maintain_due_tables.py` | Was missing, fixed | The page and its script signed in once, so a job that outlived its token lost its commit. pylance can ask for a new token before each request |
| Sign a person in from a terminal or notebook | `P/auth.py:290,487` | none | Missing | Open together with the console's token, in the table above |
| Name the run behind a write | none | `x-rask-run-id` and three more headers, `C/core/run_context.py` | Was missing, fixed | The API document did not declare them, so a client generated from it could not send them |
| Name the run of a stock commit in headers | none | only inside the commit, `C/core/run_context.py` | Missing | pylance's `write_dataset` can put it there. LanceDB's `add` cannot |
| Say what to change when a first commit is refused | none | `C/services/managed_versions.py`, `_refuse_changed_invariants` | Was missing, fixed | A table must be created with `enable_stable_row_ids=True`. The refusal described the rule and did not name the option |
| Examples to copy | `python/examples` | none | Missing | Lance reports a commit the catalog refused as "may or may not have been applied", so a reader needs help to find the reason |
| Operation names in the API document | none | `docs/catalog-openapi.json` | Missing | |
| Errors a program can tell apart | `P/errors.py:24` | `L/problems` | Same | pylance raises the Lance specification's error types with the catalog's words. LanceDB gives most of them as one plain error |
| Private certificate authority | none | the stock clients' `tls.ssl_ca_cert` | Not needed | |
| Java and Spark | `java/core`, `java/spark` | none | Different on purpose | rask ships no library in any language. Nobody has tried rask from Java or Spark |
| Files beside a table, and memory for agents | `P/objects.py`, `P/agents` | none | Different on purpose | Binary data is a column of a governed table in rask, and an agent's memory is an application's |

## What rask has that Lakekeeper does not

- Every commit to a Lance table is judged before it lands: its schema, its files, its data contract and its run.
- A credential fits one table's layout, and a warehouse's storage is refused if it does not honour conditional writes.
- A bucket is marked as one warehouse's, and nobody else can claim it.
- Events are written with the change, signed, sent until confirmed, and can be read again from a feed.
- Provenance: which run and which inputs made each version. An erasure stays open until every table derived from the
  erased one has an obligation of its own (ADR 0178).
- Tenants, roles and grants that the cluster itself keeps as git declares them. Lakekeeper's Terraform provider corrects
  them only when somebody runs it.
- Grants that end at a set time.
- A revoked right holds at the next request, because checks ask OpenFGA for its freshest answer and no row is cached. A
  store credential already handed out works until it ends, after 15 minutes at the earliest.

## What nobody read

A gap in any of these would not show on this page.

The first reading missed things. A random sample of 94 behaviours of Lakekeeper found 17 with no row here, so its larger
folders were read again: about 290 behaviours, of which 127 had no row. 15 of those were gaps. They are in the tables
above now, and so is what differs on purpose. The rest matched or were not needed, and are not listed. Twelve of those,
drawn at random, were checked once more: eleven held, and the twelfth has a row now.

- Most scripts behind Lakekeeper's console. Its page templates were read, so a feature that shows only in a script
  could be missed. Whether its console shows figures per column that rask should have was not settled.
- The examples and generated documentation of the Terraform provider. Its 73 test files were skimmed.
- The notebooks and most unit tests of the client libraries, and most of their Flink example.
- The `adls` and `gcs` parts of `io`.
- The bodies of 2,113 of the 4,030 Rust tests, set aside by file or name: Iceberg, views, signing by proxy, Azure, Google,
  the caches, the task queue and features rask decided against. The other 1,917 were read. Of the 159 Python tests only
  the six Lance ones were read, so the Spark, Trino, StarRocks and pyiceberg suites were not.

The compose files, the examples and part of the operator's tests were read by name. Neither console was run, and neither
operator was made to fail: those rows come from reading the code.
