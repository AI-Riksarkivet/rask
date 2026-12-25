---
name: rask-architecture
description: "Where new code belongs in the rask workspace: the language-pure planes (Python `packages/` + `services/`, the `frontend/` bun root holding the console, the Go module `operator/`) and the entrypoint contract (the one app factory, `build_service_app`, with an injectable lifespan). Use when adding, moving or deleting a workspace member, service, frontend dependency or deployable; editing a `pyproject.toml`, the root `uv.lock`, or a uv/bun workspace glob; wiring a service entrypoint; or when newly added code won't resolve — ModuleNotFoundError, a `uv sync` workspace error, or a package `bun install` silently skipped."
---

# rask architecture (workspace planes + composition)

The single most rask-specific thing to get right: **which plane a package lives in, and how entrypoints compose
packages**. Get this wrong and uv/bun resolution breaks (loudly for uv, *silently* for bun) or you smear a domain
across layers. Defers Python idioms to `writing-python`, FastAPI routing to `fastapi`, container builds to
`dockerfile`.

This repository holds **the lakehouse and its console, nothing else** (owner, 2026-11-04; XC-192). Every other client —
flows, compute, the annotator, the viewer and search, table-maintenance, the sealed runners, their zones and kits —
lives outside it, recovered from git history at `64ef118a9` when it moves to a repository of its own.

> **There is no `projects/` layer.** Deployables are ordinary workspace members built by `.docker/<name>.dockerfile`
> running `uv sync --frozen --package <name>` against the **root** `uv.lock`. Never recreate per-deployable pyprojects
> or per-deployable locks.

## When to use

- Adding, moving or deleting a workspace member (`packages/*`, `services/*`, or anything under `frontend/`).
- Wiring a new HTTP service entrypoint or editing one.
- Editing any `pyproject.toml` `members`/`dependencies`, or `frontend/package.json` `workspaces`.
- "ModuleNotFoundError" / uv won't resolve a first-party import after you added code.
- Deciding where new code belongs: reusable lib, runnable component, or deployable.

## The planes — one language per plane

The tree is split by **language first**, then by layer. Each globbed directory is single-language; that is what makes
the globs safe (see the invariants).

| Plane | Path | Rule | Has entrypoints? |
| --- | --- | --- | --- |
| **Python packages** | `packages/<name>` | reusable Python libraries | **No** |
| **Python services** | `services/<name>` | runnable Python: the lakehouse's HTTP services | Yes |
| **JS/TS frontend** | `frontend/` | its own **bun workspace root** (own `package.json`, `bun.lock`, `knip.json`, `.oxlintrc.json`, `.oxfmtrc.json`, `patches/`, `assets/`); no Turborepo, plain bun scripts | — |
| ↳ the app | `frontend/console` | the console, the lakehouse's own UI: one SvelteKit single-page app (`rask-frontend`) | Yes |
| ↳ the design system | `@ui-kit/core`, a dependency from the `ui` repository pinned to a commit (ADR 0223) | changed in that repository, never here | **No** |
| **Go** | `operator/` | the rask operator, its own Go module (ADR 0235) | Yes |
| **scripts** | `scripts/` | ALL dev/ops scripts, shell **and** python, flat | one-shot, **not** a workspace member |

**Python packages** (1): `lakehouse` (`packages/lakehouse`, ADR 0195), the lakehouse's one library, which only its
own services import and no client: the lance-plane app factory (`service_app`, ADR 0224) and what it installs (exceptions, the
request's trace (ADR 0209), logging, the probes and the drain, the body cap), the auth plane (`governed`), the naming and
the input and credential guards, the records and registries the catalog's database holds (`records`, ADR 0230), the Lance primitives more than one service reads Lance through (`lancekit`), the events (`events`, ADR 0224: the
bus, the control lane, the OpenLineage builders and models, and the Ed25519 signing seam), and the store (`lakehouse.storage`: its clients, credential, options, filesystem, session and conditional writes). One package, organised by module: a
new package exists only for a real reason of its own (a backend swapped behind an interface, a leaf with no lakehouse
imports, a language necessity), never for an audience, because a client reaches the lakehouse through its doors and
events and imports none of it. It holds what more than one service uses: a module one service alone imports lives in that
service, and `.importlinter` forbids the library from importing any service (ADR 0224).

**Python services** (2): `catalog` (`:2333`) and `maintenance` (`:8001`, its probes; one process,
`python -m maintenance.worker`) — the lakehouse, one image
(`.docker/rest-catalog.dockerfile`) run with two commands; the same image runs the catalog's schema command,
`python -m catalog.schema migrate` (the release's migration Job, as the migrator role) and `python -m catalog.schema
wait` (each catalog pod's init step). This repository hosts no client: the notifications inbox
is retired (ADR 0193), and every other client left with XC-192.

**JS workspace members** (1): the console. Its design system, `@ui-kit/core` (`rask-styling`), is a dependency read
from source, not a member. Code with one consumer lives in that consumer (ADR 0201): the console holds its shell
(`console/src/lib/shell`), its typed `/api/*` client with the bearer provider, the generated OpenAPI
types and the live-cursor reader (`console/src/lib/api`), its Svelte Flow binding (`console/src/lib/flow`) and the
workbench's dock (`console/src/lib/dock`, on horizon-layout, ADR 0200). See
`rask-frontend`.

**Deployables** (each = a member + a `.docker/<name>.dockerfile`): `rest-catalog` (image `lance-rest-catalog`, the
two lakehouse services) and `frontend` (image `web-console`, the console's static-file server), both deployed by the
product chart; `operator` (image `lance-operator`, built from `operator/` alone, deployed by its own charts); and
`bus-signer` for the development stand-ins. The lakehouse runs no ingest service (ADR 0154) and no stage, training or engine (ADR 0155): data
enters through the catalog's namespace doors, and moving data between tables is the user's pipeline on their own compute.

**The product chart deploys the lakehouse, its console, and nothing it does not own** (ADR 0153, ADR 0193). The prerequisites (the External
Secrets Operator, NATS JetStream, the Postgres behind OpenFGA, the telemetry store) and the
development stand-ins (Dex, RustFS, OpenBao, Postgres) are each their own release, installed in development from
`deploy/fixtures/<name>` by `make k3s-fixtures` (its `FIXTURES` list). A new lakehouse deployable is a chart
Deployment; a new piece of infrastructure is a fixture, never a subchart (`rask-helm` §2); a client is a release of its
own, in its own repository, whose admissions it supplies to a lakehouse install with `-f`.

## The composition seam: one app factory

`lakehouse.service_app.factory.build_service_app` builds `catalog` and `maintenance`: routers mount at the root, config is each service's own `core/config.py::get_settings()`,
and the factory owns the logging, the docs gate, the audit trail, the problem handlers, `/livez` + `/readyz`, and every
layer a request passes, outermost first: the request's trace (OpenTelemetry's server span, the caller's `traceparent`
continued, ADR 0209), the panic catcher (a native panic is a 500 problem body), the
request deadline (503 code 17, or 500 code 18 once a write's commit has begun, `lakehouse.process.request_commits`; the door left to run on, and a commit it would begin after a 503 refused), the service's `outer_middleware` (the catalog's write shed),
the body cap (413, and 400 for a body given two lengths), then its `inner_middleware` (ADR 0203), where a layer that answers without reading the body belongs. The **lifespan is injectable** and
required: each service passes its own, which builds its resources through one `AsyncExitStack`, runs every background
loop under a `lakehouse.process.supervision.Supervisor` (a loop that ends ends the process), and sets the lifecycle
flags `/readyz` reads. So is `ready_check`: each service's `/readyz` answers from memory, the verdicts its
`lakehouse.process.health.HealthWatch` keeps by reading each dependency in the background (the catalog's store and
OpenFGA; the bus, the secret store and maintenance's object store are
reported only, every service on one cadence), with its own facts beside them
(the catalog's namespace and signing key, maintenance's signing key). A service whose doors authenticate builds its
judge with `lakehouse.governed.admission.caller_judge` and calls `judge_before_the_body` once its routes are mounted, so its
caller is judged from the headers before FastAPI reads a body.
A client is an outside tool on the public API and builds its own app (owner, 2026-11-07). The lance services keep the `fastapi` skill's `api/v1/endpoints/` + `core/` + `services/` layout; the factory owns
the boot, not the layout. A service's direction is a `layers` contract in its own `pyproject.toml` (`[tool.importlinter]`,
`exhaustive`; `make lint-imports` runs `.importlinter`, then every member pyproject that declares one, found by grep):
maintenance `worker` > `runtime` > `services` > `core`,
the catalog `main | schema | migrations` > `api` > `services` > `schemas` > `core` (ADR 0224). The pool on the
catalog's database is the library's, `lakehouse.database` (the async engine, private to it, the two ways to a
transaction, `Database.reading()` and `writing()`, and `read_blocking` for a read from a thread), since the catalog and
maintenance both open one (ADR 0224, ADR 0230); the schema is the catalog's, in `core`: `catalog.core.rows` (the SQLModel
tables of schema `rask`) and `catalog.core.schema` (the image's revision, the start check, `migrate` and `wait`), with a
table maintenance reads too (`lakehouse.records.maintenance_policies.PolicyRow`) in the library; the Alembic revisions
are `catalog.migrations.versions.r<NNNN>_<what>` (a module name import-linter can read) and the command is
`catalog.schema`. A new top-level module names its layer there, and a type two layers share lives in the lower one. A subpackage
that holds one module per job (the catalog's `services.tables` and `api.authz`) keeps its own order in a `containers`
contract beside it, and its `__init__` re-exports nothing: a caller imports the module that defines the name. A `main.py` that opens
its own `app = FastAPI(...)` is the exception to justify, not the norm: copied boots drift, and one once lost its
correlation layer (docs/adr/0047-the-python-estate-audit-2026-08-07-2026-09-05.md "The Python estate audit" DUP-12).

## Hard invariants (the gotchas)

- **Python workspace membership is globbed — and that is only safe because every globbed dir is single-language.** Root
  `pyproject.toml` has `[tool.uv.workspace] members = ["packages/*", "services/*"]`: drop a directory in the right
  plane and it is a member — **no manifest edit**. A dir under the uv glob without a `pyproject.toml` is a **hard
  error** (`Workspace member … is missing a pyproject.toml`). `frontend/package.json` names its one member,
  `workspaces = ["console"]` (paths relative to `frontend/`); bun **SILENTLY skips** a named member without a
  `package.json` — it prints "Done!" and the package is never installed, built, linted or tested. So: **never put a JS package under root `packages/`/`services/`, and never put a
  Python package under `frontend/`.** See `references/adding-a-package.md`.
- **One lock.** The root `uv.lock` is the only Python lockfile — dev, tests, and every docker image resolve from it
  (`uv sync --frozen --package <name>`).
- **`lakehouse` declares every dependency the two services run on, with no extras.** Every importer installs all of
  it, so an extra would guard nothing. The OTel SDK, the OTLP/HTTP exporter and the instrumentors are among them: the
  chart launches every lakehouse service under `opentelemetry-instrument` when telemetry is on, which starts every
  installed instrumentation except the ones `lance.otelEnv` disables: the code starts those itself, with settings the
  launcher does not take. The lakehouse image import-gates the library and
  the two services and refuses `lancedb` (`.docker/rest-catalog.dockerfile`, `--absent`). Never add `lancedb` or
  `ray` to it. It carries the catalog's database stack (ADR 0230): `sqlmodel`, `sqlalchemy[asyncio]`, `alembic` and
  `psycopg[binary]`.
- **The lakehouse knows no client.** `.importlinter`'s `the-lakehouse-knows-no-client` forbids every lakehouse module
  from importing a client's package (`ray`, `lance_ray`, `lancedb`, …) by any chain, and
  `scripts/lakehouse_names_no_client.py` (in `make lint`) refuses a client's name in any file the lakehouse owns, the
  console's tree (`frontend/`, `.docker/frontend.dockerfile`) included, since the console is the lakehouse's own. It
  reads hosted clients off the tree (every member outside the lakehouse, every non-platform fixture; none today), so
  it needs no edit when one is added, and a client that leaves the tree joins `DEPARTED` in
  the commit that deletes it, as `notifications` and `mailpit` did (ADR 0193).
- **`known-first-party` is COMPLETE — keep it that way.** It lists every first-party import name (`catalog`,
  `lakehouse`, `maintenance`); a name missing from it sorts
  into the THIRD-PARTY block, and a backlog of ten missing names once cost one repo-wide re-sort of 391 files. Step 4 of
  `references/adding-a-package.md` keeps it complete: add or remove the name in the change that adds or deletes the
  member.
- **Membership is globbed, and so is test enrolment — except at the top level.** `[tool.pytest.ini_options] testpaths`
  globs `packages/*/tests` and `services/*/tests`, so a member's `tests/` runs in the root suite the moment it exists.
  An explicit list is how suites go missing while the run stays green. A new **top-level** `tests/<x>/` matches no glob and must be added to `testpaths` by hand.
- **Generated files are outputs.** `docs/*-openapi.json` and `frontend/console/src/lib/api/generated/` (`make openapi`,
  checked by `make openapi-check`), `docs/audit-records.schema.json` (`make audit-schema`, checked by
  `make audit-schema-check`) and what `go generate` writes under `operator/` (checked by `make operator-check`)
  change only by changing their input and regenerating; a merge conflict inside one is resolved by regenerating it.

## When to load each reference

| Need | Read |
| --- | --- |
| Adding, moving or deleting a member or deployable — **run its checklist to the end**; step 4 (`known-first-party`) is the one that gets skipped | `references/adding-a-package.md` |
| The services, ports, and which package each entrypoint composes | `references/service-fleet.md` |

## Sibling skills

`rask-services-fleet` (the Gateway routes + the services behind them) · `rask-frontend` (the console: routes, data,
sign-in, gates) · `rask-styling` (`@ui-kit/core`) · `rask-lance-catalog` (the catalog, governance, maintenance).
