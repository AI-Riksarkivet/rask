---
name: rask-services-fleet
description: The cluster route across rask's services — which service a public `/api/*` prefix reaches through the platform's Gateway (Gateway API HTTPRoutes the product chart renders: `rask.apiRoutes` and the console's `/`), the prefix rewrite, ports, and how the dev loops reach an edge. Use when an `/api/*` call returns a 404, 401, 403 or 5xx through the edge or from the console; when adding or moving an endpoint or a public prefix; when changing a port; or when wiring a service behind the Gateway.
---

# rask services fleet (the cluster route + the services behind it)

The day-to-day backend map. **rask runs no edge process.** The edge is the platform's Gateway (Kubernetes Gateway
API): HTTPRoutes attach to the Gateway `route.parentRefs` names, and each service authenticates every request itself
(ADR 0165). The product chart renders every route, and routes no client:

- `chart/templates/route.yaml`: `<release>-api` holds one rule per public `/api/*` prefix, generated from the
  `rask.apiRoutes` helper in `chart/templates/_helpers.tpl`; `<release>-dex` routes `/dex` to the development Dex
  (only with `auth.enabled` and `dex.enabled`).
- `chart/templates/console.yaml` (`console.enabled`, ADR 0193): `<release>-console` routes `/` to the console's web
  pod, the lakehouse's own UI. The `/api/*` rows and `/dex` are longer prefixes and keep winning.

For FastAPI app/router/lifespan idioms see `fastapi`. This skill is *only* the topology and its invariants.

## When to use

- Adding or moving an endpoint: pick the owning service and confirm a route row reaches it.
- Debugging a 404, 401, 403 or 5xx seen from the console or through the edge.
- Changing a port, or wiring a new service behind the Gateway.

## The route table

| Public prefix | Service | Port | Rewritten to (`URLRewrite` `ReplacePrefixMatch`) | Rendered by |
|---|---|---|---|---|
| `/api/catalog/v1`, `/api/catalog/management/v1` | `<release>-catalog` | 2333 | unchanged; the catalog strips `/api/catalog` from the bytes as sent (`LANCE_PUBLIC_PATH_PREFIX`), since a rewrite would turn `%2B` and `%2F` into `+` and `/` ([[LH-526]]) | product chart (`rask.catalogPublicPrefix`) |
| `/api/lineage/api/v1/lineage`, `/api/lineage/admin/dlq` | `<release>-lineage` | 8000 | `/api/v1/lineage`, `/admin/dlq` | product chart |
| `<prefix>/docs`, `<prefix>/redoc`, `<prefix>/openapi.json` | each of the two | | as its row | product chart, `docs.enabled` only |
| `/dex` | `<release>-dex` | 5556 | unchanged | product chart, dev Dex only |
| `/` | `<release>-console` (the web pod) | 3000 (`console.port`) | unchanged | product chart (`console.enabled`) |

Only Core `PathPrefix` matches and the `URLRewrite` filter are used, so any conformant implementation serves the
routes: kgateway (the intended production edge), Envoy Gateway, Istio, Cilium. On k3s it is the bundled Traefik
with its Gateway provider switched on by `deploy/k3s/traefik-gateway.yaml` (a HelmChartConfig that
`scripts/k3s-install.sh` drops into k3s's manifests dir): GatewayClass `traefik`, Gateway `traefik-gateway` in
`kube-system`, listener `web` on the node's port 80. `deploy/values-local.yaml` attaches to it (`route.parentRefs`) and
sets `forwardedAllowIps: 10.42.0.0/16`.

**The route publishes doors, never a service's root** ([[CTL-001]]): the probes are not published at the edge (a
request there falls to the console's 404), no route takes an event (each service pulls or follows its own on its
connection to the bus), and no route runs a tick (each periodic tick is a timer inside the service's process,
`lakehouse.timers`). The pod's port still admits any peer (ADR 0165), so the services guard their doors themselves, and
only the probes answer a caller with no credential. A docs page (`docs.enabled`) names its schema, and the schema its server, by
relative URL, so it works under any public prefix. **Adding a
door at a service's root** is one path in its `rask.apiRoutes` row (`prefix`, `component`, `service`, `port`, `rewrite`
true to land each path on itself, false to forward unchanged, `paths`); the offline render gate
`tests/chart/test_the_cluster_route_names_one_backend_per_api_prefix.py` boots each app under its rendered env and fails
until the row lists it. The same row also renders that
component's `<release>-edge-<component>` NetworkPolicy, so the route and the admission cannot drift apart. The live
proof that every row reaches its service is `tests/e2e-py/test_the_cluster_route_reaches_each_service.py` (marker
`edge`, `make e2e-edge RASK_E2E_EDGE_URL=…`). A client publishes its own prefixes from its own release; the product
chart names no client.

## The services

| Service | Port | Public prefix | What it is |
|---|---|---|---|
| **catalog** | 2333 | `/api/catalog` (its `/v1` and `/management/v1` doors) | the Lance Namespace REST catalog and the management doors (`rask-lance-catalog`) |
| **lineage** | 8000 | `/api/lineage` (its intake and parks doors) | the OpenLineage intake, its record and edge list, and the forwarder (ADR 0158; the commit feed is the catalog's `GET /management/v1/commit-events`, ADR 0231) |
| **maintenance** | 8001 (probes only) | none | the work-queue worker (each table's pass, the hourly audit, the daily scan, ADR 0198) and the write-event lane, one process (`python -m maintenance.worker`); it pulls its tasks, its fired schedules, the store's events and the commit announcements from NATS, and is reached by nothing but its probes |
| **console** | 3000 | `/` | the console's static-file server (`serve.ts`), the lakehouse's own UI; calls no door itself (`rask-frontend`) |

**The kubelet probes a port of the probes' own**, named `probes` on each container: 2334 on the catalog
(`services.catalog.probesPort`, `LANCE_PROBES_PORT`), 8002 on lineage (`services.lineage.probesPort`,
`LINEAGE_PROBES_PORT`) and the worker's 8001. `/livez` and `/readyz` are answered there from a thread of their own
(`lakehouse.process.probe_server`), so a probe does not wait behind a burst of requests on the serving loop (measured
2026-11-23, XC-204: 2.2 to 2.5 s on the serving port against under 0.3 s there), and `/livez` there fails once the
serving loop has marked no beat for 30 s. The serving port answers the same two paths; no Service names the probes port.

The lakehouse rows are `/api/catalog` and `/api/lineage`. There is no ingest row and no medallion row: the lakehouse
runs no ingest service, no stage and no training (ADR 0154, ADR 0155), and data enters through the catalog's
namespace doors on `/api/catalog`. A user's pipeline that moves data between tables writes through those doors on its
own compute.

## Dev loops and the edge

There is no local router. The console's `/api` needs an edge on `RASK_EDGE_URL` (default
`http://localhost:8080`), and the dev server signs in at the Dex that edge serves under `/dex`
(`frontend/console/dev/config.json`):

- **`make dev-k3s`** uses :8080 when it already serves the issuer; otherwise it port-forwards k3s Traefik's Service
  (`kube-system/traefik`, the Gateway that serves the release's HTTPRoutes) to :8080, waits until `/dex` answers and
  the catalog's `/api/catalog/management/v1/commit-events` answers 200 or its own 401, and runs the console with Vite HMR
  against it. Needs
  `make k3s-up`.
- **`make dev`** runs the console against whatever edge `RASK_EDGE_URL` names.

The console has one Vite `/api` proxy (`frontend/console/vite.config.ts`), to `RASK_EDGE_URL`; it never addresses a
service directly. See `rask-frontend`.

## Load-bearing invariants

1. **Only the catalog owns relational state.** The chart runs no database server: the platform's Postgres holds the
   catalog's database (ADR 0230, schema `rask`, applied by the release's migration Job) and OpenFGA's (the `postgres`
   fixture in development, ADR 0228). Lineage keeps no database: its record,
   edge list, outbox refusals and forwarder cursors are Lance tables in the catalog's provenance namespace, written and
   read through the catalog's doors (ADR 0158), and the lineage graph is bring-your-own, fed by its forwarder.
2. **Each service builds only its own `app.state` subset in its own lifespan.** Don't widen a lifespan to grab
   resources the service doesn't use.
3. **Longest prefix wins, and there is NO `/api` catch-all.** Gateway API resolves overlapping `PathPrefix` matches
   longest-first and matches path elements, so `/api/lineage` beats the console's `/`, and `/api/catalog` never matches
   `/api/catalogx`. An `/api/*` path no row names falls to the console's `/` rule, and the web pod's `serve.ts`
   answers `/api` and `/api/*` 404 `{"detail": "no route serves <path>"}` rather than the SPA, so a wrong prefix is
   visible. A new public prefix needs its own row.
4. **A 5xx with no rask body is the Gateway's.** A backend Service with no ready endpoint, or a port the Service does
   not expose, is answered by the Gateway implementation (Traefik, kgateway, …) with its own status and body, never a
   problem+json. Use that to tell "backend down" from "the service refused": every rask service answers with its own
   body.
5. **Every 401 and 403 comes from the service.** The route authenticates and strips nothing: `Authorization` reaches
   the service as the console attached it, and the service verifies it (`GovernedAuthSettings`, the FGA checker). A
   person's token passes only when its `aud` names the lakehouse's own audience, `auth.oidc.audience`
   (`rask-lakehouse`, never a client's own sign-in id): the console asks Dex for it with
   `audience:server:client_id:<audience>`, which Dex grants only to a client the audience client lists in
   `trustedPeers` ([[LH-515]]), so a token for the sign-in client alone is a 401. Under a Dex connector map
   (`auth.oidc.connectors`, the dev estate's) a token without `federated:id` is a 401 too
   (`lakehouse.governed.idp_identity`). Any verified
   service-account token authenticates at any door (ADR 0156 C5), through the edge included. The FGA denials read
   `<subject> lacks <relation> on <object>`. A client asks a lakehouse verb through the catalog's decision door, which
   answers only `can_*` verbs and `member`, and only about objects inside the scope its own identity was granted at the
   access doors (`decider` on the estate root, a project or a warehouse, [[LH-563]]): anything else is answered refused.
6. **Forwarded headers are trusted from the Gateway's data plane only.** Every routed pod runs uvicorn with
   `--proxy-headers --forwarded-allow-ips=<forwardedAllowIps>` (the Gateway data plane's pod CIDR; `*` is refused), so
   the client address behind the edge is the real one in every service's logs and audit records.
7. **NetworkPolicy follows the route.** Each routed lakehouse service admits ingress on its app port only, from any peer
   (`<release>-edge-<component>`, one per `rask.apiRoutes` row): the Gateway's data plane lives in the platform's
   namespace, and the service authenticates each request itself. The console's pod is admitted the same way on its one port (`<release>-edge-console`), and every
   egress allow leaves it out: its static server dials nothing.
8. **No merged `/docs`.** Each service serves its own `/docs`, `/redoc` and `/openapi.json`, and only under
   `docs.enabled` (off by default). Reached through the edge, a service's docs sit under its public prefix after the
   row's rewrite.
9. **The Gateway's limits are its policy, not the route's.** The platform's Gateway must allow request bodies of 64 MB
   (Arrow imports). A route cannot set it.

## Gotchas

- **A route with no hostname claims every host its Gateway's listener accepts.** Two releases attached host-less to one
  listener are rival claims on `/` and `/api`, and the oldest route wins the tie. A real deployment
  (`rask.isRealDeployment`) must name `route.hostnames`, and the render refuses an empty list ([[XC-146]]); a second
  development install sets its own `route.hostnames` or `route.enabled=false`. The console's route takes the same
  `route.hostnames`, so the page and the APIs it calls share one host.
