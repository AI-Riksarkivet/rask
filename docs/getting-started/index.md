# Quick Start

This page gets you from a fresh clone to a running estate. On a new computer, `scripts/new-machine.sh` walks through
all of it: the toolchain, the clone, and the k3s estate installed from empty.

## Prerequisites

- **[uv](https://docs.astral.sh/uv/)** — Python 3.15 toolchain and workspace manager.
- **[Bun](https://bun.sh)** — the only JavaScript runtime/package manager used
  (`npm`/`npx`/`pnpm` are intentionally not on PATH).
- **[Dagger](https://dagger.io)** — builds every image; docker is never used.
- For the in-cluster estate: a host that can run **k3s** (`make k3s-install` installs it with helm).

## Install

```bash
make install        # dependencies, git hooks, subcharts, Claude Code's plugins
make test           # the tests that need no cluster
make check          # format, lint, types, contracts, generated files current
```

!!! warning "Shared virtualenv"
    A plain `uv sync` prunes the shared venv to the root + dev members. To keep
    every workspace package available, use `uv sync --all-packages` and launch
    long-running processes with `uv run --no-sync` so they don't re-prune it.

## Run the lakehouse (k3s)

The lakehouse services (catalog, maintenance) need NATS JetStream, OpenFGA and
an object store, so they run in-cluster. Development installs those prerequisites from `deploy/fixtures`, each its own
release, before rask's:

```bash
make k3s-install      # one-time: k3s + helm (sudo)
make dev-registry     # one-time: the image registry; restarts k3s (sudo)
make dagger-engine    # one-time: a Dagger engine that may push to that registry
make k3s-build        # build the images git pins that the registry lacks
make k3s-up           # the fixtures, then rask: the lakehouse and its console
make k3s-operator     # the rask operator
make k3s-tenants      # the projects, warehouses and grants git declares
make k9s              # inspect it
```

### Open the console

In another terminal:

```bash
kubectl --kubeconfig ~/.kube/k3s.yaml -n kube-system \
  port-forward svc/traefik 8080:80
```

Open <http://localhost:8080> and sign in as `alice@example.com` with the password `password`. The development sign-in knows
five people with that password. Alice administers the lakehouse; Bob, Carol, Dave and Erin hold only what git or a person
gave them. [The console](console.md) shows what each page is for.

### Fill it with something to look at

More demo projects, warehouses, namespaces and grants are optional. The seed goes through the catalog's doors, and the
estate requires a sign-in, so it needs the estate admin's Dex `id_token` in a file only you can read. Forward the catalog's
port in another terminal (`SEED_CATALOG_URL` names another address):

```bash
kubectl port-forward svc/rask-catalog 2333:2333
make seed-dev TOKEN_FILE=<file holding the id_token>
```

See [Deployment](../architecture/deployment.md) for the prerequisites, the images, how a new build reaches the release
and the in-cluster loop.

## Run the console locally

```bash
make dev-k3s          # with live reload, against the cluster's Gateway and Dex
make dev              # the same, against the Gateway RASK_EDGE_URL names
```

Both read their sign-in settings from `frontend/console/dev/config.json`, and `RASK_EDGE_URL` is
`http://localhost:8080` by default.

The console is a single-page app with no backend of its own: the browser signs in to the estate's Dex and calls the
lakehouse's `/api/*` with its bearer, so it needs the k3s estate (or another edge on `RASK_EDGE_URL` that also serves
the issuer `dev/config.json` names) behind it. With `/config.json` missing or malformed it runs nothing and shows why.
Its Playwright suite runs against mocked upstreams instead: `bun --cwd=frontend run test:e2e`.

!!! tip "Frontend host binding"
    The Vite dev server binds loopback-only by default. Start it with `--host`
    (e.g. `bun --cwd=frontend/console run dev -- --host`) to reach it over IPv4 `localhost` or the LAN. Signing in
    from another origin needs that origin's `/auth/callback` among `rask-console`'s redirect URIs and the origin in
    Dex's `allowedOrigins`, both under the Dex fixture's `console` value (`deploy/fixtures/dex/chart/values.yaml`);
    only `http://localhost:5173` is there.

## Common commands

| Goal | Command |
|---|---|
| Build everything | `make build` |
| Run the offline tests | `make test` |
| Format + lint + typecheck | `make check` |
| Single Python test | `uv run pytest services/catalog/tests/<file>.py::<test_name>` |
| Frontend type-check | `bun --cwd=frontend run check` |

Next: read **[Configuration](configuration.md)** for the environment variables that wire the services together.
