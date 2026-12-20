# chart/templates/openfga-authn.yaml

Rationale for `chart/templates/openfga-authn.yaml`. It lives here because Helm stores the chart's templates in
every release revision, under a 1 MiB ceiling. Each section is headed by the template line it explains.

## `{{- $fga := .Values.openfga -}}`

[[XC-077]]: OpenFGA's subject allow-list, and the issuer alias it must share with the tokens; rationale in values.yaml
`openfga.authn` and `auth.issuerMirror`. The mirror itself is `issuer-mirror.yaml`.

## `{{- if ne $named (include "lance.openfgaClients" .) }}`

OpenFGA reads its subject list into its env at start, and a ConfigMap edit restarts no pod, so a running server keeps
admitting a client the chart stopped naming until something replaces it. Measured on the dev estate 2026-11-08: after
helm revision 23 dropped maintenance from the list, the ConfigMap named catalog, hooks and jobs while the OpenFGA pod,
started the day before, still held maintenance's subject. The subchart renders `podAnnotations` with no tpl, so the pod
template names its clients through the literal `openfga.podAnnotations."rask.dev/openfga-clients"`, and the render is
refused unless that literal is `lance.openfgaClients`: a change to the client set then changes the pod template, which
every reconcile (Helm or Argo CD) rolls. The auth toggle changes the list without the literal; it fails closed when auth
is turned on (nothing is admitted until the pod restarts), and with auth off no service presents a token.

## `{{- $account := printf "%s-openfga" .Release.Name }}`

[[XC-156]], [[XC-036]]: two names the subchart takes as literals, because subchart values cannot template, are held to
this release. `openfga.serviceAccount` must be `create: false` with the name `<release>-openfga`, the tokenless account
`security-sa.yaml` renders: with `create` on, the subchart renders its own account, which mounts an API token, and a
Role reading Job status for a migration wait this chart turns off; with another name the pod is refused at admission.
The `openfga-config` volume must mount `<release>-infra-credentials`, the Secret `external-secrets.yaml` renders: under
any other name OpenFGA starts with no datastore DSN and fails at runtime. Both refusals name the value and what this
release renders.

A pod mounts its account's token when it starts, and the subchart's pod template carries no
`automountServiceAccountToken`, so changing the account alone changes no pod template and replaces no pod. The pod
template therefore names the account in `openfga.podAnnotations."rask.dev/openfga-account"`, which the render holds
equal to the account: the reconcile that changes the account replaces the pod.

## `{{- if not $subjects }}{{- $subjects = "system:serviceaccount:-:no-fga-client" }}{{- end }}`

No FGA client renders (auth off): an empty list would admit every subject, so name one no ServiceAccount
can have (a namespace cannot be `-`).

## `{{- $deadline := "" }}{{- range $fga.extraEnvVars }}{{- if eq .name "OPENFGA_LIST_OBJECTS_DEADLINE" }}{{- $deadline = .value }}{{- end }}{{- end }}`

OpenFGA answers a ListObjects that reached its deadline with what it found so far, as a success (v1.18.3,
`pkg/server/commands/list_objects.go`), so the catalog reads a list as whole only when it came back sooner (ADR 0237).
The subchart's env cannot template, so `auth.fgaListObjectsDeadline` is an anchor both read, and a render where they
differ is refused.
