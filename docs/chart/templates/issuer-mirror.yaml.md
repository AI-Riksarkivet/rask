# chart/templates/issuer-mirror.yaml

## `{{- if include "lance.issuerMirrored" . }}`

OpenFGA and the development object store verify ServiceAccount tokens, and fetch the cluster issuer's keys without a
credential. A cluster that refuses such a request leaves them unable to verify anything, so this pod fetches the keys with
its own token and republishes them. Nothing is rendered when `auth.serviceAccountIssuerPublic` says anybody may read the
issuer, or when neither of the two runs.
