<h1 align="center">LA<img src="docs/assets/lagom-peepo.png" alt="" height="42" align="absmiddle">GOM</h1>

<p align="center"><strong>rask</strong> — an agnostic multimodal lakehouse: Lance tables governed by a catalog, with lineage and authorization.</p>

> ⚠️ **Work in progress — don't use.**

<!-- --8<-- [start:what] -->
rask keeps tables of any kind of data: text, pictures, sound, video, vectors. The tables are files in your own object
store, in the open [Lance](https://lance.org) format. People and programs reach them through one catalog. It decides who
may read and write what, keeps older versions so that you can go back, and remembers what each table was made from.

rask runs no jobs. Your pipelines run on your own compute, with the tools you like, and write through the catalog as any
other client does.
<!-- --8<-- [end:what] -->

![The console, showing which tables a table was made from and by which jobs](docs/assets/console/lineage.webp)

*Lagom* is the Swedish word for "just the right amount". It is the design rule here: every write is governed, and nothing
is built that is not needed.

<!-- --8<-- [start:parts] -->
## What each part does

rask has four parts of its own:

| Part | What it does |
| --- | --- |
| **Catalog** | The one door to every table. It checks who is asking and what they may do, judges each write by the table's own rules, hands out keys to a table's files that soon expire, and announces every commit. It speaks the Lance Namespace API, so the normal Lance libraries work with it as they are. |
| **Maintenance** | The housekeeping, without anybody asking. It removes old versions and files nobody needs, empties the trash after its deadline, and checks that the files, the catalog and the permissions agree. |
| **Console** | The website for people. They look at tables, rows, versions and where data came from, and they give or take back access. |
| **Operator** | Keeps what git says. Projects, warehouses, roles and grants written as files in git are created and stay that way. |

It stands on services your platform already runs:

| Service | What rask uses it for |
| --- | --- |
| Object store (S3) | The tables' files |
| Postgres | The catalog's records: projects, warehouses, contracts, the trash, where data came from. OpenFGA's permissions, in a database of their own. |
| OpenFGA | Answers "may this person do this?" |
| Sign-in (OpenID Connect) | Says who a person or a program is |
| NATS JetStream | Carries the events and maintenance's list of work |
| Secret store (OpenBao or Vault) | Holds the signing keys and issues database logins that expire |
| Telemetry (OpenTelemetry) | Optional: takes traces, figures, logs and the audit trail |

On a developer's machine `make k3s-up` installs a small stand-in for each of them.

```mermaid
flowchart LR
    person["A person"] --> console["Console"]
    git["Files in git"] --> operator["Operator"]
    pipeline["Your pipeline<br/><sub>on your own compute</sub>"]
    console --> catalog
    operator --> catalog
    pipeline -->|"asks, commits"| catalog
    catalog["<b>Catalog</b><br/><sub>checks every request</sub>"] -->|"may they?"| fga["OpenFGA"]
    catalog --> records[("Postgres<br/><sub>the catalog's records</sub>")]
    catalog --> store[("Object store<br/><sub>the tables' files</sub>")]
    pipeline -.->|"reads and writes files<br/>with a key that expires"| store
    catalog -->|"announces each commit"| follower["Whoever follows<br/><sub>a pipeline, a lineage tool</sub>"]
    maintenance["Maintenance"] --> store
```
<!-- --8<-- [end:parts] -->

## Start

You need a Linux machine, [uv](https://docs.astral.sh/uv/) and [Bun](https://bun.sh). `scripts/new-machine.sh` does all of this on a new computer.

```bash
make install                     # the tools and every dependency
make k3s-install                 # once: a one-machine Kubernetes (sudo)
make dev-registry dagger-engine  # once: where images are built and kept (sudo)
make k3s-build k3s-up            # build the images, install the stand-ins and rask
make k3s-operator k3s-tenants    # the operator, and the projects git declares
```

[The quick start](docs/getting-started/index.md) goes on from here: how to open the console and sign in.

## Read more

| You want to | Read |
| --- | --- |
| see what the console offers | [The console](docs/getting-started/console.md) |
| read and write tables from Python | [Use rask from Python](docs/getting-started/python.md) |
| know what a write must fulfil | [Write governance](docs/WRITE-GOVERNANCE.md) and [the data contract](docs/DATA-CONTRACT.md) |
| follow commits, or tell people about them | [Commit events](docs/COMMIT-EVENTS.md) |
| install and run it | [Deployment](docs/architecture/deployment.md), [Operators](docs/OPERATORS.md) and [the on-call runbook](docs/runbooks/RUNBOOK-oncall.md) |
| find your way in the code | [Layout](docs/architecture/layout.md) and [Contributing](docs/contributions/CONTRIBUTING.md) |
| know why something is as it is | [The decisions](docs/adr/README.md) |

`make docs` builds all of it as a website into `site/`.

## Work on it

Python lives in `packages/` and `services/`, the console in `frontend/`, the operator in `operator/`, the chart in
`chart/`. This repository holds the lakehouse and its console and nothing else: a client of it lives in a repository of
its own.

| Command | What it does |
| --- | --- |
| `make check` | Every fast gate: format, lint, types, the permission model, the operator, generated files |
| `make test` | The offline tests |
| `make frontend-check` | The console's gates |
| `make dev-k3s` | The console with live reload against the installed lakehouse |
| `make docs`, `make docs-pictures` | The documentation site, and the pictures of the console in it |
| `make e2e-ci` | The whole lakehouse on a throwaway cluster, with the live tests |
| `make audit`, `make scan-config`, `make scan-secrets` | Known vulnerabilities, unsafe settings, leaked credentials |
| `make dev-gc` | Frees the disk space the image builds take |

`make help` lists the rest. Dagger builds every image and runs the same functions here and in CI.
