# chart/templates/openfga-authn.yaml

The OpenFGA subchart takes several of rask's names as literals, because subchart values cannot be templates. This template
compares each with what the release renders and stops the render when they differ. It also renders the list of accounts
OpenFGA admits.

## `{{- $account := printf "%s-openfga" .Release.Name }}`

OpenFGA runs as the account `security-sa.yaml` renders for it, which mounts no API token. The subchart's own account mounts
one and is granted a Role to read Jobs.

A pod mounts its account's token when it starts, and a changed account alone changes no pod template. The pod annotation
`rask.dev/openfga-account` names the account, so a change replaces the pod.

## `{{- if ne $mounted $credentials }}`

Under any other Secret name OpenFGA would start with no database address and fail at runtime.

## `{{- if ne $named (include "lance.openfgaClients" .) }}`

OpenFGA reads its list of admitted accounts once, at start, and an edited ConfigMap restarts no pod. A running server would
keep admitting an account the chart no longer lists. The pod annotation `rask.dev/openfga-clients` names the list, so a
change replaces the pod. Turning `auth.enabled` on changes the list and not the annotation: nothing is admitted until the
OpenFGA pod restarts.

## `{{- if not $subjects }}{{- $subjects = "system:serviceaccount:-:no-fga-client" }}{{- end }}`

An empty list would admit every account in the cluster. With auth off the list names one that cannot exist, since a
namespace cannot be called `-`.

## `{{- range $variable := list "OPENFGA_LIST_OBJECTS_DEADLINE" "OPENFGA_LIST_USERS_DEADLINE" }}`

When a ListObjects or ListUsers call reaches its deadline, OpenFGA returns what it has found so far as a success
(v1.23.1). The catalog therefore trusts a list only when it came back sooner (ADR 0237), and all three must use the same
deadline.

## `{{- if .Values.auth.serviceAccountIssuerPublic }}`

With a public issuer there is no mirror, so OpenFGA must fetch the keys from `auth.serviceAccountIssuer` itself. Otherwise
it fetches them from the mirror (`issuer-mirror.yaml`), and its issuer alias must equal the `iss` the tokens carry.
