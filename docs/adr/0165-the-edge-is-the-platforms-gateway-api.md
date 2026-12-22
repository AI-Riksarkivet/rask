# 0165. The edge is the platform's Gateway: rask renders HTTPRoutes and runs no edge process (2026-10-16)

**Status:** accepted, overridden in part. The routes carry no `URLRewrite`: a public path is forwarded as it was sent, and
each service strips its own public prefix (`LANCE_PUBLIC_PATH_PREFIX`, `catalog.api.path_reading`).

## Context

A reverse proxy of rask's own adds a hop, an image and a second route table, and any credential it stamps on what it
forwards makes an anonymous request look trusted. Every service authenticates each request itself, so the proxy decides
nothing. ingress-nginx is retired upstream, so the Ingress annotations that would express per-prefix routing have no
future.

## Decision

1. **The routes are Gateway API HTTPRoutes**, rendered by `chart/templates/route.yaml` from one table, the `rask.apiRoutes`
   helper, on the Gateway `route.parentRefs` names. Only Core `PathPrefix` matches are used, so any conformant
   implementation serves them.
2. **A service strips its own public prefix.** A route that rewrites the prefix rebuilds the path from its decoded form, so
   the `%2B` and `%2F` a name is judged by arrive as `+` and `/` (measured on Traefik 3.7.8).
3. **Development's Gateway is k3s's bundled Traefik with its Gateway provider on** (`deploy/k3s/traefik-gateway.yaml`).
   Moving to another implementation is a fixture and a `route.parentRefs` value, with no chart change.

## Considered options

- **Ingress v1 with implementation annotations.** Ties the chart to one controller's annotations.
- **A route table resolved by the frontend, pod to Service.** A second table beside the cluster's, which can drift from it.

## Consequences

- Every 401 and 403 comes from the service. The NetworkPolicy admits each routed service's app port only.
- The Gateway's limits are its own policy and the platform sets them, body size and response headers among them.
- A route with no hostname claims every host its listener accepts, so a second release on one Gateway sets its own
  `route.hostnames` or `route.enabled=false`.
