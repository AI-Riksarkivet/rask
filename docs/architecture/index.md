# Architecture Overview

What each part of rask is for, in one table, stands on [the front page](../index.md#what-each-part-does). This page says
what runs, how the parts reach each other, and which rules hold everywhere.

## What runs in the cluster

`kubectl get pods` on a development install shows these. Their names start with the release's name, `rask`. A stand-in is
what development installs for a service that the platform runs in production.

| Program | What it does | Whose |
| --- | --- | --- |
| `rask-catalog` | The catalog. Every request enters here. | rask |
| `rask-catalog-rows` | The same program again, for the requests that read or rewrite rows. A large one can fill its memory without disturbing the others ([ADR 0239](../adr/0239-the-doors-that-read-or-rewrite-rows-run-in-pods-of-their-own.md)). | rask |
| `rask-catalog-migrate-…` | Runs once per release and brings the catalog's database to the shape the release needs. | rask |
| `rask-maintenance-worker` | Maintenance. It works through a list of tables, and checks the whole lakehouse every hour and every night. | rask |
| `rask-console` | Hands the console's files to the browser. The browser asks the catalog, this program does not. | rask |
| `rask-operator` | Creates the projects, warehouses, roles and grants git declares. A release of its own. | rask |
| `rask-issuer-mirror` | Passes on the cluster's public keys, with which OpenFGA and the development store check who is calling. It runs only where the cluster does not publish them. | rask |
| `rask-openfga` | OpenFGA, which answers who may do what. | the platform's, or the chart's own |
| `rask-nats-…` | The bus: events, and maintenance's list of work. | stand-in |
| `rask-nats-signer` | Gives each service a login to the bus that expires. | stand-in |
| `rask-postgres-0` | The database server: the catalog's records, and OpenFGA's. | stand-in |
| `rask-rustfs-0` | The object store with the tables' files. | stand-in |
| `rask-dex` | The sign-in. | stand-in |
| `rask-openbao` | The secret store: signing keys, and database logins that expire. | stand-in |
| `external-secrets-…` | Brings a secret from the store to the pod that needs it as a file. | stand-in |
| `otel-collector`, `greptimedb`, `perses`, `vmalert`, `alertmanager` | Take the telemetry, keep it, draw it and raise the alarms. | stand-in |

## How they work together

- **A write enters through the catalog's Lance Namespace doors** (`lance_docs/ns_catalog/spec.yaml`), whoever makes it. Its
  name says where it goes: `project > warehouse > namespace > table`. The catalog checks the caller's token, asks OpenFGA,
  and judges the write by the run rule and the table's data contract
  ([ADR 0211](../adr/0211-labels-a-project-defines-replace-tiers-and-the-run-rule-stands-alone.md)).
- **Each commit is announced**, as an OpenLineage event on NATS JetStream, and served at the commit feed
  (`GET /management/v1/commit-events`). A pipeline, a lineage tool or a notifier follows that feed
  ([the contract](../COMMIT-EVENTS.md)).
- **Each commit's run and inputs stay in the catalog's database** as provenance. A table's upstream, its downstream and the
  run behind a version are answered from there
  ([ADR 0231](../adr/0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md)).
- **Maintenance** expires versions, purges the trash, looks for files no table names and compares the stores. It lists the
  tables a compaction or an index build would help, and your own job runs it
  ([ADR 0162](../adr/0162-the-lakehouse-builds-nothing-maintenance-decides.md)).
- **Moving data between tables, ingest and training are the user's pipeline**, on the user's compute
  ([ADR 0154](../adr/0154-the-lakehouse-runs-no-ingest-and-no-workflow-engine.md)).
- **The platform's Gateway stands in front** and sends each public `/api/*` prefix to its service and `/` to the console
  ([ADR 0165](../adr/0165-the-edge-is-the-platforms-gateway-api.md)). The console signs a person in in the browser and calls
  the same doors as any client, with that person's token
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
