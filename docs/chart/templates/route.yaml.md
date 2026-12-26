# chart/templates/route.yaml

## `{{- if .Values.route.enabled }}`

The platform's Gateway serves these routes, and rask runs no process at the edge (ADR 0165). Each service authenticates
every request itself. The routes use only Core path matches and no filter, so any conforming Gateway API implementation
can serve them.

The platform's Gateway must accept request bodies of 256 MiB, the most the catalog admits on a write of rows
(`catalog.maxBodyBytes`).

## `{{- if not .Values.route.parentRefs }}{{ fail ... }}`

A route with no parent is published nowhere, and Helm installs it without an error.

## `{{- if and (include "rask.isRealDeployment" .) (not .Values.route.hostnames) }}{{ fail ... }}`

A route with no hostname claims every host its Gateway's listener accepts. When two releases attach such routes to one
listener with the same prefixes, the older one silently wins, `/dex` included. A real deployment must therefore name its
hosts. On a development estate, give a second install its own `hostnames` or set `route.enabled=false`.

## `name: {{ include "rask.fullname" . }}-api`

One rule for each row of `rask.apiRoutes`. `network-policy.yaml` opens its ports from the same list.

| Public prefix | Service | Path at the service |
| --- | --- | --- |
| `/api/catalog/v1`, `/api/catalog/management/v1` | `<fullname>-catalog` | unchanged; the catalog strips `/api/catalog` |
| `/api/catalog/docs`, `/redoc`, `/openapi.json`, with `docs.enabled` | `<fullname>-catalog` | as above |

Do not publish a service's root. It would expose the probes and every route the service adds later. A new root route of a
service is a path added to its row.

The longest matching prefix wins, so these rows win over the console's `/`. An `/api/*` path that matches none of them is
answered 404 by the console's server, or by the Gateway when `console.enabled` is false. A 401 or 403 comes from the
service.

## `- matches:`

No `URLRewrite` filter. A rewrite rebuilds the path from its decoded form, so `%2B` and `%2F` in a table's name would
arrive as `+` and `/` (seen on Traefik 3.7.8). The catalog strips its public prefix itself.

## `{{- if and .Values.auth.enabled .Values.dex.enabled }}`

The development Dex, on the same origin as `/api`. Browsers reach it here and pods by its Service. Without that Dex the
route must not render: any workload that took the name `rask-dex` would be served from the app's own origin.
