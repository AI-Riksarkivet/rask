{{- /* The namespaces the operator watches: the configured list, or the release's own. */ -}}
{{- define "rask-operator.watched" -}}
{{- if .Values.watchNamespaces -}}{{- toJson .Values.watchNamespaces -}}{{- else -}}{{- toJson (list .Release.Namespace) -}}{{- end -}}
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
