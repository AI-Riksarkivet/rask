# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Engineering principles (read first)

**This is state-of-the-art work. Do things properly — no shortcuts, no band-aids.**

- **Fix root causes, not symptoms.** Never paper over an app/library bug at an outer
  layer (proxy, ingress, env hack, wrapper) when the defect belongs in the app or its
  build. Workarounds that "make it pass" are not acceptable as final fixes — at most a
  clearly-labelled temporary step that is then replaced by the real fix.
- **A fix must travel with the code.** Prefer fixes that keep a component correct on its
  own (behind any proxy, in any environment), over fixes that depend on surrounding infra.
- **Verify like it ships.** SSR returning 200 is not "working" — exercise the real user
  path (a browser for UI, the actual client for APIs). Assume nothing is fixed until it's
  been observed working end-to-end.
- **Plan before editing, and test first.** A non-trivial change gets a plan you can state, a RED test
  that proves the defect, then the fix — not ad-hoc edits.
- **Documentation travels with the change** (owner, 2026-12-26: "If docs change or pic its must be clear in Claude.md we
  have to update this stuff so it does not drift"). The commit that changes what a person sees or does (a console page, a
  door, a command, a chart value, a part of the system) also changes the page under `docs/` that describes it, the diagram
  that draws it, and the pictures that show it. `make docs-pictures` takes every picture of the console again from the built
  app, and only the pages that changed differ: a picture is made by that command, never pasted in. `make docs` builds the
  site as CI does and fails on a dead link or a missing picture. `docs/contributions/CONTRIBUTING.md` § Documentation says
  which page goes with which change.
- **Tests: invoke the testing skills first, every time.** Before writing, changing, deleting or auditing any test,
  invoke `testing-python` and read `writing-python`'s `references/testing.md` (the principles, which hold for any
  codebase; `fastapi`'s testing reference for a FastAPI door), then `rask-testing` (only rask's pytest wiring,
  fixtures and the row rule). Integration tests (the real app over HTTP, real pylance on moto, a real OpenFGA, real uvicorn,
  several services in one flow) are the keepers; a unit test earns its place only for a pure function's distinct
  branches, and a unit test covering what an integration test covers is deleted, not kept. A change adds at most
  one test per closes-when clause and replaces the test of the same seam rather than adding beside it; state the
  net test delta in the commit. No test reads source text, an AST, prose or file names: a code-shape rule belongs in
  ruff or an import-linter contract, or nowhere. Measured 2026-12-22 (`pytest --collect-only`): 4,960 tests in
  547 files (107k test lines against 91k production lines); measured 2026-09-28, before XC-192, 2,743 of the 12,066
  tests then collected (22.7%) executed no production line at all.
- **No silent scope-cuts.** If you bound coverage, sample, or defer something, say so
  explicitly. Don't let "partially done" read as "done".
- **No backward compatibility — the estate is pre-production.** No migration shims, dual read paths,
  deprecation windows or "keep the old key working": change the thing and move every consumer in the
  same commit. Current state is test data.
- **Lance-idiomatic, answered from `lance_docs/`, never guessed.** A question about Lance or
  lance-namespace behaviour is settled by citing `lance_docs/` (upstream `docs/src` of lance in `lance/` and of
  lance-namespace in `ns_catalog/`, pinned in `lance_docs/PROVENANCE.md`; `ns_catalog/spec.yaml` is authoritative over
  the namespace prose, and the docs run ahead of the installed pylance, so a claim rask relies on holds on it) or by
  measuring on the installed pylance — never from memory.
- **Lakekeeper is the reference, not the stack.** For how zero trust, authn/authz, governance,
  provenance, events and secrets are solved well, read Lakekeeper (`github.com/lakekeeper/lakekeeper`
  and `lakekeeper-charts`). rask translates those answers onto ITS stack — Lance + lance-namespace,
  NATS JetStream, OpenFGA, Dex — and imports neither Iceberg nor Lakekeeper's own stack choices.
- **Python follows the ra-skills `writing-python` and `fastapi` references, read before writing:**
  Pydantic-only structured models, typed `lance_namespace` errors from catalog code, `TypeError` for a
  wrong type, no `# type: ignore` / `# ty: ignore` (narrow or cast).
- **Finish Phase 1 first; the backlog does not grow without the owner.** The work is the GitHub Issues of
  this repository (one issue per row, title `LH-243: …`), in the FOCUS order of the pinned map issue
  #478 "Phase 1 map" (`docs/agents/issue-tracker.md`). The **production short list** comes first (owner, 2026-10-02): the
  issues labelled `blocks-prod`, with CP-029 and LH-226 (criterion 3) and their enablers; every other Phase 1 row waits
  under the `phase-1-after-launch` label. Phase 1 (the lakehouse) is done when its five criteria hold
  together on the estate: (1) provenance/lineage correct, (2) catalog correct for lance-ns and
  authz/governance, (3) not coupled to a workflow engine or Ray, (4) events correct, (5) resilient
  (XC-090 is the proof). Never add a counted issue without asking the owner; a found problem becomes an issue
  labelled `parked` only with the owner's say, and stays out of every count. A row closes when its fix is deployed
  and read back live, not when it merges.
  **Phase 1 IS the lakehouse's components, and nothing else comes first** (owner, 2026-09-28, said more than
  once; widened 2026-09-29): **write governance** (the run rule, labels, a table's data contract), **catalog**, **provenance/lineage**,
  **FGA/governance**, **maintenance**, and the **events** they emit (the notifications inbox that read them is retired,
  owner 2026-11-06: "Drop it, like all three", ADR 0193; the events and their targeting contract stay for any notifier a
  client builds). Compute comes second. Search, the viewer (explorer), the annotator and flows are
  ignored for now; the models zone and Kueue are decoupled and LOW. A cross-cutting or infra row (chart, CI,
  Kueue) is taken only as the stated enabler of a named Phase 1 row.
- **Owner decisions go through the multi-question tool**, each option with a concrete what, how and
  why — never as a question trailing a report.
- **Stopping rules (owner, 2026-10-05).** When a step doesn't need the owner's input, keep going. Put
  status notes in the same message as the next action. Stop and ask only when you cannot continue without
  the owner, or before anything destructive. Every delegated agent's report marks what it could not
  confirm and where it looked; a reviewer lists only problems it would block the merge for, each with
  the file and line, why it is wrong, and how to show it fails. A reviewer reports a finding only after tracing or
  running what shows it, and names the input or sequence that fails: a state a Pydantic model, a Postgres constraint,
  the OpenFGA model or the door's validation already refuses is no finding, and a second check for it is one. A claim
  about how Lance, Postgres, OpenFGA, NATS or Kubernetes behaves cites `lance_docs/`, the source or a measurement, and a
  finding that adds a guard, wrapper or shim names the failure observed: every finding is fixed, so a false one becomes
  code.
- **Four facts judge every design, GitOps first (owner, 2026-10-12 and 2026-10-18): GitOps, cloud native,
  Lance-namespace/table-idiomatic, zero trust, always.** Put them in every agent brief, every mattpocock skill step
  (`/grill-with-docs`, `/to-spec`, `/to-tickets`, `/implement`, `/tdd`, `/code-review`) and every option, naming the fact
  each one meets or breaks, before offering it. **GitOps**: the estate is what git declares. Every object, value,
  identity and policy is rendered from the repo and converges when a reconciler re-applies it (Argo CD applies the
  chart and the tenant resources; the catalog converges the estate's own grants the chart declares, and the rask
  operator reconciles each project, warehouse, role and grant resource, with a status per object, ADR 0235), with no imperative step, live-only state or hand-run command that an install from git would
  miss, and drift is corrected by the next reconcile. **Cloud native**: platform services are named, never bundled
  ("Platform services are external" below), and every component is a declarative Kubernetes workload.
  **Lance-namespace/table-idiomatic**: data is reached through lance-namespace's doors and Lance's own table primitives,
  settled from `lance_docs/` ("Lance-idiomatic" above). **Zero trust**: no identity trusted by position, no secret
  through env, every credential scoped and short-lived, and the store refuses what a credential was not granted. A change
  whose purpose is closing a zero-trust gap (an unsigned writer admitted, a credential that never rotates, an identity
  trusted by position) is pre-approved: do it and report it. Still ask before anything destructive on shared live
  state, and still ask a real trade-off between two designs that both meet the four facts.
- **The lakehouse names no client, anywhere** (owner, 2026-11-04: "Lakehouse don't know anything about the other stuff what so ever. It does not eg know flows or compute"). No file the lakehouse owns (the product chart, `deploy/values-*`, its alert rules, the platform dev fixtures, the `lakehouse` library, catalog/lineage/maintenance, their tests) names a client; `scripts/lakehouse_names_no_client.py` enforces it in `make lint` and `dagger call lint` ([[XC-191]]), over the console's tree too. **This repository hosts no client** (owner, 2026-11-06: "Console in product", ADR 0193): the console is the lakehouse's own UI, shipped by the product chart with its own settings and its own sign-in client, and the notifications inbox is retired. The lakehouse ships only the generic seam, with empty defaults: `openbao.externalReaders`, `networkPolicy.objectStoreExtraFrom`, `nats.auth.users`, the Dex fixture's `clients`. A client's roles on the catalog are grants to its own identity: made at the catalog's access doors, which no upgrade or boot revokes ([[LH-563]]), or declared as a `LakehouseGrant` in the client's own repository, which the rask operator writes and revokes only when that resource goes (ADR 0235). A client's integration values (its Dex sign-in client, its store peer) are written in the client's own repository and supplied to a lakehouse install from there (`-f <client values>`, or `Lakehouse(values, dexClient, …)` for its e2e). The removal test holds for files as well as imports: deleting every client changes no lakehouse file.
- **Platform services are external in production** (owner, 2026-10-04). OpenBao, Dex, S3, the OTel backend, ESO, the
  operators, NATS and the Postgres (OpenFGA's database and the catalog's) are the platform's; the bundled copies are development fixtures. rask
  references them by name, mints no production trust root, and does not engineer a fixture's durability. The app
  chart is the product (ADR 0153): operators, CRDs and compute go in their own releases.
- **Research before asking** (owner, 2026-09-26). A question `lance_docs/`, a measurement or rask's own callers can
  answer is researched and decided, with the evidence reported; only product scope, risk appetite, priority, facts
  outside the repo and outward-facing actions go to the owner. Justify a design from `lance_docs/`, never from what
  Lakekeeper chose (owner, 2026-10-10). When the owner asks how or whether, answer in plain prose with one
  recommendation and the next command, not a menu. `/implement`, `/to-spec`, `/to-tickets`, `/grill-with-docs` and
  `/wayfinder` are started by the owner only.
- **Delegation** (owner, 2026-10-05): implementer, reviewer and workflow agents run Opus at medium effort
  (no `opus-medium` agent type is defined: `general-purpose` with model `opus` at medium effort); read-only sweeps may use Sonnet. A review round fixes every finding in code the row
  added or changed, LOWs included (owner, 2026-10-26: a LOW parked in a row's own code costs a row later), and parks
  only findings about code the row did not touch; one round is the default. A worktree agent starts from `origin/main`,
  so pin its base with `git switch -c <branch> <sha>` when local `main` is ahead.
- **Live estate** (owner, 2026-10-02/2026-09-26). An unplanned write to a shared live object (patch, delete, scale) is
  asked first through the multi-question tool, naming the object, the change and the effect, even under a standing
  kubectl permission. Squash a row's review rounds into one commit before building its images (tags name a sha), and
  deploy the chart from the worktree at the image's sha. The owner's measure is closed rows and shipped code: surface
  a blocking decision early instead of auditing around it.
- **Lessons the estate taught** (traps that recur, each measured once) are listed in `docs/agents/lessons.md`. Read
  it before live work on the estate.

## Toolchain rules

- **NEVER EVER USE DOCKER. ALWAYS USE DAGGER, WHEREVER DAGGER CAN DO IT. This is not negotiable.**
  Not `docker build`, not `docker buildx`, not `docker run`, not `docker compose` — no docker
  command, for any purpose, including throwaway containers you intend to delete. If you are about to
  reach for docker, the answer is a Dagger equivalent; if you think you have found an exception, you
  have not.
  **DAGGER BUILDS EVERY IMAGE. NOT DOCKER.** Local and CI both reach
  BuildKit through `dagger call` against `.dagger/images.go` — `dagger call image --name=<stem>` for
  anything in `.docker/` (`--name=frontend` is the console). **`docker build`
  and `docker buildx build` must not appear** in the `Makefile`, `scripts/` or `.github/workflows/`;
  `scripts/dagger-image.sh` is the single seam every build goes through.
  **`dagger` in this file and in `docs/` means `scripts/dagger.sh`**: the CLI `dagger.json` names, on rask's own engine
  (`rask-dagger-engine`, `make dagger-engine`). A host's own `dagger` is another repository's version, and one that names
  no engine removes every `dagger-engine-*` container on the host.
  The dockerfile stays the single source of truth — Dagger changes the *driver*, not the definition, so
  a build cannot behave one way locally and another in CI.
  **Do not add a docker fallback switch.** An escape hatch was added once and rejected outright; it is
  gone. "Leave it on docker for now" is not an available answer — if a tool cannot work with a
  Dagger-built image, solve it or drop the tool.
  **NEVER DOCKER, FULL STOP — the rule is not limited to builds.** This bullet used to name only
  `docker build`/`buildx`, and that scoping was read (2026-08-15) as licence to `docker run` a
  throwaway NATS for a test repro. It is not. **Any** container — ephemeral brokers, one-off
  fixtures, ad-hoc debugging — goes through Dagger, and there is no "it is only temporary" or "I am
  not building anything" exemption. No module is needed for an ad-hoc service:
  `dagger core container from --address=<img> with-exposed-port --port=<p> with-default-args
  --args=<cmd> as-service up --ports=<host>:<p>`.
- **JS/TS uses Bun exclusively.** Use `bun` / `bunx`. `npm`, `npx`, `pnpm`, `pnpx` are not on PATH and MCP install commands assume `bunx`.
- **The JS/TS plane lives in `frontend/`** — its own bun workspace root (its own `package.json`, `bun.lock`). Every bun call is **scoped to it**: `bun --cwd=frontend run <task>`. Use the `--cwd=` form — `bun --cwd <path>` with a space silently no-ops.
- **JS/TS lint + format is oxlint + oxfmt**, not ESLint/Prettier (both deleted). Svelte support comes from `@rsvelte/oxlint-plugin` (lint) and `@rsvelte/fmt` (format); configs live at `frontend/.oxlintrc.json` and `frontend/.oxfmtrc.json`. `lint` / `fmt` / `fmt:check` are per-package scripts the workspace root runs over every package (`bun run --filter '*'`), from `frontend/`.
- **Python uses uv** (Python 3.15, uv 0.13) with Ruff + `ty` for type-checking. Run Python via `uv run <cmd>`; type-check via `uv run ty check` (the locked ty; `uvx ty` resolves the newest release and drifts from the lock).
- Identifiers and env vars carry **no `ra-`/`ra_` prefix** (legacy from the ra-batch migration). Env vars are `RASK_*`.

## Common commands

| Goal                         | Command                                                                  |
| ---------------------------- | ------------------------------------------------------------------------ |
| First-time setup             | `make install` (= `bun --cwd=frontend install` + `uv sync --all-packages` + git hooks + `make k3s-deps` (subcharts) + `make claude-bootstrap`, which installs the ra-skills and mattpocock plugins) |
| Build everything             | `make build`                                                             |
| Run tests (excludes e2e)     | `make test` (= `uv run pytest -m "not e2e" -n 16`)                       |
| Single Python test           | `uv run pytest services/catalog/tests/<file>.py::test_name`             |
| Filter by name               | `uv run pytest -k <pattern>`                                             |
| Format + lint + typecheck    | `make check` (= `make fmt` + `make lint` + `make lint-imports` + `make typecheck` + `make knip` + `make fga-test` + `make go-fmt` + `make operator-check` + `make chart-docs-check` + `make openlineage-models-check` + `make audit-schema-check`) |
| Scan dependencies for CVEs   | `make audit` (osv-scanner over every lockfile + `.dagger/go.mod`)        |
| Scan dockerfiles + chart     | `make scan-config` (trivy misconfig + secret detection)                  |
| Scan git history for secrets | `make scan-secrets` (trufflehog; gates on VERIFIED credentials only)     |
| Scan a built image           | `make scan-image NAME=rest-catalog` (`NAME=frontend` is the console)     |
| Frontend gates               | `make frontend-check` (check, lint, fmt:check, unit tests, knip); e2e `bun --cwd=frontend run test:e2e` |
| Documentation site           | `make docs` (builds it into `site/`, fails on a dead link or a missing picture); `make docs-pictures` (the console's pictures in it) |
| Bootstrap Claude Code config | `make claude-bootstrap`                                                  |

### Run the app locally

```bash
make dev               # the console with Vite HMR on :5173, /config.json from frontend/console/dev/config.json, /api proxied to RASK_EDGE_URL (default :8080)
make dev-k3s           # the same against the IN-CLUSTER edge and Dex (port-forwards k3s Traefik's Service to :8080, or reuses :8080 when it already serves /dex)
```

**The console is one static single-page app with no server of its own** (`frontend/console`): the browser signs in to
Dex with PKCE on the lakehouse's public client `rask-console`, keeps its tokens in memory, and calls the lakehouse's `/api/*`
with its bearer, same-origin through the Gateway. The product chart ships it (`chart/templates/console.yaml`, ADR 0193). `make dev` therefore needs an edge on
`RASK_EDGE_URL` that also serves the issuer `frontend/console/dev/config.json` names (`http://localhost:8080/dex`,
client `rask-console`; `CONSOLE_CONFIG_FILE` names another file): `make dev-k3s` provides the cluster's. Its Playwright suite needs none: it serves the BUILT app behind
`frontend/console/e2e/edge.ts` with mocked upstreams and a mock OIDC issuer (`e2e/mock-oidc.ts`), so the real PKCE
path runs. See `.claude/skills/rask-frontend`.

### The in-cluster loop: k3s + k9s

`make dev` cannot reproduce anything that only manifests IN-CLUSTER — each service's own store login,
the catalog's commit announcements reaching its commit feed over the bus, FGA checks. For those, build and deploy:

```bash
make dev-registry    # ONCE per host: the registry fixture (deploy/fixtures/registry) on the node's :5000 + point k3s at it (sudo; restarts k3s)
make dagger-engine   # ONCE per host: a Dagger engine that may push to that (plain-HTTP) registry
make k3s-build       # each image git pins that the registry lacks, built from the commit its tag names
make k3s-up          # the fixtures + the release
make k9s             # inspect the cluster (installed into .localbin by `make bootstrap`)
```

Images are built by Dagger and pushed to that registry:
`dagger call image --name=rest-catalog publish --address=172.17.0.1:5000/lance-rest-catalog:<tag>`, then
`kubectl set image` or a chart value. **For pure UI work `make dev-k3s` is the faster loop** — Vite HMR, sub-second,
against the cluster's edge.

**Tilt was REMOVED 2026-08-04.** It bought an in-cluster hot-reload (~15 s for a zone edit) and cost
a 479-line Tiltfile, four make targets, a `dev.reload` values flag whose only job was to relax
`readOnlyRootFilesystem`, a `VENV_OWNER` build arg in four dockerfiles, and — the reason it went — a
SECOND writer to the cluster. Nobody was using it, and a `helm upgrade` that lands while it is up
silently replaces every image it injected. If an in-cluster backend loop is ever wanted again, the
honest version is one owner, not two.

Two things bite when pushing to the local registry, and neither announces itself:

- **The registry is addressed twice.** k3s pulls via `localhost:5000`; Dagger pushes to
  `172.17.0.1:5000`. Same registry pod, on the node's port — but Dagger's engine *is* a container, so
  `localhost` inside it is the engine. Use the bridge gateway for anything Dagger does.
- **Dagger always speaks HTTPS and `publish` has no `--insecure` flag**, so against the TLS-less dev
  registry it dies with `http: server gave HTTP response to HTTPS client`. The only lever is the
  engine's own BuildKit config, which the auto-provisioned engine cannot receive — hence
  `make dagger-engine`. Re-run it when `dagger.json`'s `engineVersion` moves.

**`make k3s-build` builds each image git pins that the registry lacks** (the lakehouse's, the console's, the operator's
and the dev bus's signer's), from the commit its tag names; `scripts/dagger-image.sh --name <stem> --push <address>` (or
`--out <tar>`) builds one from the checkout as it is.

**The dev loop leaks disk in two places, and both grew past a terabyte before anyone looked.**
`make dev-gc` reclaims both; `make registry-gc` / `make dagger-gc` do one each.

- **The Dagger engine cache.** Its default GC ceiling is proportional to the disk — measured on a
  7.4 TB volume: `maxUsedSpace` **5.67 TB**, `minFreeSpace` 1.51 TB — so it effectively never
  collects. The engine's state volume reached **1.126 TB**. `make dagger-engine` now writes an
  explicit 60 GB cap (`DAGGER_MAX_USED_SPACE` to change it), and the script recreates the engine when
  the CONFIG changes, not only when the version does.
- **The dev registry.** Every rebuild pushes a uniquely tagged image and nothing removes the old
  ones: measured **113 tags of one web image**, 83.9 GB. The registry is created with
  `REGISTRY_STORAGE_DELETE_ENABLED=true` — without it `registry:2` refuses DELETE and nothing can be
  reclaimed at all.

Both are safe to wipe: every artefact is reproducible with `dagger call image … publish`,
and k3s holds running images in its own containerd cache.

- **`make k3s-up` owns the release, and composes its values from git** ([[XC-194]]): `--reset-values` with
  `deploy/values-local.yaml`, the registry `K3S_REGISTRY` (default `localhost:5000`), the tags in
  `deploy/values-live-pins.yaml`, and the derived issuer, vended endpoint and bootstrap admin.
  It reads nothing back from the release, so a value set only on the live release is gone after the next run;
  `make k3s-values` prints what it supplies. A new build reaches it by tag:
  `make k3s-pins TAGS="lance-rest-catalog=<tag> web-console=<tag>"`, then `make k3s-up`. Running `helm upgrade` by
  hand with other values replaces every deployed image with the chart default.
- **A killed `helm upgrade` leaves the release in `pending-upgrade`,** and every later upgrade is
  refused until someone runs `make helm-rollback REV=<last-good-rev>`. Check `make helm-history` before
  anything else (both go through `scripts/helm.sh`, which refuses a kubeconfig the caller did not name).


(The lakehouse's relational store is the platform's Postgres, which serves OpenFGA's database and the catalog's own
(database `catalog`, schema `rask`, ADR 0230); development gets it from the `postgres` fixture. The catalog keeps provenance there
too, as rows written with each commit it announces, ADR 0231.)

## Repository layout

This repository holds **the lakehouse and its console, and nothing else** (owner, 2026-11-04; XC-192). Every client
(flows, compute, the annotator, the viewer and search, table-maintenance, the sealed runners and their zones) was
deleted here and is recovered from git history at `64ef118a9` when it moves to a repository of its own. The
notifications inbox is retired, not moved (ADR 0193).

Three **language-pure planes** — **don't blur them**. Python lives at the repo root (`packages/` + `services/`); the JS/TS
plane lives under `frontend/`, its own bun workspace root; the Go plane is the operator's module, `operator/`. There is no Polylith-style `projects/` layer: deployables
build straight from the root uv workspace via `uv sync --package <name>`, one dockerfile per deployable in `.docker/`.

- `packages/` — reusable **Python** libraries, **no entrypoints**. uv workspace members.
  - `packages/lakehouse` — **the lakehouse's one library** (import `lakehouse`, ADR 0195), imported only by its own
    services (`catalog`, `maintenance`) and by no client: what two or more of them share, organised by module (ADR 0224: code one service alone uses lives in that service, and the library is grouped by job one concern at a time). The
    lance app factory (`lakehouse.service_app.factory`) and what it installs: exceptions, the request's trace (ADR 0209), logging
    (`lakehouse.process.log_handler`), the probes and the drain, the body cap; the auth plane (`lakehouse.governed`); the naming
    (`naming`); the spec's error mapping and the problem bodies (`lakehouse.problems`); the input and credential guards
    (`arrow_ipc`, `storage.options`); the catalog's records and registries, rows of its database
    (`lakehouse.records`: trash, history holds, the table rows that hold each table's location and data directories in `table_rows`, the maintenance policies); what every plane reads and judges a Lance table by (`lakehouse.lancekit`: versions,
    filters, absence and the commit verdict, the manifest's wire and names in `manifest_wire` and `manifest_names`, its
    feature checks in `features`, the table layout in `table_layout` and `branch_layout`, a location's spellings in
    `base_refs`, the bounded session in `lance_session`, and the config keys
    in `auto_cleanup`); the events (`lakehouse.events`: `control_events`, `control_emit`, `signature_doors`, `lineage_events`,
    `cloud_events`, the CloudEvents envelope each event rides the bus in, `bus`, the one module
    that publishes an event and reads a stream, on the process's own connection to NATS JetStream, `bus_delivery`,
    a delivery and the one reading of its body as an envelope, the OpenLineage builders in
    `openlineage` with the parent run facet's model, and the Ed25519 signing and verifying seam in
    `signing`, `published_keys` and `door_verdict`; the address rule `governed.subjects` stays with the auth plane);
    and the store (`lakehouse.storage`: the S3 and STS clients in `client` and `sts`, `split_s3_uri`
    in `uri`, the `StorageError` family in `errors`, the key pair in `credential`, `options`, `endpoint_scheme`, `objectfs`,
    the store session in `store_session`, and objects by key in `stored_objects`). A client reaches the
    lakehouse through its doors and events, never by importing this package: the doors are `docs/*-openapi.json`, the
    events `docs/COMMIT-EVENTS.md`. The suite's process-global seams (the projected token files, strict respx) are
    autouse fixtures in the root `conftest.py`; a service's own threads and secret-store session belong to the start that
    builds them, and a test builds its own through the root fixtures `own_threads` and `secret_session`.
- `services/` — runnable **Python** code:
  - `services/catalog`, `services/maintenance` — **the lakehouse**, built from the lance app factory
    and shipped as ONE image (`.docker/rest-catalog.dockerfile`) run with two commands. The chart runs the catalog as two
    Deployments: `<release>-catalog`, and `<release>-catalog-rows`, which answers the doors that read or rewrite rows under
    a memory limit of its own (ADR 0239). The catalog keeps provenance and answers lineage itself (ADR 0231); a lineage
    graph tool is a client's, following the catalog's commit feed.
  - **Telling people is a notifier's, and the lakehouse runs none** (ADR 0193). Its events and their published
    targeting contract (`docs/COMMIT-EVENTS.md` § Telling people) serve any notifier a client builds. **COVERAGE IS
    DECIDED AT THE PRODUCER:** a state change that names nobody is not under-delivered, it is undeliverable — so a
    producer that stamps a role literal in `author.sub`, omits `lance.project`, or emits no event at all fails silently
    and is reported by nothing. Before adding a feature whose outcome a person should hear about, read
    `.claude/skills/rask-notifications` (the producer's contract).
  - **Write governance lives in the catalog's write path, not in a service** (ADR 0155, ADR 0211), so no writer can
    bypass it, and the platform has no layering vocabulary: nothing reads a tier. It offers two opt-in seams:
    the **run rule**, `rask.requires_run = "true"` on a namespace, declared at create by its project's admin (the estate
    admin's `can_declare_unowned_run_rule` where no project owns it) and binding every namespace beneath, under which a
    write that adds data names its run and inputs and `update`/`add_columns`/`register` and a rename in from outside are
    refused (`catalog/core/write_judge.py`); and **labels**, which a project's admin defines and an object's owner
    or modifier attaches (`can_label`), and which authorize nothing. A project that layers bronze→silver→gold defines that as a
    label. Moving data between tables is the **user's pipeline, on their own compute and
    orchestrator**: it reads a table and writes the next through the catalog's Lance Namespace doors (`CreateTable`,
    `InsertIntoTable`, `MergeInsertIntoTable`, `DeclareTable` + vended credentials, `RegisterTable`;
    `lance_docs/ns_catalog/spec.yaml`) like any other client, and the catalog announces every committed write on the commit topic.
    A table's owner or modifier sets its data contract (ODCS v3) at the catalog's contract door, and every commit keeps
    the columns it names; a pipeline marks the version it vetted with a Lance tag of its own, and the catalog serves no
    gate, publish or promotion (ADR 0212). The catalog serves no model
    registry (LH-558). There is no protocol-specific ingest door, and adding one would make that protocol privileged.
- `frontend/` — the **JS/TS plane** and its own bun workspace root: `package.json` (plain bun scripts, no Turborepo),
  `bun.lock`, `knip.json`, `.oxlintrc.json`, `.oxfmtrc.json`, `patches/`, `assets/`.
  - `frontend/console` — **the console**, the lakehouse's own UI, shipped by the product chart
    (`chart/templates/console.yaml`, `console.enabled`; ADR 0193): ONE SvelteKit 3 + Svelte 5 single-page app
    (`adapter-static`, `ssr = false`, fallback `index.html`) with no backend of its own, Lakekeeper-style. The browser
    signs in with OIDC and PKCE on the lakehouse's public client (`console.oidc.clientId`, `rask-console`; the dev Dex
    declares it under its own `console` value), with `oidc-client-ts`, tokens in memory and only the transient PKCE
    state in sessionStorage. It reads its issuer, client and scopes from `/config.json` at boot (the chart's ConfigMap
    `rask-console-config`, which adds the audience scope every governed door requires, and `federated:id` under a Dex connector map), and calls
    the catalog's API with its bearer, same-origin. Its bell is a browser-side log of the reader's own
    writes (`#lib/activity.svelte.ts`: each `command`'s success or failure, in sessionStorage under the principal, at
    most 100 and none older than 24 h, cleared at sign-out). `serve.ts` is its static server: the build with an
    SPA fallback, `/config.json` from `$CONSOLE_CONFIG_FILE`, and the strict CSP SvelteKit computes, sent as a header.
    Every page of the former `home` and `lakehouse` zones lives in one route tree (`/`, `/projects`, `/estate/...`,
    `/admin/...`, `/settings/...`, `/workbench`); an admin page's guard is a
    client-side `+layout.ts`, which discloses nothing the catalog's per-request check would not refuse. See
    `.claude/skills/rask-frontend`.
  - The design system is **`@ui-kit/core`** (ADR 0223), the Svelte 5 + Bits UI + Tailwind 4 library of the
    `ui` repository, a dependency of the console pinned to a full commit sha
    (`"github:<owner>/ui#<sha>"` in `frontend/console/package.json`). No build step: its exports name its
    `src/`, the console compiles it from source, and the console's `app.css` imports `@ui-kit/core/styles.css`,
    which carries the tokens, the themes and its own `@source`. Its Vite plugin (`uiKit`) serves the appearance
    boot script, and the console owns the one copy of its peers (`bits-ui` 2.18.1 with the library's patch). A change
    to a component is made in that repository and reaches the console by moving the pin. See
    `.claude/skills/rask-styling`.
  - The console holds the code only it uses: `console/src/lib/shell` (the shell every page renders in: the sidebar,
    the top bar, the account menu), `console/src/lib/api` (the typed `/api/*` client with the bearer
    supplied by a provider the app installs, and the OpenAPI types generated from
    `docs/*-openapi.json`), `console/src/lib/flow` (the canvas and the layout the graph views draw with) and
    `console/src/lib/dock` (the workbench's panels, named views and their store, ADR 0200). The bell and the dock are
    drawn by `@ui-kit/core` (ADR 0223).
- `operator/` — **the Go plane**: the rask operator (ADR 0235), its own Go module (`rask.dev/operator`,
  controller-runtime), image (`.docker/operator.dockerfile`) and Helm releases (`operator/charts/rask-operator-crds`, the
  resource definitions, kept on uninstall; `operator/charts/rask-operator`). Its resources are `rask.dev/v1alpha1`. It
  reaches the catalog only through its doors, with its pod's projected token, under the estate role `operator` the
  lakehouse chart declares for its ServiceAccount; its Role names only its own kinds and its lease. `go generate` writes
  the catalog client (oapi-codegen, from `docs/catalog-openapi.json`), the deep copies, the resource definitions and the
  Role (controller-gen), all committed. Its gate is `make operator-check` (in `make check`: generated code current, gofmt,
  vet, tests, golangci-lint at the `golang-lint` skill's configuration) and its lane `make operator-lane` (a real API
  server and etcd, the operator as its own ServiceAccount, a real catalog on the governed stack), both in Dagger. Every
  Go change follows the cc-skills-golang skills.
- `tests/` — `tests/unit`, `tests/chart` (the chart's render tests, the operator chart's among them), `tests/integration` and `tests/e2e-py` (the live suites) for the lakehouse; the console's
  browser suite is its own Playwright suite (`frontend/console/e2e`).
- `scripts/` — **all** dev/ops scripts, shell + Python. **No production-state-changing CLIs** — data enters, and moves
  between tables, only through the catalog's namespace doors.
- `docs/` — the documentation site (Zensical; its menu is `zensical.toml`). What each part does stands once, in `README.md`
  § What each part does, and `docs/index.md` includes it.
- `deploy/` — the overlays (`values-*.yaml`), the alert rules, kind and k3s configs, and `deploy/fixtures/<name>`: the
  platform's development stand-ins (dex, external-secrets, nats, observability, openbao, postgres, registry,
  rustfs). The Dex fixture declares the console's sign-in client under its own `console` value.

**Workspace membership is globbed, per plane** — the directories are language-pure, so every child carries the right
manifest:

- `pyproject.toml` → `[tool.uv.workspace] members = ["packages/*", "services/*"]`
- `frontend/package.json` → `workspaces = ["console"]` (relative to `frontend/`): the console is the one JS member

A new Python library or service is picked up by the glob — but it **must** ship a `pyproject.toml`, or uv refuses the
workspace. A JS member is named in `workspaces` and must ship a `package.json`, or bun silently skips it.

Deployables are workspace members with a dockerfile: `.docker/rest-catalog.dockerfile` installs and serves the
lakehouse's `catalog` and `maintenance` and no client (its import gate refuses `lancedb`),
and `.docker/frontend.dockerfile` the console's image (`web-console`, the static build and `serve.ts`); the operator's
image (`.docker/operator.dockerfile`, `lance-operator`) builds from `operator/` alone.

## Architecture

**`rask` IS AN AGNOSTIC, MULTIMODAL LAKEHOUSE. Any pipeline, on any compute and orchestrator, reads and
writes its governed tables through the catalog.** That is the whole of what it is. A Lance lakehouse under Lance
Namespace (catalog + provenance), events on NATS JetStream, with lineage and authorization across all of it;
the compute engine and the workflow engine are the user's (ADR 0154, ADR 0155).
Any modality — text, image, audio, video, embeddings, or one nobody has written yet — is a first-class
citizen: bytes in, a governed table out, lineage emitted. The workloads that write it (audio, image and text alike)
are clients in repositories of their own; no single one of them is the platform, and if any file here reads as though
one is, that file is wrong.

**It is NOT an HTR system, and it belongs to no institution.** Never describe it as either. A data type
must never enter a shared seam — the catalog, write governance, maintenance, lineage, the events — and the test for every one of those is *would this be right for audio?* If an answer
needs a modality's name, it belongs in the workload that writes it, outside this repository. An organisation name is
only ever an external identifier someone else owns — a model repo, a source URL, the GitHub org — never
a description of what rask is.

Key facts that aren't obvious from any single file:

- **LANCE ONLY, ALWAYS — a permanent ruling (owner, 2026-08-15), not a current-scope note.** The catalog
  stores Lance tables and **no other format, ever**. A create naming a non-Lance format is refused 400
  at the door (`core/formats.py::reject_unsupported_properties`; pinned by
  `tests/integration/test_a_malformed_create_holds_no_idempotency_key.py::test_a_keyed_shape_refusal_lets_the_corrected_retry_run[a-non-lance-format]`) —
  that 400 is the final answer, not a gap awaiting Parquet/Iceberg/Delta support. This is load-bearing,
  not a preference: the catalog is deliberately format-AWARE (imports pylance, serves the data plane
  in-process, coordinates commits), and all three are only sound because the format is closed. It is
  also why a table's commit needs no database — Iceberg puts the commit pointer IN the catalog so every
  commit is a DB transaction, while Lance puts the CAS in the object store: the manifest's put-if-absent is
  the commit point, and the catalog's own governance records, rows in Postgres, are not (ADR 0230 §3). A second format would
  reintroduce exactly the requirement this architecture is built to avoid. Anyone needing Iceberg
  interop should use Polaris or Lakekeeper; it is a road not taken, not a backlog item.

- **A Lance APPEND never names a file version.** A create names `data_storage_version="2.2"` and
  `enable_stable_row_ids=True` (both create-time-only through pylance); an append inherits the table's
  version. On pylance 12, 13 and 14.0.3 an append or fragment commit whose files are at another version is
  COMMITTED and stamps reader flag 256 (mixed data file versions), which no operation removes:
  maintenance refuses the table, and pylance 11 and lancedb 0.34 cannot open it, while lancedb 0.41.0
  can (`lance_docs/PROVENANCE.md`). The catalog's `version/create` (a stock client's commit, ADR 0157) and the register door refuse
  such a set (`lakehouse.lancekit.features.describe_foreign_data_file_versions`), and the maintenance
  counter `maintenance.datasets.mixed_file_versions` pages on one. From pylance 13, `update()`,
  `merge_insert().data_storage_version()` and `compact_files()` also take a `data_storage_version` that
  can stamp the flag: a stock client's such commit is refused at `version/create`, and rask code never passes it.
- **A workload is the user's, and the platform knows nothing about it.** Whatever a workload's stage graph, model or output format is, it reaches the platform as a client of the catalog's doors: bytes in, a governed table out, lineage emitted.
- **The estate is AUTHENTICATED.** `chart/values.yaml` defaults auth ON, every service mixes in `GovernedAuthSettings`,
  and `chart/templates/route.yaml` publishes every `/api/*` prefix at the edge. Owner ruling 2026-08-26: authenticated is the truth, the ungated services get the door
  their siblings share, and body caps + rate limiting land as one seam rather than per route (the catalog's
  `lakehouse.service_app.body_limit` cap and its write-concurrency shed).
  **rask runs no edge process** (ADR 0165): the platform's
  Gateway (Kubernetes Gateway API) serves the chart's HTTPRoutes (`chart/templates/route.yaml`), which route each
  public `/api/*` prefix straight to its service's app port, forwarding the path as it was sent, which the service
  strips its public prefix from itself (table: `rask.apiRoutes` in `chart/templates/_helpers.tpl`),
  and each service authenticates every request itself. The chart's HTTPRoute `rask-console`
  (`chart/templates/console.yaml`) sends `/` to the console's web pod on the same Gateway, and the `/api/*` and `/dex`
  routes are longer prefixes that keep winning, so the browser reaches every API same-origin with its bearer and no
  CORS. On k3s the Gateway
  is Traefik's Gateway provider (`deploy/k3s/traefik-gateway.yaml`, Gateway `traefik-gateway` in `kube-system`).
- **State surface:** the lakehouse (Lance datasets on S3; RustFS in development, `rask-rustfs`, ADR 0168) governed by the catalog, and the platform's **Postgres**, which serves OpenFGA's database and the catalog's own (database `catalog`, schema `rask`). The chart runs no Postgres (ADR 0228): it names the platform's by `postgres.externalHost`, and development and CI get a stock server from the `postgres` fixture (`deploy/fixtures/postgres`), whose provisioning Job creates the catalog's database, its three base roles (`rask_migrator`, `rask_catalog`, `rask_maintenance`), which log in as nobody, and the issuer `rask_issuer`, as the platform's DBA does in production; every session is an expiring credential the secret store's database engine issues as the issuer (ADR 0230 §8) (`docs/OPERATORS.md`). **The catalog's governance records move into that database kind by kind** (ADR 0230): principals, roles, data contracts, maintenance policies, projects, warehouses (each holding its bucket's claim) and the declared grants are rows (`rask.principals`, `rask.roles`, `rask.contracts`, `rask.maintenance_policies`, `rask.projects`, `rask.warehouses`, `rask.declared_grants`), a table's and a namespace's deletion protection and its trash (dropped, deadline, the step a drop, undrop or release still owes) are columns of its own row (`rask.governed_objects`; a drop a stopped request left owed is completed by the catalog's own timer, `catalog-owed-steps`), a table's row holds its location (`claimed_path`, one row per place, none containing or beneath another) and the change of its name a door owes (`owed_step`), which the same timer settles on what `__manifest` shows where a request stopped, a data directory it registered is a row of `rask.data_directories`, a table's base record (the foreign bases it may declare, keyed by its location) is `rask.base_records` with its `rask.base_entries`, a registered clone's ending (the tags on its sources a door that ends it must release, written with that door's mark and finished by the catalog's finish door) is a row of `rask.clone_endings`, a project's label definitions and the labels its tables and namespaces carry are rows of `rask.label_definitions` and `rask.labels`, an erasure obligation is a row of `rask.erasure_obligations`, kept past its table's end, and the release of what pins its residual a row of `rask.erasure_releases` under it, written in the transaction that releases the obligation and owes its notices, and maintenance reads the policies, the two registries, the table rows and the trash on a credential of its own as `rask_maintenance`, and writes its due list, cadence stamps and each table pass's last outcome (`rask.maintenance_due`, `rask.cadence_stamps`, `rask.maintenance_outcomes`, which the catalog's tasks door reads), each deleted with its table's row, the drift report's last counts (`rask.drift_counts`), the holds it takes on a table's history (`rask.history_holds`) and the events it owes the bus (`rask.events_owed`, insert alone), and it deletes rows of `rask.committed_files`; the object store holds no record of the catalog's own. The schema is applied by the release's migration Job (`python -m catalog.schema migrate`: Alembic, every pending revision in one transaction behind an advisory lock), and a catalog pod refuses to start against a schema behind its image, or one whose floor, the oldest image it still serves, is above it. Provenance is the catalog's (ADR 0231): each commit it announces leaves rows of its run and inputs (`rask.provenance`, `rask.provenance_links`, `rask.provenance_declared`, `rask.provenance_tables`), which its lineage doors (`GET /management/v1/table/{id}/upstream`, `/downstream`, `/provenance`) and erasure read; a follower reads new commits at the catalog's commit feed (`GET /management/v1/commit-events`), and a lineage graph tool is a client's, following that feed with an account of its own. **No Redis**; the catalog publishes every event on NATS JetStream over its own connection (`lakehouse.events.bus`), maintenance's among them, which maintenance writes as rows owed to the bus, and each service takes its deliveries on a connection of its own, from the durable consumers the chart's stream Job declares (each catalog replica follows its control topic by reading the stream by sequence). The Helm chart in `chart/` is the single deploy artifact for both local k3s and production, and installs no operator: the External Secrets Operator and NATS JetStream are prerequisites, installed in development from `deploy/fixtures`, each its own release. No compute engine is in the chart (ADR 0153, ADR 0155): the engine is bring-your-own, and the product chart names no part of it — no address, token, scrape job, alert or network peer (ADR 0189). `make k3s-up` installs the lakehouse with its console and no client (XC-183, ADR 0193). Local deploy: `make k3s-install`, `make dev-registry` and `make dagger-engine` (one-time), then `make k3s-build` and `make k3s-up`, which pulls from `K3S_REGISTRY` (default `localhost:5000`) at the tags `deploy/values-live-pins.yaml` pins; `make k3s-down` uninstalls rask's release and leaves the fixtures and their volumes. See `docs/architecture/deployment.md` and `chart/README.md`.
- **Observability (optional, `observability.enabled`):** the product chart renders **no OTel Collector** (ADR 0215). Each lakehouse service (catalog, maintenance-worker) exports plain OTLP/HTTP straight to **`observability.export.endpoint`**, the platform's OTLP gateway, as itself: every export presents the pod's projected ServiceAccount token for `observability.identity.audience` (`rask-otlp`) as a bearer, through the OTel SDK credential entry point `rask_service_account` (`lakehouse.governed.otlp_identity`), so no telemetry secret exists. The governance trail is the `lance.audit` instrumentation scope; routing it to its own table, tailing pod logs and scraping OpenFGA are the gateway's. In development the gateway is the `observability` fixture's Collector (Service `otel-collector`, `http://otel-collector.observability:4318`, `deploy/fixtures/observability/chart/templates/collector.yaml`): it verifies the token against the cluster issuer's keys, splits the audit scope into GreptimeDB's `lance_audit`, ships pod logs (`file_log`, the single log shipper), scrapes OpenFGA, and takes OpenFGA's traces on an unauthenticated OTLP/gRPC port that feeds no log pipeline. **The store, dashboards and alerting are the platform's, not the chart's** ([[XC-127]], ADR 0153): the alert rules are an artefact of their own, `deploy/alerting/rules.yml` (promtool-proven by `make alert-rules-check`, replayed against GreptimeDB by `make alert-rules-drill`), for the platform's evaluator. Development gets the chain from the `observability` fixture (`deploy/fixtures/observability`, namespace `observability`): the gateway Collector → GreptimeDB (`greptimedb.observability:4000`, local volume, retention Job) → Perses (rask's dashboards) and vmalert → Alertmanager, which `deploy/values-local.yaml` names. Standard OTLP throughout (not OTel-Arrow).
- **The lakehouse runs no ingest, no stage, no training and no engine (ADR 0154, ADR 0155).** Data enters through the catalog's namespace doors and the catalog announces each committed write; nothing inside the lakehouse reacts to that announcement by copying rows into the next table — a user's pipeline does, on its own compute. Ingest of an external source is a bring-your-own client job that commits through the catalog, built in the client's own repository; data reaches the lakehouse only from a client speaking the namespace doors; the live lane `tests/e2e-py/test_a_bring_your_own_pipeline_runs_end_to_end.py` is such a client, seeding a table with stock pylance on the credential the catalog vends. A create that commits no rows is a DDL event, and one that commits rows is announced as a write (LH-492). **No table carries a workload-shaped schema**: a governed row needs no column, because its run and inputs ride the commit as `rask.*` transaction properties (ADR 0156 C9, LH-225); the platform names no column, every column is the writer's, and a column a consumer relies on is held by the table's data contract (ADR 0212). A workload's own output shape belongs to the user's pipeline.
- **Source bytes are a WORKLOAD concern.** A workload may read from S3, an HTTP endpoint, a read-through cache, anywhere — the platform takes data only through the catalog's namespace doors and does not care where the bytes came from. A workload's source and sink adapters are its own code; the platform ships none and has no privileged ingress for any particular protocol.

## Conventions

- **The console calls `/api/*` same-origin, in development too.** `vite dev` proxies `/api` to `RASK_EDGE_URL` (default `http://localhost:8080`, an edge: `make dev-k3s` port-forwards k3s Traefik's Service there); the built app is served by `serve.ts` behind the platform's Gateway. See `.claude/skills/rask-services-fleet` and `rask-frontend`.
- **Pytest import mode is `importlib`** (`--import-mode=importlib` in `pyproject.toml`). Test paths are globbed (`testpaths` names `packages/*/tests`, `services/*/tests` and the four root suites), not discovered from the rootdir.
- **Ruff line length is 160**, not 100. Selected rule families include `ANN` (annotations); tests are exempted via `per-file-ignores`.
- **oxfmt uses tabs**, single quotes, `printWidth: 100` — defined in `frontend/.oxfmtrc.json`, applied across the console. Prettier is gone.
- **The JS workspace runs plain bun scripts** (`frontend/package.json`): `build` builds the console (which compiles `@ui-kit/core` from source), and `check`/`lint`/`fmt`/`fmt:check`/`test` run each member's own script through `bun run --filter '*'`. The one member is the console (ADR 0223); code with one consumer lives in that consumer (ADR 0201). Only `knip` stays root-level, because it analyses the whole JS graph at once.
- **The console is a client-rendered single-page app, Svelte 5 strict.** Every `.svelte` change is validated with the Svelte 5 skills + the `svelte` MCP autofixer. Its CSP is strict (no `unsafe-eval`): a dependency that builds code at runtime breaks under it, which is why `frontend/patches/` carries an apache-arrow patch.
- **`ty` is configured with `error-on-warning = true`** — typecheck warnings fail CI.
- **Comments are few and say why, never what changed** (owner, 2026-08-30 and 2026-12-22; ADR 0044). The default is no
  comment and a docstring of one line. A sentence stays when a reader would do something wrong without it: what a caller
  must know and the signature does not say (what is refused and with which error, a limit, a unit, what is left behind on
  failure), or a reason the code cannot show (a security rule, a race, an upstream behaviour with the version it was seen
  on). A measurement stays beside the constant it explains. Out of code: what the code or its comment used to be, ticket
  ids, dates, who decided, a defence of a choice nobody questions, and another component's decision. A sentence the code
  contradicts is replaced, never annotated. What the past explains goes in an ADR under `docs/adr/` or the commit message.
  `scripts/comment_history_gate.py` checks the lines a change adds, and passing it is a floor: the test is that the
  sentence makes sense to someone who saw neither the previous version nor the review that changed it. A reason nobody
  stated or measured is left out.
- **The code names no reference product** (owner, 2026-11-07: "I don't like you mentioning lakekeeper in code"). A
  comment, docstring, test, chart value or script states the rationale itself; the comparison with Lakekeeper (or any
  catalog the research reads) stays in questions, ADRs, `docs/`, issue bodies and commit messages.
  `scripts/code_names_no_reference_product.py` enforces it in `make lint` and `dagger call lint`.

## Agent skills

### Issue tracker

GitHub Issues of this repository, one issue per row (`LH-243: …`), ordered by the pinned `Phase 1 map` issue. See `docs/agents/issue-tracker.md`.

### Workflow (the mattpocock skills, plugin `mattpocock-skills`)

Work moves idea → ship along one path, and `/ask-matt` explains any step. Every step holds its output to the four
facts in § Engineering principles, GitOps first (GitOps, cloud native, Lance-namespace/table-idiomatic, zero trust):

1. `/grill-with-docs` sharpens an idea by interview and records terms in `CONTEXT.md` and decisions as ADRs.
2. `/to-spec` writes the spec as an issue; `/to-tickets` splits it into rows with native blocking edges.
3. `/implement <#row>` builds one row: `/tdd` red-green slices at the seams, the type checker and single test
   files as it goes, the full suite once, then `/code-review` (Standards and Spec reviewers in parallel; one
   round, every finding in the row's own code fixed), then a commit. `/clear` between rows.
4. `/triage` admits rows nobody on the team wrote; `/diagnosing-bugs` takes a hard bug to a red test first.

**Every row, whoever works it, follows the collaboration rules in `docs/agents/issue-tracker.md`:**

- **Claim first.** `gh issue edit <n> --add-assignee @me` is the first write, before a branch or a test. An
  assigned row is its assignee's; take the next one from the map's frontier (first unassigned, unblocked row).
- **Coherent rows ship together, straight to `main`** (owner, 2026-10-14: one person works the repo, and a CI round
  costs 30-40 min for nothing the local gates miss; owner, 2026-11-07: "bunching tickets that are coherent or similar
  and just doing them", since a commit, build, deploy and read-back per small row is time spent on ceremony). Open rows
  that touch the same seam or the same deploy go into one change: one review round, one commit on `main` that names
  each row with `Refs`, the local gates once (the full offline suite, `ruff`, `ty`, `make lint-imports`, the comment
  gate, `make openapi` when a route changed), one push, one build, one deploy, and a read-back that proves each row's
  closes-when. No PR. A real defect found while working is fixed in that change when it is in or next to the work,
  case by case, rather than written down for later (owner, 2026-11-07: "why not just fix them").
- **Reference a row with `Refs #n`, never a closing keyword.** `Closes`/`Fixes` in a commit or a PR body closes the
  issue on push or merge, and a row closes only when its fix is deployed and read back live: close it by hand
  with a comment naming the helm revision.

### Triage labels

The five default roles (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: root `CONTEXT.md` plus `docs/adr/`. See `docs/agents/domain.md`.

## Claude Code project config

- All project-local config lives under `.claude/`. **No `.mcp.json` at repo root** by design — the svelte MCP server is registered at `local` scope via `make claude-bootstrap` (idempotent). The install command in the `Makefile` is the source of truth for which MCP servers this project needs.
- `.claude/settings.json` is committed (team-shared: `enabledPlugins`, `extraKnownMarketplaces`, permissions, hooks). `.claude/settings.local.json` is gitignored (personal overrides + local-scope MCP).
- **Shared skills come from the `ra-skills` marketplace** (language/toolchain: writing-python, fastapi, dagger, dockerfile, otel, testing-python, turborepo, zensical-_, …) — not vendored; `make claude-bootstrap` installs them, and you change one by editing it in ra-skills. **rask's own project skills are vendored in `.claude/skills/`** — they describe rask internals and evolve with the code, so edit them in place (the same way ra-hcp keeps its `hcp-*` skills local). Route by plane:

| Working on | Skill |
| --- | --- |
| Where code belongs; workspace globs; `pyproject.toml`; a new member or deployable | `rask-architecture` |
| The cluster route, an endpoint's public prefix, a 404/401/403 through `/api/*`, ports | `rask-services-fleet` |
| A catalog endpoint, the spec's error codes, the hierarchy guards, trash/protection, maintenance | `rask-lance-catalog` |
| The console: a route, sign-in, data fetching, the CSP, the frontend gates and e2e | `rask-frontend` |
| `@ui-kit/core` in the console, tokens, `class=`, an unstyled page, the appearance | `rask-styling` |
| Whether a feature's outcome can reach a PERSON — emitting a run/control event a notifier targets by, someone who should have been told and was not, a new `ControlAction` | `rask-notifications` |
| Reaching for Dapr, or for a queue, schedule, lock, config or secret seam: the lakehouse runs no Dapr, and where each such need is met | `rask-dapr` |
| An authorization model, tuples, `.fga` files | `openfga` |
| The catalog's database: a table, a migration, an index, a lock, a query, a pool or a credential | `postgres-skills:postgresql-best-practices`, its references read in full, beside `rask-lance-catalog` |
| RustFS: the dev/CI fixture, its security, admin API, S3 behaviour, operations | `rask-rustfs` |
| Writing, changing, deleting or auditing any test; a test audit or prune | `testing-python` + `rask-testing` |
| Anything under `chart/`, a subchart or CRD, `helm upgrade`, a value that never reaches a pod, the 1 MiB release ceiling | `rask-helm` |
| Lance's own API (write, scan, index choice) or a table's health | `lance-user-guide`, `lance-table-maintenance`: upstream's, pinned in `skills-lock.json`, `lance_docs/` still the authority. On a governed table only `doctor.py`'s read-only check applies; its compaction, index update and cleanup are rask maintenance's pass and its due list (`GET /management/v1/maintenance/due`), committed through the catalog's doors, so `maintain.py submit` never runs against the estate |

These skills are maintained against the code and **will drift** — when you find a claim that contradicts a file, fix the skill in the same commit as the code. A correction replaces the wrong sentence in place; the section does not grow.
- See `.claude/README.md` for the full plugin/marketplace/MCP surface and bootstrap steps.
