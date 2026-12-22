# chart/templates/security-sa.yaml

## `{{- range $c := include "lance.saComponents" . | fromJsonArray }}`

One ServiceAccount for each component the chart runs, with no API token mounted. A pod must name its account with the
prefix `lance.fullname`, as here. `rask.fullname` differs from it under another release name, and the pod would then be
refused.

`catalog-migrate` has an account of its own because the secret store issues the migrator's database credential to it.

## `name: {{ .Release.Name }}-openfga`

OpenFGA never calls the Kubernetes API. The account the subchart would create mounts a token and has no switch for it, so
the chart renders this one instead.

## `"hooks"` in the component list (`lance.saComponents`)

`<release>-sa-hooks` runs the Jobs that Helm starts before the release's manifest. It must stay an ordinary object: an
account that is itself a hook is deleted by `hook-succeeded`, while a failed hook's pod still uses its token, and does not
exist between upgrades.

When an upgrade adds a new account for a pre-upgrade hook, the hook runs before the account exists and the release is left
in `pending-upgrade`. Create the account by hand first; `make k3s-up` adopts it with `--take-ownership`.

## `apiVersion: rbac.authorization.k8s.io/v1`

The API server serves the ServiceAccount issuer's discovery document and keys only to an account that has this role. The
catalog reads them to verify a caller's token, and the issuer mirror reads them for OpenFGA and the development object
store.
