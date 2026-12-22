# rask

**rask** is an agnostic, multimodal lakehouse: Lance tables governed by a catalog, with lineage, authorization
and events across them. Any modality (text, image, audio, video, embeddings) is a first-class citizen:
bytes in, a governed table out, lineage emitted. The lakehouse runs no compute and no workflow engine of its own;
every write, from whatever engine the user brings, comes in through the catalog's Lance Namespace doors.

It is a polyglot monorepo split into three language-pure planes: the Python plane, managed with
[uv](https://docs.astral.sh/uv/) (Python 3.15; reusable **`packages/`** libraries plus runnable
**`services/`**), the JS/TS plane under **`frontend/`**, managed with [Bun](https://bun.sh), which holds the
console, and the Go module **`operator/`**, the rask operator. Each deployable has one dockerfile under
`.docker/`, and Dagger builds every image.

## What it does

```mermaid
flowchart LR
    pipe["A user's pipeline<br/><sub>on its own compute</sub>"] -->|"namespace doors"| cat["Catalog<br/><sub>write governance · FGA</sub>"]
    cat --> store[("Lance tables<br/>S3")]
    cat -->|"commit feed"| notif["A notifier<br/><sub>a client, bring your own</sub>"]
    cat -->|"commit feed"| graph["A lineage tool<br/><sub>a client, bring your own</sub>"]
    maint["Maintenance<br/><sub>expiry · purge · reconcile</sub>"] --> store
    ui["The console<br/><sub>the lakehouse's own UI</sub>"] --> cat
```

1. A client (the user's pipeline, an ingest job, a notebook) writes through the catalog's **Lance Namespace** doors;
   the catalog authorizes it on **OpenFGA** and judges it in its own write path (the opt-in run rule, the
   table's data contract); a project classifies its tables and namespaces with labels it defines.
2. The catalog announces every committed write as an **OpenLineage** event and serves the commit feed a pipeline
   polls (`GET /management/v1/commit-events`), keeping each commit's run and inputs as provenance it answers a table's
   upstream and downstream from ([Lineage](LINEAGE.md)); a client's lineage
   tool draws its graph from the feed, and a client's notifier tells the right person from the fields each event names
   ([the contract](COMMIT-EVENTS.md#telling-people-the-notifier-contract)).
3. **Maintenance** expires versions, purges trash, scans for orphans and reconciles stores.
4. The **console**, the lakehouse's own UI shipped by the product chart, is a single-page app with no backend of its
   own. It signs a person in with PKCE and reads the catalog with that person's bearer, through the cluster
   route: the platform's Gateway serves the chart's HTTPRoutes, one per public `/api/*` prefix, and `rask-console` at
   `/`. Its bell lists the person's own writes in that tab.
5. The **rask operator**, installed as its own release, reconciles the projects, warehouses, roles and grants declared as
   Kubernetes resources through the catalog's doors
   ([ADR 0235](adr/0235-the-rask-operator-declares-projects-warehouses-roles-and-grants-as-kubernetes-resources.md)).

## Where to go next

- **[Getting Started](getting-started/index.md)** — install, run it locally, and deploy to k3s.
- **[Architecture](architecture/index.md)** — how the catalog, maintenance, the console and storage fit together.
- **[Write Governance](WRITE-GOVERNANCE.md)** — what the catalog enforces on a write.
- **[Repository Layout](architecture/layout.md)** — the packages and services, and where code belongs.
- **[Storage](reference/storage.md)** — `lakehouse.storage`, with its API generated from the docstrings.

!!! note "Audience"
    These docs describe the system as it is. Decisions and their history are in the
    [decision records](adr/README.md).
