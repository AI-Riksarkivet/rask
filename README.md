<h1 align="center">LA<img src="docs/assets/lagom-peepo.png" alt="" height="42" align="absmiddle">GOM</h1>

<p align="center"><strong>rask</strong> — an agnostic multimodal lakehouse: Lance tables governed by a catalog, with lineage and authorization.</p>

> ⚠️ **Work in progress — don't use.**

*Lagom* is the Swedish word for "just the right amount" — not too little, not too much. It is the
design rule for this platform: every write governed, nothing over-built, and no capability that cannot
say where its data came from.

A **Lance lakehouse** under Lance Namespace (a governed REST catalog that judges every write in its write path, and
OpenLineage provenance), **events** on NATS JetStream, and **governance** over
all of it — Dex OIDC for identity, OpenFGA for authorization, S3-compatible storage (RustFS in development, the
platform's S3 in production). The lakehouse runs no ingest, no pipeline stage, no training and no workflow engine:
compute and orchestration are the user's, and a pipeline writes every table through the catalog's Lance Namespace
doors like any other client (ADRs 0154 and 0155).

**The platform is workload-agnostic by design.** It stores and governs blobs and multimodal data;
no workload is its identity. Anything that reads bytes, writes a governed table and emits lineage fits the same
shape — text, image, audio, video, embeddings. A workload's model, stage graph and output format are its own and live
outside this repository; no shared seam (the catalog and its write governance, maintenance's work queue, lineage, the
events) names one. The test for any shared seam is *would this still be right for audio?*

This repository holds the lakehouse and its console, nothing else. Every other client (flows, compute and the Ray
engine fixtures, the annotator, the viewer and search with the explorer, table-maintenance, the sealed runners) left
it and is recovered from git history at `64ef118a9`, the last commit that holds every client, when it moves to its
own repository. The notifications inbox is retired, not moved: the lakehouse emits signed events and publishes their
targeting contract for any notifier a client builds (ADR 0193).

Polyglot monorepo: Python via [uv], JS/TS via [Bun] (oxlint + oxfmt), the operator in Go, docs via [Zensical], hermetic builds via
[Dagger] (`.dagger/` — **every image**, local and CI).

## Layout

Three language-pure planes: Python at the repo root, all JS/TS under `frontend/`, Go under `operator/`.

- `packages/` — reusable Python libraries (uv workspace members, no entrypoints): `lakehouse`, the lakehouse's one
  library (the app factory, the auth plane, the naming, the data plane with `lakehouse.storage`, its S3 client, STS
  and URI seam, the events, and the OpenLineage emission and Ed25519 signing seam). The two services import it and
  no client does: a client reaches the lakehouse through its doors and events.
- `services/` — runnable Python services (uv workspace members):
  - **the lakehouse**: `catalog` (governed Lance REST catalog — projects → warehouses → namespaces →
    tables, and the write governance a pipeline's writes pass through: the opt-in run rule, project-defined labels, a
    table's data contract; the provenance of every commit it announces, its lineage doors and the commit feed a pipeline
    or a client's lineage tool follows, ADR 0231), `maintenance` (version expiry, trash purge, the orphan scan,
    cross-store reconcile, and the list of tables due for a bring-your-own compaction or index optimize; ADR 0162)
  - **the edge** is the platform's Gateway (Kubernetes Gateway API), not a rask process: the chart's HTTPRoutes
    (`chart/templates/route.yaml`) send each public `/api/*` prefix to its service, and every service authenticates
    each request itself (ADR 0165)
- `frontend/` — the JS/TS plane; its own Bun workspace root:
  - `console/` — the console, the lakehouse's own UI: ONE SvelteKit 3 + Svelte 5 single-page app with no backend of
    its own, shipped by the product chart (ADR 0193). The browser signs in to Dex with PKCE on the lakehouse's public
    client `rask-console`, keeps its tokens in memory under a strict Content Security Policy, and calls the catalog's
    API with its bearer. Its bell lists the reader's own writes, kept in the tab. A small Bun server
    (`serve.ts`) serves the built files and the runtime `config.json`. It is the workspace's one member: its design
    system is `@ui-kit/core` (`ui`, pinned to a commit, read from source), and it holds its own
    shell (`src/lib/shell`), API client (`src/lib/api`), graph views (`src/lib/flow`) and the workbench's dock
    (`src/lib/dock`, on horizon-layout)
- `operator/` — the rask operator (ADR 0235), a Go module with its own image and its own charts (`operator/charts/`): it
  reconciles project, warehouse, role and grant resources through the catalog's doors
- `scripts/` — all dev/ops scripts (the e2e stack drivers, the estate seed, the chart and store tooling)
- `tests/` — cross-service suites: `unit`, `integration` and `e2e-py` (**live**, `-m e2e`, needs a
  deployed stack)
- `chart/` — the product chart: the lakehouse's services, its console and their configuration, with OpenFGA as its only
  (optional) subchart. NATS JetStream, Postgres, External Secrets, Dex, the object store
  and observability are prerequisites, installed in development from `deploy/fixtures/` (ADR 0153)
- `.docker/` — one dockerfile per deployable; `.dagger/` — the build + CI module; `docs/` — Zensical
  source (the depth lives here)

Python workspace membership is **globbed**: `[tool.uv.workspace] members = ["packages/*",
"services/*"]`. A new directory joins automatically — provided it ships a `pyproject.toml`, or uv
refuses the workspace. `frontend/package.json` names its one member, `workspaces = ["console"]`. The Python image installs from the root lock (`uv sync --package catalog --package maintenance`).

## Quick start

On a new computer, `scripts/new-machine.sh` walks through all of it: the toolchain, the clone, a handover kit
from the old machine (memory, `.env`, local branches), and the k3s estate installed from empty.

```bash
make install     # bun --cwd=frontend install + uv sync --all-packages + git hooks + make k3s-deps + make claude-bootstrap
make build
make test        # offline suites (deselects the live `e2e` mark)
make check       # fmt + lint + lint-imports + typecheck + knip + fga-test + go-fmt + operator-check + chart-docs-check + openlineage-models-check + audit-schema-check
```

## Run locally

```bash
make dev         # the console with Vite HMR, /config.json from frontend/console/dev/config.json, /api → RASK_EDGE_URL (default :8080)
make dev-k3s     # the same against the in-cluster Gateway and Dex, k3s Traefik on :8080 (reused when it already serves /dex)
```

The lakehouse services (catalog, maintenance) need NATS, OpenFGA and an object store, so they run on
k3s, and the console reaches them through the cluster's Gateway (`make dev-k3s`).

## Clusters

The chart in `chart/` is the single deploy artifact for both.

- **k3s** — the long-lived local/single-node deploy, and where the live estate runs:

  ```bash
  make k3s-install                       # one-time host bootstrap (sudo)
  make dev-registry dagger-engine        # one-time: the image registry, and the Dagger engine that pushes to it (sudo)
  make k3s-build                         # build each image git pins that the registry lacks
  make k3s-up                            # the fixtures, then rask's release (the lakehouse and its console) from git's values
  make k3s-operator k3s-tenants          # the rask operator, and the projects and warehouses git declares
  make k9s                               # inspect it
  make k3s-down                          # uninstall rask's release; the fixtures and their volumes stay
  ```

- **kind** — throwaway and CI-shaped, used by the live-proof jobs:

  ```bash
  make e2e-ci        # governed kind stack + the live e2e suites (== CI e2e-stack job): every image the render side-loads
                     # is a Dagger-built tarball loaded with `kind load image-archive`, no docker
  make kind-up / kind-down                         # create or delete the bare kind cluster
  ```

> Both clusters can exist at once, and a bare `kubectl` may reach the **kind** one. The k3s release
> lives at `KUBECONFIG=~/.kube/k3s.yaml`, the owner-only copy of k3s's admin kubeconfig that `make k3s-install` writes —
> the Makefile already sets it.

**Dagger builds every image — never `docker build`.** `dagger call image --name=<stem>` for anything in `.docker/`
(`frontend` is the console's image, `make console-image`); `scripts/dagger-image.sh` is the single seam. The
dockerfile stays the source of truth, so a build cannot behave one way locally and another in CI.

## Security scanning

```bash
make audit          # osv-scanner over every lockfile + .dagger/go.mod
make scan-config    # trivy misconfig + secret detection over dockerfiles + chart
make scan-secrets   # trufflehog over git history (gates on VERIFIED credentials only)
make scan-image NAME=rest-catalog
```

## CI

`.github/workflows/ci.yml` calls the Dagger module's real functions — `lint`, `typecheck`, `openapi`,
`test`, `charts`, `frontend`, `scan-*` — plus the kind-backed live jobs (`make e2e-ci`) and the console's
Playwright suite. Everything hermetic runs identically on your machine: `dagger call <fn>` == the CI step.

## Common Make targets

| Target                                  | What it does                                                         |
| --------------------------------------- | -------------------------------------------------------------------- |
| `make install` / `make build`           | Install the Python and JS/TS planes / build everything               |
| `make test`                             | pytest offline (`-m "not e2e"`)                                      |
| `make check` / `make ci`                | fmt, lint, lint-imports, typecheck, knip, fga-test, go-fmt, operator-check, chart-docs-check, openlineage-models-check, audit-schema-check / + tests |
| `make dev` / `make dev-k3s`             | The console with Vite HMR / against the in-cluster Gateway           |
| `make console-image`                    | The console's image through Dagger                                   |
| `make k3s-up`                           | The long-lived k3s deploy, from the dev registry at the pinned tags  |
| `make kind-up` / `make kind-down`       | Throwaway kind cluster lifecycle                                     |
| `make e2e-ci`                           | The guarded live proofs (kind)                                       |
| `make dev-gc`                           | Reclaim the dev loop's two disk leaks (Dagger cache + dev registry)   |

See the `Makefile` (`make help`) for the complete list; `docs/` carries the depth
(`docs/architecture/layout.md`, `docs/architecture/deployment.md`).

[uv]: https://docs.astral.sh/uv/
[Bun]: https://bun.sh
[Zensical]: https://zensical.com
[Dagger]: https://dagger.io
