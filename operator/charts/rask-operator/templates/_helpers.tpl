{{- /* The namespaces the operator watches: the release's own and every namespace `watchNamespaces` sets true. A map,
because Helm merges maps across values files and replaces a list whole, so a client's file adds its namespace without
restating the install's. */ -}}
{{- define "rask-operator.watched" -}}
{{- $watched := list .Release.Namespace -}}
{{- range $namespace, $on := .Values.watchNamespaces -}}{{- if $on -}}{{- $watched = append $watched $namespace -}}{{- end -}}{{- end -}}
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
app.kubernetes.io/version: {{ .Values.image.tag | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}
