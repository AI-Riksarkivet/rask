# chart/templates/network-policy.yaml

## `{{- $platform := include "lance.platformEgress" . | fromJsonArray }}`

Each endpoint the platform serves outside the namespace is one row of `lance.platformEgress`: its egress value, what it
reaches and the components that dial it. A NetworkPolicy matches addresses and a URL holds a name, so the operator states
each endpoint's peers. A row left empty would leave its pods running and unable to reach the endpoint, so the render stops
and names every empty row at once. A new endpoint is a new row; `networkPolicy.extraEgress` is for one that no row can
name.

For the API server, state the address behind its Service, because a policy is judged after the Service's translation.

## `- { key: app.kubernetes.io/component, operator: NotIn, values: [console] }`

The console's server reads its config from a mounted file and calls nothing, so it is left out of every shared egress
rule. A compromised one reaches nothing, DNS included.

## `egress: {{- include "lance.egressRules" (list .value .rules .reaches) | nindent 4 }}`

Refuses a rule with no `to` peers and an `ipBlock` whose CIDR ends in `/0`, because either admits every destination.

## `{{- range (append (splitList "," (include "lance.secretReaderComponents" .) | compact) "openbao" | uniq) }}`

The development secret store admits the pods that log in to it. `lance.secretReaderComponents` is built from the same table
as the pods' store logins, so a new reader is admitted without an edit here.

## `values: {{- toYaml (include "lance.postgresClients" . | fromJsonArray) | nindent 18 }}`

The development Postgres admits the catalog and its rows pods, its migration Job, the maintenance worker, the postgres fixture's
provisioning Job, OpenFGA's migrate Job while the chart runs OpenFGA, and the development secret store, whose database
engine creates and drops each credential. OpenFGA's own pods carry the subchart's labels, so they have a selector of their
own below.

## `values: {{- toYaml (concat (include "lance.objectStoreClients" . | fromJsonArray) (list "object-store-provisioning" "bucket-events")) | nindent 18 }}`

The development object store admits the pods that hold a store session, the provisioning hook, and the rustfs fixture's
`bucket-events` Job, which sets up each bucket's change events. A pod missing from the list has its packets dropped with no
error.

## `name: {{ include "lance.fullname" . }}-catalog-rows`

The rows pods admit the catalog's pods on the app port and nobody else, because every request reaches them through the
catalog. They authenticate each request all the same (ADR 0239). Policies add up, so the general ingress rule above leaves
their component out.

## `name: {{ include "lance.fullname" $ }}-edge-{{ $row.component }}`

One policy for each service `route.yaml` publishes, from the same `rask.apiRoutes` list, open on the app port alone.

## `values: {{- toYaml $busPeers | nindent 18 }}`

The development bus admits, on 4222, the pods that connect to it (`lance.busClients`), the NATS fixture's `nats-box` and
its `bus-signer`, which answers the server's login requests over a connection of its own. The development object store is
added because it publishes each object change for the maintenance queue. The monitor port 8222 and the leaf node port 7422
stay closed.
