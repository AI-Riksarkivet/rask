{{- /* What each namespace `watchNamespaces` maps to lists may declare, as the operator reads it (RASK_WATCH): every
namespace mapped to a map, with its two lists, and none mapped to false. A map, because Helm merges maps across values
files and replaces a list whole, so a client's file adds its namespace without restating the install's. Any other value,
`true` among them, is refused: a namespace is admitted only to the ids it is given, never to every id by being named. */ -}}
{{- define "rask-operator.watch" -}}
{{- $watch := dict -}}
{{- range $namespace, $lists := .Values.watchNamespaces -}}
{{- if kindIs "map" $lists -}}
{{- $unknown := without (keys $lists) "projects" "warehouses" -}}
{{- if $unknown -}}{{- fail (printf "watchNamespaces.%s names %v: a namespace maps to its projects and warehouses only" $namespace $unknown) -}}{{- end -}}
{{- $_ := set $watch $namespace (dict "projects" ($lists.projects | default list) "warehouses" ($lists.warehouses | default list)) -}}
{{- else if $lists -}}
{{- fail (printf "watchNamespaces.%s must map to {projects: [...], warehouses: [...]}, or be false" $namespace) -}}
{{- end -}}
{{- end -}}
{{- toJson $watch -}}
{{- end -}}

{{- /* The namespaces the operator watches: the release's own and every namespace "rask-operator.watch" names. */ -}}
{{- define "rask-operator.watched" -}}
{{- $watched := keys (include "rask-operator.watch" . | fromJson) | concat (list .Release.Namespace) -}}
{{- toJson ($watched | uniq | sortAlpha) -}}
{{- end -}}

{{- /* The rules controller-gen writes from the code's markers (files/role.yaml), split by where each is needed: the
lease and the events its election records in the release's namespace only, the operator's own kinds wherever they are
watched. */ -}}
{{- define "rask-operator.rules" -}}
{{- $election := index . 1 -}}
{{- $rules := list -}}
{{- range (fromYaml ((index . 0).Files.Get "files/role.yaml")).rules -}}
{{- /* Events go to both: the election records its own where the operator runs, and a reconcile records what it found
on the resource, in the namespace the resource is in. */ -}}
{{- $events := has "events" .resources -}}
{{- if or $events (eq (has "coordination.k8s.io" .apiGroups) $election) -}}{{- $rules = append $rules . -}}{{- end -}}
{{- end -}}
{{- toYaml $rules -}}
{{- end -}}

{{- define "rask-operator.labels" -}}
app.kubernetes.io/name: rask-operator
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Values.image.tag | default .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- /* The operator's image: by digest when one is set, since a digest names the bytes and a tag can be moved. */ -}}
{{- define "rask-operator.image" -}}
{{- if .Values.image.digest -}}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" .Values.image.repository (required "image.tag or image.digest is required" .Values.image.tag) -}}
{{- end -}}
{{- end -}}
