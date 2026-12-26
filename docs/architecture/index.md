# Architecture Overview

rask is a data-type-agnostic, multimodal lakehouse: Lance tables governed by a catalog, with lineage, authorization
and events across them. This section describes the system as it runs today.

## One-paragraph summary

The **catalog** serves the Lance Namespace REST specification (`lance_docs/ns_catalog/spec.yaml`) over Lance datasets
on S3, organised as `project > warehouse > namespace > table`. It runs as two Deployments of one image, and the requests
that read or rewrite rows are answered by the second one's pods
([ADR 0239](../adr/0239-the-doors-that-read-or-rewrite-rows-run-in-pods-of-their-own.md)). Every write enters through its namespace doors, is
authorized on **OpenFGA**, and is governed in the catalog's write path, which is where the opt-in run rule and a table's data contract
live ([ADR 0155](../adr/0155-the-medallion-is-tier-governance-in-the-catalog.md),
[ADR 0211](../adr/0211-labels-a-project-defines-replace-tiers-and-the-run-rule-stands-alone.md)); how a project layers
its data is its own vocabulary, kept as labels it defines. The catalog announces each
committed write as an OpenLineage event on **NATS JetStream** and serves those announcements at its commit feed
(`GET /management/v1/commit-events`). It keeps each commit's run and inputs as **provenance** rows of its own database
and answers a table's upstream, its downstream and the run behind a version from them; a lineage graph tool is a
client's, which follows the feed ([ADR 0231](../adr/0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md)).
The lakehouse runs no notifier: a client that tells people about the events targets them from the fields the events
name ([the contract](../COMMIT-EVENTS.md#telling-people-the-notifier-contract)).
**Maintenance** expires versions, purges trash, scans for orphans and reconciles stores. Moving data between tables,
ingest and training are the user's pipeline, on the user's own compute and orchestrator
([ADR 0154](../adr/0154-the-lakehouse-runs-no-ingest-and-no-workflow-engine.md)). The HTTP backend sits behind the
**platform's Gateway** (Kubernetes Gateway API), whose HTTPRoutes the chart renders, one per public `/api/*` prefix
([ADR 0165](../adr/0165-the-edge-is-the-platforms-gateway-api.md)). The **console**, the lakehouse's own UI, is a
SvelteKit 3 + Svelte 5 single-page app with no backend of its own, shipped by the product chart: the browser signs in
with PKCE and calls the same public doors any client uses with its bearer, and the chart's HTTPRoute `rask-console`
serves its static files at `/` on the same Gateway
([ADR 0193](../adr/0193-the-inbox-is-retired-and-the-console-joins-the-product.md)).

## Component map

```mermaid
flowchart TB
    browser["Browser · the console<br/><sub>frontend/console, static files</sub>"] -->|"/api/* with its bearer"| gw["Platform Gateway · HTTPRoutes<br/><sub>chart/templates/route.yaml</sub>"]
    gw --> web["rask-console<br/><sub>the console's static files, at /</sub>"]
    gw --> door
    client["A user's pipeline<br/><sub>its own compute</sub>"] -->|"namespace doors"| door
    op["rask operator<br/><sub>its own release</sub>"] -->|"tenant<br/>resources"| door
    door["rask-catalog<br/><sub>write governance; every request enters here</sub>"] -->|"requests that read<br/>or rewrite rows"| rows["rask-catalog-rows<br/><sub>the same image, a memory limit of its own</sub>"]
    maint["maintenance"] -->|"its doors"| door
    door --> fga[("OpenFGA")]
    rows --> fga
    door --> stores
    rows --> stores
    maint --> stores
    subgraph stores["what the catalog and maintenance both use"]
        direction TB
        pg[("Postgres · governance<br/>records, provenance")]
        s3[("S3 · Lance tables")]
        bus[("NATS JetStream · events,<br/>maintenance's work queue")]
    end
```

## Key facts

- **The catalog is the only way in.** No lakehouse service fetches source bytes or writes a governed table except
  through the catalog's namespace doors, so write governance cannot be bypassed. What it enforces is in
  [Write Governance](../WRITE-GOVERNANCE.md).
- **The estate is authenticated.** Every service verifies an OIDC token (Dex in development) and authorizes on OpenFGA;
  the chart turns auth on by default and refuses a half-governed render. The console calls `/api/*` on the cluster
  route with the signed-in person's bearer, and the route sends each prefix straight to its service; no process at the
  edge holds a token, so every 401 and 403 comes from the service.
- **Compute is bring-your-own.** The lakehouse imports no `ray` and no client (the import contract
  `the-lakehouse-knows-no-client`). A compute engine, its companions and a workload's model environment are clients
  outside this repository.
- **State** is the Lance tables on S3 (RustFS in development), plus the platform's Postgres, which serves OpenFGA's
  database and the catalog's own, the provenance rows among them. The
  Helm chart in `chart/` deploys rask's own services; NATS, the object store, the secret store and the
  observability store are prerequisites the platform runs.

## In this section

- **[Monorepo Layout](layout.md)** — the three language-pure planes and what lives where.
- **[Deployment](deployment.md)** — prerequisites, clusters, container images, CI, and how it ships.
- **[Ingest and Data Movement](ingest-and-data-movement.md)** — where data enters and who moves it between tables.
- **[Comparison with Lakekeeper](lakekeeper-comparison.md)** — what each does, crate by crate, and which gaps are open.
