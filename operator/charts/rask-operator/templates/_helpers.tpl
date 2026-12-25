{{- /* RASK_WATCH: the ids each watched namespace may declare. `true` is refused, so naming a namespace never admits it to
every id. */ -}}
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

{{- define "rask-operator.watched" -}}
{{- $watched := keys (include "rask-operator.watch" . | fromJson) | concat (list .Release.Namespace) -}}
{{- toJson ($watched | uniq | sortAlpha) -}}
{{- end -}}

{{- /* The generated files/role.yaml, split in two: the election's rules for the release's namespace, and the rest for every
watched one. */ -}}
{{- define "rask-operator.rules" -}}
{{- $election := index . 1 -}}
{{- $rules := list -}}
{{- range (fromYaml ((index . 0).Files.Get "files/role.yaml")).rules -}}
{{- /* Events go to both: the election and each reconcile record them in their own namespaces. */ -}}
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

{{- define "rask-operator.image" -}}
{{- if .Values.image.digest -}}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" .Values.image.repository (required "image.tag or image.digest is required" .Values.image.tag) -}}
{{- end -}}
{{- end -}}

{{- define "rask-operator.otelResourceAttrs" -}}
{{- printf "service.namespace=rask,deployment.environment.name=%s,service.version=%s" (.Values.observability.environment | default .Release.Namespace) (.Values.image.digest | default .Values.image.tag) -}}
{{- end -}}

{{- define "rask-operator.egressRules" -}}
{{- $value := index . 0 -}}{{- $rules := index . 1 -}}{{- $reaches := index . 2 -}}
{{- range $rules }}
{{- if not (.to | default list) }}
{{- fail (printf "%s: the rule %s names no `to` peers, so it admits every destination on its ports; name the peers that are %s" $value (toJson .) $reaches) }}
{{- end }}
{{- range .to }}
{{- if hasSuffix "/0" (toString ((.ipBlock | default dict).cidr | default "")) }}
{{- fail (printf "%s: the peer %s admits every destination; name the addresses of %s" $value (toJson .) $reaches) }}
{{- end }}
{{- end }}
{{- end }}
{{- toYaml $rules }}
{{- end -}}
