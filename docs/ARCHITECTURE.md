# Catalog architecture & status

The doc to read first. Plain-language map of **what we're building, how the pieces fit,
where we are right now, and what's next**. Skim the diagrams; read the section you need.

> 🧭 **Want what happens to a write, in order — a client writes through the catalog → the catalog announces it →
> the catalog keeps its provenance → the user's pipeline moves it on → maintenance?** Read **[`FLOW.md`](FLOW.md)**.
>
> 🔬 **Are we correct against the spec?** See the HTTP surface in [`API.md`](API.md) and the recorded spec deviations in
> **[`docs/adr/0020-feature-gap-minor-deviations-1-7-the-spec-deviation-register.md`](adr/0020-feature-gap-minor-deviations-1-7-the-spec-deviation-register.md)**.
>
> 📜 **What contract do producers and consumers actually rely on?** See **[`DATA-CONTRACT.md`](DATA-CONTRACT.md)** —
> "the Lance manifest is the schema, the version is the handshake": the storage/bus/identity
> contract, its enforcement points, what NATS does and doesn't enforce, and the Lakekeeper comparison.


---

## 1. What this is (one paragraph)

rask's catalog is a **REST catalog for Lance datasets** — a thin HTTP service (FastAPI) that
lets clients create/list/describe namespaces & tables, read/write table data (Arrow-IPC),
and does it with **authentication** (OIDC) and **fine-grained authorization** (OpenFGA,
Zanzibar-style). The actual table bytes live in object storage (S3; RustFS in development) as **Lance
datasets**; the catalog is the *control plane* that names them, locates them, hands out
scoped credentials, and decides **who may do what**. Think "Iceberg REST catalog /
Lakekeeper, but for Lance (multimodal: vectors + blobs + columns)."

---

## 2. The two planes (the single most important idea)

```
                CONTROL PLANE                          DATA PLANE
        (this service — decides + locates)     (engines — move the bytes)
   ┌─────────────────────────────────────┐   ┌──────────────────────────────┐
   │  FastAPI REST catalog                │   │  lance-ray / pylance / a job │
   │  - namespaces & tables CRUD          │   │  - read_lance / write_lance  │
   │  - describe -> location + creds      │──▶│  - add_columns (ETL)    │
   │  - OIDC authn + OpenFGA authz        │   │  - transforms / vector search│
   │  - seeds ownership tuples on create  │   │  - commits new Lance versions│
   └─────────────────────────────────────┘   └──────────────────────────────┘
                    │                                        │
                    ▼                                        ▼
        OpenFGA (tuples)  +  OIDC IdP (Dex)          Object store (S3)
                                                      Lance datasets (<warehouse root>/<table uuid>)
```

The catalog **moves no data between tables itself** (no ETL inside the API process). It authorizes, locates, records
and announces, and it governs every write in its own write path: compute is a **client** of the catalog. So moving
data between tables is the user's job, while the rules a write must satisfy are the catalog's (§6).

### Credential vending & STS — how, and why it matters for the lakehouse

A client asks for a **credential** to reach object storage directly through the spec's own parameter,
`DescribeTable` / `DeclareTable` with `vend_credentials` (`lance_docs/ns_catalog/spec.yaml`), or through rask's
extension `POST /management/v1/table/{id}/credentials?tier=read|write|maintain`, which names a tier. The spec doors
vend the tier the caller's grants allow, and a write credential reaches neither `_refs/` nor a final manifest. Two pluggable modes
(`chart` `vending.mode`; `services/catalog/src/catalog/core/vending.py`, `VendingMode`):

1. **Web identity (`WebIdentityVendor`, `web_identity`) — the default.** The catalog exchanges its OWN projected
   ServiceAccount token through the store's STS `AssumeRoleWithWebIdentity` with an **inline session policy** scoped
   to *just this table's bucket/prefix and tier* (read vs write), and gets a **short-TTL**
   `{access_key, secret_key, session_token}` named for the verified caller. The client reads/writes the bytes directly
   with that token. The catalog holds no store key at all: its own IO signs with a session the same token is exchanged
   for (ADR 0170). Works on **RustFS, Ceph RGW, AWS**.
2. **Mode B (`ModeBVendor`, `mode_b`).** No credential is vended; the client uses the catalog's server-mediated
   Arrow-IPC endpoints. Backend-agnostic; nothing is delegated.

In either mode the catalog vends no client a credential for a table with a classified column, its owner included: no store
policy can leave a column out of a file (ADR 0148). Its rows are read and written through the catalog's endpoints.

Under web identity `DescribeTable` and `DeclareTable` still name the store (its address and region) in every answer that
holds no key. A Lance client that is not told the store asks AWS for the bucket and reports it missing.

**Why STS is the right default for a *governed* lakehouse:**

- **Least privilege, per table.** The session policy means a token minted for `acme$silver$features`
  can't touch `acme$gold$revenue`. The OpenFGA decision (`can_read_data` / `can_write_data`) is
  **projected onto the storage layer**, so authorization still holds on the direct-I/O fast path —
  not just at the API.
- **Short-lived.** Tokens expire in minutes (`expires_at_millis`); a leaked one has a small,
  bounded blast radius instead of being a standing key. The store does not ask the catalog, so a token handed out before
  a grant was taken back works until it expires, at most `vending.ttlSeconds` (900 s, the shortest STS allows); the
  catalog refuses the next one at once.
- **No durable secrets on compute.** A client's jobs never hold long-lived storage keys — they
  get a fresh scoped token per table and authenticate to the catalog with **workload identity**.
- **Direct I/O, no proxy bottleneck.** Bytes flow client ↔ storage (not through the catalog), so
  the catalog stays a thin control plane while large **multimodal** reads/writes scale on the engine.
- **One identity, three axes.** A table's uuid, minted by the catalog and kept across a rename (ADR 0173), gates
  *who-may* (OpenFGA `table:<uuid>`), *which token* (the vended STS creds, scoped to `<root>/<uuid>`), and
  *what-changed* (Lance versions + lineage keyed by it). Its name is how every door is addressed.

---

## 3. Component map

```mermaid
flowchart LR
  C[Client / a user's pipeline / curl] -->|Bearer token| API[rask-catalog]
  API -->|requests that read<br/>or rewrite rows| ROWS[rask-catalog-rows]
  API --> USES
  ROWS --> USES
  subgraph USES[What both Deployments call]
    DEX[(OIDC IdP, Dex in dev:<br/>verify JWT via JWKS)]
    FGA[(OpenFGA:<br/>check can_* / write tuples)]
    PG[(Postgres:<br/>governance records, provenance)]
    OS[(Object store, S3, through pylance:<br/>each table under its uuid)]
  end
```

Code layout (where each concern lives). The catalog service is a uv workspace member, so its
package sits under `services/catalog/src/catalog/`, layered into `api/` (routes/deps/security),
`core/` (config + infra), and `services/` (business logic). The cross-service modules
(`secrets`, `fga`, `oidc`, `audit`, `problems`) live in the **`lakehouse`** library, and every service
imports them as `from lakehouse.X` (the governed subset under `lakehouse.governed`); only catalog and
maintenance import it:

| Path | Responsibility |
|---|---|
| `services/catalog/src/catalog/main.py` (entrypoint `catalog.main:app`) | App lifespan: build OIDC verifier + OpenFGA client into `app.state`, graceful shutdown |
| `services/catalog/src/catalog/api/security.py` | **Authn** — verify the OIDC token → `CurrentToken` (or fail closed) |
| `services/catalog/src/catalog/api/authz/` | **Authz**, one module per job — `route_guard.authorize` (router-level pre-op `can_*` check) **and** `object_grants.seed_ownership` (post-create grant). The op→`can_*` map (`rungs`) is the only policy logic in the app. |
| `packages/lakehouse/src/lakehouse/governed/fga_*.py` | The shared OpenFGA seam, one module per job: `fga_reads` (`check`/`batch_check`/`list_objects`/`list_users`/`expand_tree`/tuple reads), `fga_writes` (`write_tuples`/`grant_on_create`/revokes/edge moves, audited per tuple), `fga_ids` (user and object ids), `fga_model` (the model as data, `hierarchy_edge_tuples`), `fga_resilience` (retry, circuit, fail-closed), `fga_provision` (store, model, client) |
| `packages/lakehouse/src/lakehouse/governed/auth/model.fga` / `model.json` / `model.fga.yaml` | The authorization **model** (DSL, the JSON the app loads, and the model tests) — the model owns the privilege math |
| `services/catalog/src/catalog/api/v1/endpoints/*` | Thin HTTP handlers → `core.native`/`services.tables` for the backend, `object_grants.seed_ownership` for grants |
| `services/catalog/src/catalog/core/native.py`, `tables/` | Call pylance (run in a threadpool — it's blocking) |
| `services/catalog/src/catalog/core/config.py` | `pydantic-settings` (env-driven config) |

---

## 4. Request lifecycle (what happens on every call)

```
HTTP request
  │
  ├─ A row door's request is passed on whole to the rows pods, which do everything below  (catalog/api/row_doors.py, ADR 0239)
  │
  ├─ 1. Authn  (catalog/api/security.py)
  │      verify the OIDC JWT (signature via JWKS, iss/aud/exp, alg allowlist).
  │      → CurrentToken (the caller's sub) or 401. Fail closed if verifier missing → 503.
  │
  ├─ 2. Authz  (catalog/api/authz/route_guard.py, `authorize` — a router-level dependency)
  │      derive (object, can_* relation) from the route, e.g.
  │        describe table  -> check can_get_metadata on table:<uuid>
  │        insert  table   -> check can_write_data   on table:<uuid>
  │        drop    table   -> check can_drop         on table:<uuid>   (modifier tier)
  │        create  table   -> check can_create_table on the PARENT    (create-on-parent)
  │      OpenFGA says yes/no. No → 403. OpenFGA down → 503 (never silent allow).
  │
  ├─ 2b. Overwrite gate  (create mode=Overwrite of an EXISTING table, in the create handler)
  │      Overwrite is spec-defined as drop+recreate, so it ADDITIONALLY requires modifier-tier
  │      can_drop on the existing table — BEFORE the destructive write. Without it a mere
  │      namespace writer could overwrite (destroy) another user's table's rows.
  │
  ├─ 3. Handler  (catalog/api/v1/endpoints/*)
  │      run the pylance backend op in a threadpool (it's blocking I/O).
  │
  ├─ 4. Seed  (only on create — object_grants.seed_ownership)
  │      write owner + parent tuples for the new object so the creator keeps access
  │      and the new object inherits the cascade. No-op when FGA is off/unauthenticated.
  │
  └─ 4b. Revoke  (a destructive table drop or a deregister — object_grants.revoke_ownership; a dropped
         namespace and its subtree — object_grants.end_removed_subtree)
         delete EVERY tuple on the removed object's uuid. Every grant is held by the uuid the
         catalog minted (ADR 0173 §8), which no later object holds, so a re-created name
         inherits nothing either way: the revoke keeps the store from holding grants on
         nothing. A recoverable drop revokes nothing (its owner must be able to undrop it); once
         maintenance's purge has deleted the bytes, it asks the catalog to end the trash record
         (DELETE /management/v1/trash/{kind}/{uuid}) and the catalog revokes then. A
         rename writes no tuple but a moved parent edge, and an Overwrite keeps every grant.
```

**Why two authz touch-points?** Step 2 is the *pre-op check* ("may you?"). Step 4 is the
*post-create grant* ("you made it, you own it; link it into the tree"). Step 4b is the
*revoke-on-removal* (a destructive removal clears the grants its uuid held). All live in
`catalog/api/authz/` so all request-time authz policy is in one package.

---

## 5. The authorization model (OpenFGA)

### What exists today (P0 — shipped & tested)

```
estate                       (the root the estate admin's rungs are held on)
project                      (the tenant: admins, members, roles, label definitions)
  └── warehouse              (one bucket; its id is the first segment of every name in it: acme)
        └── namespace        (self-nesting: acme$bronze, acme$bronze$domain1, …)
              └── table      (acme$bronze$images; held by its uuid, `table:<uuid>`)

types:   user, role, revision, tuple_migration, estate, project, warehouse, namespace, table, classification, materialized_view
subjects: user:<sub>  AND  role:<name>#assignee   (grant a team/role, not just a person)
rungs:   owner ⊇ modifier ⊇ writer ⊇ reader ⊇ describer   (concentric; cascade DOWN via `parent`)
actions: can_get_metadata, can_read_data, can_write_data, can_drop, can_deregister,
         can_delete, can_create_table, can_create_namespace, …   (the app checks THESE)
```

- **Concentric**: an `owner` is automatically a `modifier`, a `writer`, a `reader` and a `describer`. `describer`
  sees an object and reads no row; `modifier` runs its lifecycle and hands out no access (ADR 0227).
- **Cascade**: a grant on a namespace flows to its nested namespaces and tables via the
  `parent` edge (which `seed_ownership` writes on create).
- **Roles as subjects**: `role:data_eng#assignee` can be granted a rung on any object;
  add people to the role and they all inherit it. A team is a role: the model has no `team` type.
- **`can_*` actions**: the app never checks a raw rung (`owner`, `writer`, `reader`, …); it checks an action
  like `can_write_data`, and the *model* decides that reduces to the writer rung. Move the
  policy in the model, not the code.

The model is in three kept-in-sync files: `model.fga` (human DSL, source of truth),
`model.json` (what the app loads into OpenFGA), `model.fga.yaml` (model tests over a
scenario whose namespaces are named bronze/silver/gold, with ingestion/data_engineer/analyst roles).

### Rungs beside the ladder

`creator`, on a warehouse or a namespace, creates tables and namespaces there and reads no table it did not make.
`registrar`, on a warehouse, registers files that already lie in its bucket as tables, in a namespace its holder may
modify; alone it shows and does nothing.
`tagger` creates and moves a table's tags (`can_create_tag`, `can_update_tag`), which a modifier may also do. What the
console shows each caller is in [`AUTHZ.md`](AUTHZ.md).

---

## 6. Write governance: the run rule and labels

How data is layered is the user's choice, and the platform has no layering vocabulary: nothing reads a tier
([ADR 0211](adr/0211-labels-a-project-defines-replace-tiers-and-the-run-rule-stands-alone.md)). Two opt-in seams
govern what a project chooses to:

- **The run rule.** A namespace MAY declare `rask.requires_run = "true"`, once at create, by its project's admin (the
  estate admin where no project owns it); every namespace beneath it is bound by it, and nothing reads it from a name.
  Under it, a write that adds data names its run and its inputs, and `update`, `add_columns`, `register` and a rename
  in from a namespace outside the rule are refused.
- **Labels.** A project's admin defines its labels (a name, a scope, a kind: marker, free text or enumerated values),
  and an object's owner or a modifier attaches them to tables and namespaces. A project that layers bronze → silver → gold defines
  that as an enumerated label. Labels classify and authorize nothing.

Datasets are **Lance tables**, one bucket per warehouse, and a table the catalog makes lives at
`<warehouse root>/<table uuid>`, so both seams are catalog records, never a path prefix (ADR 0173 §5; authz and
physical storage are independent axes).

An example pipeline whose project layers its data in three namespaces, the derived two under the run rule:

```mermaid
flowchart LR
  SRC[an external source] --> P0[the user's ingest job]
  P0 -->|namespace doors, via catalog| B[raw tables]
  B -->|read new versions| P1[the user's pipeline: transform]
  P1 -->|namespace doors, via catalog| S[cleaned tables, run rule]
  S --> P2[the user's pipeline: aggregate] -->|namespace doors, via catalog| G[reported tables, run rule]
  CAT[catalog write path: permission, run rule, data contract, provenance] -. governs .- B & S & G
```

**Moving data between tables is the user's pipeline, on its own compute; the rules a write must satisfy are the
catalog's**, applied in its write path so no writer can bypass them
([ADR 0155](adr/0155-the-medallion-is-tier-governance-in-the-catalog.md),
[ADR 0156](adr/0156-the-audit-grilling-amends-0155.md)). A pipeline authenticates → `describe`s its input
[authz `can_read_data` + location/creds] → reads → transforms → `create`/`insert`s the next table
[authz `can_create_table`/`can_write_data`] → a new Lance version is committed, the catalog records its run and inputs as
provenance and announces it on the commit topic. A write under the run rule must name its run and its inputs, and a commit keeps the columns the table's
data contract names. A pipeline marks the version it vetted with a tag of its own. What the catalog enforces is in
[`WRITE-GOVERNANCE.md`](WRITE-GOVERNANCE.md).

---

## 7. Where we are right now (status)

| Capability | Status |
|---|---|
| Control plane: namespaces/tables CRUD, `describe` → location + creds | ✅ done |
| Data plane (single-table): insert/append, merge_insert, update, delete, query, count, add_columns | ✅ done |
| Authn (OIDC, PyJWT, JWKS, alg allowlist, fail-closed) | ✅ done |
| Authz (OpenFGA, `can_*` per op, concentric + parent cascade, roles-as-subjects) | ✅ done, e2e-verified |
| Post-create ownership seeding (single `seed_ownership` helper) | ✅ done |
| Resilience (retry + fail-closed incl. transport errors; one retry layer; bounded) | ✅ done |
| Authorization model + tests (persona roles, the tagger rung) | ✅ done (model + `model.fga.yaml`) |
| Data movement between tables | the user's pipeline, on its own compute ([ADR 0155](adr/0155-the-medallion-is-tier-governance-in-the-catalog.md)); the catalog judges every write (the run rule where a namespace declares it, and the table's data contract) ([`WRITE-GOVERNANCE.md`](WRITE-GOVERNANCE.md)) |
| `project` type + governance (roles × projects × namespaces) | ✅ modeled (`model.fga`: project/role/warehouse) + fga-tested |
| Orchestration | the lakehouse runs none ([ADR 0154](adr/0154-the-lakehouse-runs-no-ingest-and-no-workflow-engine.md)); maintenance runs a NATS work queue with message schedules (each table's pass, the hourly audit, the daily scan; ADR 0198), the catalog's nine ticks (`catalog/api/timers.py`) are fixed timers in its own process, each run on one replica at a time under the timer's lock on the catalog's database and each window claimed in its row (`catalog.services.timer_windows`), and NATS JetStream, the one bus (ADR 0199), carries the internal events |
| Lineage (the catalog's provenance rows, its upstream, downstream and version-provenance doors, the commit feed; the graph tool is a client's) | ✅ built & deployed, every answer judged per table (see §9, `docs/LINEAGE.md`, ADR 0231) |
| OTel observability (OTel Collector + GreptimeDB + Perses) | ✅ built, deployed, `make e2e-observability`-verified |

---

## 8. "Commit auth" — what it is and how it's already handled

A **commit** here = writing a new Lance version (append/merge/update/delete, through a catalog door or a stock
client's `CreateTableVersion`). In a governed catalog you want a commit to be **(a) authorized,
(b) audited, (c) lineage-tracked** — three *different* things:

| Concern | Question | Who answers it | Status |
|---|---|---|---|
| **(a) Authorization** | "May this caller commit to this table?" | **OpenFGA** — `authorize` checks the door's own action on the table before the handler runs: `can_write_data` for a write, `can_create_version` for a stock client's commit | ✅ already wired |
| **(b) Audit trail** | "What versions exist; what changed?" | **Lance versioning** — every commit is an immutable, time-travelable version | ✅ free from the format |
| **(c) Lineage** | "Where did this data come from?" | **OpenLineage** (emit on commit) → the catalog's provenance rows and commit feed; a client's graph tool follows the feed | ✅ built & deployed (see §9 + `docs/LINEAGE.md`) |

So **commit auth already exists**: committing goes through the same `authorize` dependency that gates every write,
on `table:<uuid>`. A stock client commits through the spec's `CreateTableVersion`: the
catalog answers `managed_versioning=true`, judges the staged version (the operation's rung, file versions, bases,
footers, the primary key, protected columns) and finalizes it (ADR 0157, LH-471 #597). Under the run rule a commit
names its run and its inputs, in the spec `Context` headers on the catalog's own write doors or as `rask.*` transaction
properties in a stock client's staged manifest; the catalog checks `can_read_data` on each input, stamps the run into
the commit, and records the inputs as provenance rows in the transaction that owes the commit's announcement (ADR 0156 C2,
LH-225 #180, ADR 0231;
`catalog/core/run_context.py`, `catalog/core/write_judge.py`). `docs/WRITE-GOVERNANCE.md` tracks each rule.

---

## 9. Lineage (OpenLineage) — a *separate* axis

Lineage is provenance, not access control:

- **OpenLineage** = an open standard for emitting "a job *run* read inputs X, wrote outputs Y" events. A user's
  pipeline emits its own runs; the catalog emits an event for every write it commits, and under the run rule ADR 0156
  makes naming the run and inputs mandatory.
- **Backend** = where events land. The catalog keeps provenance as rows of its own database and serves the commit feed
  (ADR 0231). The full lineage graph is bring-your-own (Marquez, DataHub, OpenMetadata): a client's tool, which follows
  the commit feed with an account of its own; the lakehouse holds no credential to it.

How it relates to commit auth: **complementary, not the same.** On a governed commit: OpenFGA says *may you*
(authz), Lance records *a new version* (audit), OpenLineage records *derived-from bronze@v3* (lineage).

```
commit  ──▶  OpenFGA check (may you?)        ← access control      [done]
        ──▶  Lance new version (what/when)   ← audit trail         [free]
        ──▶  OpenLineage event (from where?) ← provenance feed     [built]
```

**The catalog keeps provenance, the graph is bring-your-own** ([ADR 0231](adr/0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md)).
With each commit it announces, the catalog writes the run, job, author, table, ref and version, and each input table at
its version, as rows of its database (`rask.provenance`, `rask.provenance_links`), and keeps every input a door declared
before a commit (`rask.provenance_declared`), which erasure walks. A table's upstream and downstream
(`GET /management/v1/table/{id}/upstream`, `/downstream`) and the run behind one version (`/provenance`) are answered
from those rows, every table judged on `can_get_metadata`. The lakehouse takes no lineage claim from outside and
forwards nothing: a client's lineage tool follows the commit feed. The lakehouse's own emitters build the standard wire form without
the official `openlineage-python` client, which the image's import gate refuses; `tests/unit/test_openlineage_spec_conformance.py`
holds what they emit to the vendored 2-0-2 schema and to the client's facet versions. A client's producer uses any OpenLineage client.
Full design + API in [`docs/LINEAGE.md`](LINEAGE.md).

---

## 10. How to run / verify (dev)

```bash
# the offline suites, then lint and type-check at the locked versions
make test
uv run ruff check . && uv run ty check

# the governed stack end-to-end (Dagger services: catalog + Dex + OpenFGA + Postgres + RustFS)
make governance-chain           # = dagger call governance-chain: anon 401 → alice's creates seed her tuples → an outsider is refused
```

Config is env-driven and estate-wide — ONE name per setting, declared once in
`packages/lakehouse/src/lakehouse/governed/settings.py`: `RASK_OIDC_ENABLED`, `RASK_FGA_ENABLED`,
`RASK_FGA_API_URL`, `RASK_FGA_TIMEOUT_SECONDS`, etc.

---

## 11. Glossary

- **Control plane / data plane** — decide+locate (this service) vs move bytes (engines).
- **Namespace** — a logical container, a record in the catalog, never a path prefix; it may declare the *run rule*.
- **Table / dataset** — a Lance dataset (versioned); a table the catalog makes lives at `<warehouse root>/<table uuid>`,
  a registered one where its registrar put it (ADR 0173 §5).
- **Tuple** — an OpenFGA fact, e.g. `user:dex~alice owner table:<uuid>`: a table's or namespace's grants are held by the uuid the catalog minted for it, never by its name (ADR 0173 §8).
- **`can_*` relation** — an action permission the app checks (model maps it to a rung).
- **Concentric** — owner ⊇ modifier ⊇ writer ⊇ reader ⊇ describer.
- **Cascade** — a grant flows down the hierarchy (project → warehouse → namespace → table), through each object's
  `project` or `parent` edge.
- **Create-on-parent** — creating a child is authorized against its parent.
- **Credential vending** — the catalog returns scoped storage creds per table (`describe` with `vend_credentials`).
- **Run rule** — `rask.requires_run = "true"`, which a namespace may declare at create and which binds every namespace
  beneath it; under it a write that adds data names its run and inputs. A namespace that declares none, under none
  that does, has no run rule.
- **Label** — a classification a project defines and an object's owner or a modifier attaches to a table or namespace; it authorizes
  nothing.
