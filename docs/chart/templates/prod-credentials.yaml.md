# chart/templates/prod-credentials.yaml

## `{{- if include "rask.isRealDeployment" . -}}`

This renders no object. It stops the render of a real deployment that would install and then be exposed, and lists every
reason at once. A deployment counts as real when it names the platform's secret store (`openbao.enabled=false`), or when
its images come from a registry other than this node's.

It refuses each development stand-in, because the platform provides these in production:

- the secret store, which keeps the estate's trust roots in one pod's memory;
- the object store, whose root secret signs every session (GHSA-m77q-r63m-pj89);
- the Postgres, one server on one volume with no backup;
- the identity provider, whose users and client secret are published in this repository.

A credential passed as a chart value needs no check here. `values.schema.json` refuses a key `values.yaml` does not
declare, and `values.yaml` declares no credential.

## `{{- $local := ternary ... .Values.openbao.enabled -}}`

What to change when the estate is a local one after all. It depends on which of the two signs made the render count as
real.

## `{{- if not .Values.auth.enabled -}}`

With auth off the chart itself sets `RASK_INSECURE_ALLOW_UNAUTHENTICATED`, which the services otherwise refuse to start
without, and every door would be open.

An empty `auth.bootstrapAdmin` leaves the estate with no administrator, and no door can make the first one.

## `{{- $hops := list -}}`

Platform addresses that must be `https`, each with what would cross it in the clear. `vending.endpoint` is on the list
because the catalog sets `allow_http=true` for a client whenever that address is `http`, which turns off Lance's
TLS-only default (`lance_docs/lance/guide/object_store.md`).

The secret store's and the identity provider's addresses are refused by their own helpers, `lance.platformStoreAddr` and
`lance.oidcIssuer`. The Postgres address is not checked here: it speaks its own protocol, and `lance.postgresSslMode` sets
its TLS.

## `{{- range (splitList "," (.Values.nats.url | default "")) -}}`

A pod presents its ServiceAccount token when it connects to the bus. Over a plaintext bus whoever reads the path could use
that token until it expires, so every server in `nats.url` must be `tls://`.
