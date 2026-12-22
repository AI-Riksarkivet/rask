# Monorepo Layout

rask is a monorepo with three **language-pure planes**: Python at the repo root, JS/TS under `frontend/` and Go under
`operator/`. Each plane is its own root (a uv workspace, a Bun workspace, a Go module), and in the Python plane
`packages/` holds libraries and `services/` what runs. Each deployable has one `.docker/<name>.dockerfile`.

The repository holds the lakehouse and its console, the lakehouse's own UI. Every client left it and is recovered from
git history at `64ef118a9`, the last commit that holds every client, when it moves to its own repository; the
notifications inbox is retired ([ADR 0193](../adr/0193-the-inbox-is-retired-and-the-console-joins-the-product.md)).

```mermaid
flowchart TD
    subgraph py["Python plane · repo root · uv workspace"]
        subgraph services["services/ · runnable code"]
            lake["the lakehouse: catalog · maintenance"]
        end
        subgraph packages["packages/ · reusable libraries (no entrypoints)"]
            plh["lakehouse (the lakehouse's one library, with lakehouse.storage and lakehouse.events)"]
        end
        cx["scripts/ · dev + ops tools"]
    end
    subgraph js["frontend/ · JS/TS plane · bun workspace"]
        app["console/ · one single-page app"]
    end
    subgraph go["operator/ · Go plane · one module"]
        op["the rask operator"]
    end
    fpk["@ui-kit/core · the design system (ui, pinned to a commit)"]
    lake --> plh
    app --> fpk
```

## `packages/` — reusable libraries, no entrypoints

`packages/` is the Python plane's. The JS/TS plane has one member, `frontend/console`, and takes its design system,
`@ui-kit/core`, from the `ui` repository at a pinned commit ([ADR 0223](../adr/0223-the-console-takes-its-design-system-from-the-ui-repository.md)).

| Package | Language | Purpose |
|---|---|---|
| `packages/lakehouse` | Python | The lakehouse's one library ([ADR 0195](../adr/0195-the-three-kits-fold-into-one-lakehouse-library.md)), imported by catalog and maintenance and by no client: the lance app factory and what it installs (exceptions, the request's trace (ADR 0209), logging, the probes and the drain, the body cap), the auth plane (`lakehouse.governed`), the naming and the input and credential guards (`lakehouse.arrow_ipc`, `lakehouse.storage.options`), the catalog's records, registries and governance guards, the Lance primitives more than one service reads Lance through (`lakehouse.lancekit`), the events (`lakehouse.events`: the bus, the control and lineage lanes, `signature_doors`, the OpenLineage models and the Ed25519 signing seam) and the address rule `lakehouse.governed.subjects`, and [`lakehouse.storage`](../reference/storage.md), how a process reaches its object store and holds its session there. |

## `services/` · `frontend/console` · `operator/` · `scripts/` — runnable code

| Path | Type | Purpose |
|---|---|---|
| `services/{catalog,maintenance}` | FastAPI | The lakehouse: the governed Lance Namespace catalog with write governance, the commit feed (`GET /management/v1/commit-events`) and the provenance it keeps with each commit (its upstream, downstream and version-provenance doors), and maintenance (expiry, purge, orphan scan, reconcile). |
| `frontend/console` | SvelteKit 3 + Svelte 5 (single-page app) | The console, the lakehouse's own UI, shipped by the product chart (`chart/templates/console.yaml`): static files with no backend of its own, served by its own small Bun server (`serve.ts`) with the runtime `config.json` the chart renders. The browser signs in to Dex with PKCE on the lakehouse's public `rask-console` client, keeps its tokens in memory under a strict Content Security Policy, and calls the catalog's API with its bearer. |
| `operator/` | Go (controller-runtime) | The rask operator ([ADR 0235](../adr/0235-the-rask-operator-declares-projects-warehouses-roles-and-grants-as-kubernetes-resources.md)): it reconciles project, warehouse, role and grant resources (`rask.dev/v1alpha1`) through the catalog's doors, as its own ServiceAccount. Its Helm charts are in `operator/charts/`: the resource definitions, and the operator. |
| `scripts/` | Python + shell | Every dev/ops tool in one place: `k3s-install.sh`, the e2e stack drivers, the estate seed, … No production-state-changing CLIs — data enters and moves only through the catalog's namespace doors. |

## Deployables — one dockerfile each

There is **no `projects/` layer**. One Python image, `.docker/rest-catalog.dockerfile`, runs `uv sync --frozen` against the
**root** `uv.lock` and serves the lakehouse's `catalog` and `maintenance`. The console builds from `.docker/frontend.dockerfile`
(`make console-image`), and the operator from `.docker/operator.dockerfile`, which copies `operator/` alone.

## Workspace membership

The Python plane globs its members — `[tool.uv.workspace] members = ["packages/*", "services/*"]` in the root
`pyproject.toml`. The glob is safe **only because the directories are language-pure**: uv errors on a member without a
`pyproject.toml`, so a mixed directory would force either an enumerated member list or an exclude list. Adding a
Python member is therefore just creating the directory with its manifest — no root file to edit. The JS/TS plane names
its one member, `workspaces = ["console"]` in `frontend/package.json`.

## Toolchain

- **Python** via [uv](https://docs.astral.sh/uv/) (3.15), linted/formatted with **Ruff** (line length 160) and
  type-checked with **ty** (`uv run ty check`).
- **JS/TS** via **Bun** exclusively — `npm`/`npx`/`pnpm` are not on PATH. **oxlint** + **oxfmt** (tabs, single quotes,
  `printWidth: 100`) with `@rsvelte/fmt` for `.svelte`, plus `svelte-check`, each a plain bun script run from
  `frontend/`: `bun --cwd=frontend run lint`.
- **Images** are built by Dagger (`scripts/dagger-image.sh`), never by docker.
- Identifiers and env vars carry **no `ra-` prefix** — env vars are `RASK_*`.
