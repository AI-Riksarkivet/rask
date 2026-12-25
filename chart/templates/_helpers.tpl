{{- define "rask.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "rask.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name (include "rask.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "rask.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/name: {{ include "rask.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
{{- end -}}

{{- define "rask.selectorLabels" -}}
app.kubernetes.io/name: {{ include "rask.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "rask.componentLabels" -}}
{{- $root := index . 0 -}}
{{- $component := index . 1 -}}
{{ include "rask.labels" $root }}
app.kubernetes.io/component: {{ $component }}
{{- end -}}

{{- define "rask.otelResourceAttrs" -}}
{{- $o := .Values.observability -}}
{{- $image := include "lance.catalogImage" . -}}
{{- $version := last (splitList (contains "@" $image | ternary "@" ":") $image) -}}
{{- printf "service.namespace=rask,deployment.environment.name=%s,service.version=%s" ($o.environment | default .Release.Namespace) $version -}}
{{- end -}}

{{- define "lance.fullname" -}}{{ .Release.Name }}{{- end -}}

{{- define "rask.bootstrapRev" -}}r{{ .Release.Revision }}{{- end -}}

{{- define "lance.reconciledJob" -}}
argocd.argoproj.io/hook: {{ . }}
argocd.argoproj.io/hook-delete-policy: BeforeHookCreation
{{- end -}}

{{- define "lance.catalogComponents" -}}["catalog","catalog-rows"]{{- end -}}

{{- define "lance.replicaBounds" -}}
{{- $v := (index . 0).Values -}}
{{- $key := index . 1 | camelcase | untitle -}}
{{- if $v.autoscaling.enabled -}}
{{- $of := get $v.autoscaling $key -}}
{{- if gt (int $of.minReplicas) (int $of.maxReplicas) }}{{- fail (printf "autoscaling.%s.minReplicas is above its maxReplicas" $key) }}{{- end -}}
{{- dict "min" (int $of.minReplicas) "max" (int $of.maxReplicas) | toJson -}}
{{- else -}}
{{- $fixed := get $v.services $key | dig "replicas" 1 | int -}}
{{- dict "min" $fixed "max" $fixed | toJson -}}
{{- end -}}
{{- end -}}

{{- define "lance.databasePool" -}}
{{- $key := ternary "size" "rowsSize" (eq (index . 1) "catalog") -}}
{{- get (index . 0).Values.postgres.catalog.pool $key | required (printf "postgres.catalog.pool.%s is required" $key) | int -}}
{{- end -}}

{{- define "lance.maxConcurrentWriteBytes" -}}
{{- $bytes := required "catalog.maxConcurrentWriteBytes is required" .Values.catalog.maxConcurrentWriteBytes | int64 -}}
{{- $body := required "catalog.maxBodyBytes is required" .Values.catalog.maxBodyBytes | int64 -}}
{{- if lt $bytes $body -}}
{{- fail (printf "a write of the largest body would never be admitted: raise catalog.maxConcurrentWriteBytes (%d) to at least catalog.maxBodyBytes (%d), or lower that" $bytes $body) -}}
{{- end -}}
{{- with .Values.resources.catalogRows | dig "limits" "memory" "" | toString -}}
{{- if not (regexMatch "^[1-9][0-9]*[MG]i$" .) -}}
{{- fail (printf "resources.catalogRows.limits.memory (%s) must be a whole number of Mi or Gi, which the render reads to check that it holds the writes a rows pod admits" .) -}}
{{- end -}}
{{- $held := mul (regexFind "^[0-9]+" . | int64) (ternary 1024 1 (hasSuffix "Gi" .)) -}}
{{- $needed := add 768 (div (add (mul 4 $bytes) 1048575) 1048576) -}}
{{- if lt $held $needed -}}
{{- fail (printf "the writes a rows pod admits at once would end it for memory: raise resources.catalogRows.limits.memory (%s) to at least %dMi, or lower catalog.maxConcurrentWriteBytes (%d)" . $needed $bytes) -}}
{{- end -}}
{{- end -}}
{{- $bytes -}}
{{- end -}}

{{- define "lance.rollout" -}}
strategy:
  type: RollingUpdate
  rollingUpdate: { maxUnavailable: 0, maxSurge: 25% }
{{- end -}}

{{- define "rask.isRealDeployment" -}}
{{- $repo := (.Values.image.repository | default "") -}}
{{- $sideloaded := or .Values.image.localImages (hasPrefix "localhost:" $repo) (hasPrefix "127.0.0.1:" $repo) (hasPrefix "172.17.0.1:" $repo) -}}
{{- if or (not .Values.openbao.enabled) (not $sideloaded) -}}true{{- end -}}
{{- end -}}

{{- define "lance.labels" -}}
app.kubernetes.io/name: lance-ns
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "lance.openfgaHost" -}}{{ .Release.Name }}-openfga{{- end -}}

{{- define "lance.dexHost" -}}{{ .Release.Name }}-dex{{- end -}}

{{- define "lance.objectStoreHost" -}}{{ include "rask.fullname" . }}-rustfs{{- end -}}

{{- define "lance.openbaoHost" -}}{{ .Release.Name }}-openbao{{- end -}}

{{- define "lance.catalogImage" -}}
{{- $name := (.Values.image.catalog).repository | default "lance-rest-catalog" -}}
{{- include "rask.image" (list . $name) -}}
{{- end -}}

{{- define "lance.s3Endpoint" -}}
{{- if .Values.objectStore.externalEndpoint -}}{{ .Values.objectStore.externalEndpoint }}
{{- else if .Values.objectStore.enabled -}}http://{{ include "lance.objectStoreHost" . }}:{{ .Values.objectStore.port }}
{{- else -}}{{ fail "objectStore.enabled is false, so the S3 behind the lakehouse is the platform's: set objectStore.externalEndpoint to it (docs/architecture/deployment.md, Prerequisites)" }}
{{- end -}}
{{- end -}}

{{- define "lance.postgresFixtureHost" -}}{{ .Release.Name }}-postgres{{- end -}}

{{- define "lance.postgresHost" -}}
{{- if and .Values.postgres.enabled .Values.postgres.externalHost -}}{{ fail "postgres.enabled says this estate uses the development Postgres (deploy/fixtures/postgres) and postgres.externalHost names the platform's: set one" }}
{{- else if .Values.postgres.externalHost -}}{{ .Values.postgres.externalHost }}
{{- else if .Values.postgres.enabled -}}{{ include "lance.postgresFixtureHost" . }}
{{- else -}}{{ fail "postgres.enabled is false, so the Postgres holding the catalog's database is the platform's: set postgres.externalHost to its host (docs/architecture/deployment.md, Prerequisites)" }}
{{- end -}}
{{- end -}}

{{- define "lance.postgresClients" -}}
{{- $out := concat (include "lance.catalogComponents" . | fromJsonArray) (list "catalog-migrate" "postgres-provision") -}}
{{- if .Values.maintenance.enabled }}{{- $out = append $out "maintenance-worker" }}{{- end -}}
{{- if .Values.openfga.enabled }}{{- $out = append $out "openfga-migrate" }}{{- end -}}
{{- if .Values.openbao.enabled }}{{- $out = append $out "openbao" }}{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "lance.databaseCredentialDir" -}}/var/run/secrets/rask/database{{- end -}}

{{- define "lance.databaseConsumers" -}}
{{- $out := dict "catalog" (dict "sa" "catalog" "delivery" "files") "migrator" (dict "sa" "catalog-migrate" "delivery" "process") -}}
{{- if .Values.maintenance.enabled }}{{- $_ := set $out "maintenance" (dict "sa" "maintenance" "delivery" "files") }}{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "lance.databaseLeaseSeconds" -}}
{{- $root := index . 0 -}}{{- $c := index . 1 -}}
{{- if eq $c.delivery "process" }}{{ include "lance.bootstrapJobDeadlineSeconds" $root }}{{- else }}{{ $root.Values.postgres.catalog.credentials.ttlSeconds | int }}{{- end -}}
{{- end -}}

{{- define "lance.databaseStoreRoles" -}}
{{- $out := dict -}}
{{- range $consumer, $c := include "lance.databaseConsumers" . | fromJson -}}
{{- $_ := set $out $consumer (dict "role" (include "lance.storeRole" (list $ (printf "database-%s" $consumer))) "sa" (printf "%s-sa-%s" (include "lance.fullname" $) $c.sa) "path" (printf "%s/creds/%s" $.Values.postgres.catalog.credentials.mount (include "lance.databaseEngineRole" (list $ $consumer))) "delivery" $c.delivery "leaseSeconds" (include "lance.databaseLeaseSeconds" (list $ $c) | int)) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "lance.databaseEnv" -}}
{{- $root := index . 0 -}}{{- $c := $root.Values.postgres.catalog -}}{{- $consumer := index . 1 -}}
{{- $consumers := include "lance.databaseConsumers" $root | fromJson -}}
{{- if not (hasKey $consumers $consumer) }}{{- fail (printf "lance.databaseEnv: %q is no consumer of the catalog's database this chart delivers a credential to" $consumer) }}{{- end -}}
- { name: RASK_DATABASE_HOST, value: {{ include "lance.postgresHost" $root | quote }} }
- { name: RASK_DATABASE_PORT, value: {{ $root.Values.postgres.port | quote }} }
- { name: RASK_DATABASE_NAME, value: {{ required "postgres.catalog.database names the catalog's database" $c.database | quote }} }
{{- if eq (index $consumers $consumer).delivery "process" }}
- { name: RASK_DATABASE_CREDENTIALS_MOUNT, value: {{ $c.credentials.mount | quote }} }
- { name: RASK_DATABASE_ENGINE_ROLE, value: {{ include "lance.databaseEngineRole" (list $root $consumer) | quote }} }
{{- else }}
- { name: RASK_DATABASE_CREDENTIALS_DIR, value: {{ include "lance.databaseCredentialDir" $root | quote }} }
- { name: RASK_DATABASE_CREDENTIALS_REFRESH_SECONDS, value: {{ $c.credentials.refreshSeconds | int | quote }} }
{{- end }}
- { name: RASK_DATABASE_ROLE, value: {{ required (printf "postgres.catalog.roles.%s names the base role the %s acts as" $consumer $consumer) (index $c.roles $consumer) | quote }} }
- { name: RASK_DATABASE_SSLMODE, value: {{ include "lance.postgresSslMode" $root }} }
{{- if not $root.Values.postgres.enabled }}
- { name: RASK_DATABASE_SSLROOTCERT, value: {{ ternary (include "lance.postgresCaFile" $root) "system" (ne (include "lance.postgresCaConfigMap" $root) "") | quote }} }
{{- end }}
{{- end -}}

{{- define "lance.postgresSslMode" -}}{{ ternary "disable" "verify-full" (.Values.postgres.enabled | default false) }}{{- end -}}

{{- define "lance.postgresCaFile" -}}/etc/rask/postgres-ca/ca.crt{{- end -}}

{{- define "lance.postgresCaConfigMap" -}}
{{- $ca := dig "tls" "ca" dict .Values.postgres -}}
{{- if $ca.configMap -}}
{{- if .Values.postgres.enabled }}{{- fail "postgres.tls.ca names the CA of the platform's Postgres, and postgres.enabled reads the development Postgres, which serves no TLS inside the namespace: unset one of them" }}{{- end -}}
{{- if not $ca.key }}{{- fail "postgres.tls.ca.key names the key of the ConfigMap postgres.tls.ca.configMap that holds the CA certificate" }}{{- end -}}
{{- if or .Values.openfga.enabled .Values.openbao.enabled }}{{- fail "postgres.tls.ca names a private CA for the platform's Postgres, which the chart's own OpenFGA (openfga.enabled) and the development store's database engine (openbao.enabled) cannot mount: they verify the server against their images' trust stores, so name the platform's OpenFGA and secret store, or a server a public root signs" }}{{- end -}}
{{- $ca.configMap -}}
{{- end -}}
{{- end -}}

{{- define "lance.databaseCa" -}}
{{- $root := index . 0 -}}{{- $part := index . 1 -}}
{{- with include "lance.postgresCaConfigMap" $root -}}
{{- if eq $part "mounts" }}
- { name: postgres-ca, mountPath: {{ dir (include "lance.postgresCaFile" $root) }}, readOnly: true }
{{- else }}
- name: postgres-ca
  configMap: { name: {{ . | quote }}, items: [{ key: {{ dig "tls" "ca" "key" "" $root.Values.postgres | quote }}, path: {{ base (include "lance.postgresCaFile" $root) }} }] }
{{- end }}
{{- end -}}
{{- end -}}

{{- define "lance.databaseEngineRole" -}}
{{- printf "%s-%s" (include "lance.fullname" (index . 0)) (index . 1) -}}
{{- end -}}

{{- define "lance.databaseCredentials" -}}
{{- $c := .Values.postgres.catalog -}}{{- $cred := $c.credentials -}}
{{- if not (regexMatch "^[a-z0-9][a-z0-9_-]{0,62}$" (toString $cred.mount)) }}{{- fail (printf "postgres.catalog.credentials.mount: %q is no mount path this chart writes: a path or a wildcard would widen every store policy that reads a credential" (toString $cred.mount)) }}{{- end -}}
{{- range $role, $name := $c.roles }}{{- if not (regexMatch "^[a-z_][a-z0-9_]{0,62}$" (toString $name)) }}{{- fail (printf "postgres.catalog.roles.%s: %q is no role name this chart writes: lowercase letters, digits and _, starting with a letter or _, at most 63" $role (toString $name)) }}{{- end }}{{- end -}}
{{- $ttl := $cred.ttlSeconds | int -}}{{- $refresh := $cred.refreshSeconds | int -}}{{- $recycle := $c.pool.recycleSeconds | int -}}{{- $deadline := .Values.catalog.requestDeadlineSeconds | int -}}
{{- if or (lt $refresh 60) (lt $recycle 1) }}{{- fail (printf "postgres.catalog.credentials.refreshSeconds is %d and pool.recycleSeconds %d: a credential is issued at most once a minute, and a connection is replaced inside its credential's life" $refresh $recycle) }}{{- end -}}
{{- if ge (add $recycle $refresh 120 $deadline) $ttl }}{{- fail (printf "postgres.catalog.pool.recycleSeconds (%d) + credentials.refreshSeconds (%d) + 120 + catalog.requestDeadlineSeconds (%d) is not under credentials.ttlSeconds (%d): a catalog or maintenance connection opened on a credential the kubelet delivered up to 120 s late could serve a request past the credential's end" $recycle $refresh $deadline $ttl) }}{{- end -}}
{{- $file := $.Files.Get "files/database-credential.json" | fromJson -}}
{{- if not (and $file.creation_statements $file.revocation_statements) }}{{- fail "chart/files/database-credential.json holds no creation_statements and revocation_statements" }}{{- end -}}
{{- $out := dict -}}
{{- range $consumer, $consumed := include "lance.databaseConsumers" . | fromJson -}}
{{- $base := index $c.roles $consumer -}}
{{- $creation := list -}}{{- range $file.creation_statements }}{{- $creation = append $creation (replace "{{base}}" $base .) }}{{- end -}}
{{- $lease := include "lance.databaseLeaseSeconds" (list $ $consumed) | int -}}
{{- $_ := set $out (include "lance.databaseEngineRole" (list $ $consumer)) (dict "db_name" (include "lance.databaseEngineRole" (list $ "catalog")) "creation_statements" $creation "revocation_statements" $file.revocation_statements "default_ttl" $lease "max_ttl" $lease) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "lance.databaseCredential" -}}
{{- $root := index . 0 -}}{{- $part := index . 1 -}}{{- $role := index . 2 -}}
{{- if ne (dig $role "delivery" "" (include "lance.databaseConsumers" $root | fromJson)) "files" }}{{- fail (printf "lance.databaseCredential: %q is no consumer whose credential a Secret holds (files in lance.databaseConsumers): the store issues it its credential in its own process" $role) }}{{- end -}}
{{- if eq $part "volumes" -}}
- name: database-credential
  secret: { secretName: {{ include "lance.fullname" $root }}-database-{{ $role }}, items: [{ key: username, path: username }, { key: password, path: password }, { key: issued_at, path: issued_at }], defaultMode: 0440 }
{{- else -}}
- { name: database-credential, mountPath: {{ include "lance.databaseCredentialDir" $root }}, readOnly: true }
{{- end -}}
{{- end -}}

{{- define "lance.openfgaUrl" -}}
{{- if .Values.openfga.enabled -}}http://{{ include "lance.openfgaHost" . }}:8080
{{- else -}}{{ required "openfga.enabled is false, so OpenFGA is the platform's: set auth.fgaApiUrl to its HTTP API (docs/architecture/deployment.md, Prerequisites)" .Values.auth.fgaApiUrl }}
{{- end -}}
{{- end -}}

{{- define "lance.otlpEndpoint" -}}{{ required "observability.export.endpoint: the OTLP/HTTP endpoint every service exports to (the platform's gateway)" .Values.observability.export.endpoint }}{{- end -}}

{{- define "lance.otlpAudience" -}}{{ required "observability.identity.audience: the audience of the token each service presents to the platform's OTLP gateway" .Values.observability.identity.audience }}{{- end -}}

{{- define "lance.otlpTokenFile" -}}/var/run/secrets/rask/identity/{{ include "lance.otlpAudience" . }}/token{{- end -}}

{{- define "lance.pdb" -}}
{{- $root := index . 0 -}}{{- $component := index . 1 }}
---
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: {{ include "lance.fullname" $root }}-{{ $component }}
  labels: {{- include "lance.labels" $root | nindent 4 }}
spec:
  minAvailable: {{ $root.Values.podDisruptionBudget.minAvailable }}
  selector:
    matchLabels:
      app.kubernetes.io/component: {{ $component }}
      app.kubernetes.io/instance: {{ $root.Release.Name }}
{{- end -}}

{{- define "lance.otlpExporters" -}}
{{- $c := include "lance.catalogComponents" . | fromJsonArray -}}
{{- if .Values.maintenance.enabled }}{{- $c = append $c "maintenance-worker" }}{{- end -}}
{{- toJson $c -}}
{{- end -}}

{{- define "lance.otlpIdentity" -}}
{{- $root := index . 0 -}}{{- $part := index . 1 -}}
{{- if include "lance.otelEnabled" $root }}
{{- include "lance.identityTokens" (list $part (include "lance.otlpAudience" $root)) }}
{{- end }}
{{- end -}}

{{- define "lance.egressRules" -}}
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

{{- define "lance.tokenVerifiers" -}}
{{- if .Values.auth.enabled }}{{- include "lance.catalogComponents" . }}{{- else }}[]{{- end -}}
{{- end -}}

{{- define "lance.issuerMirrored" -}}
{{- if and (not .Values.auth.serviceAccountIssuerPublic) (or .Values.openfga.enabled .Values.objectStore.enabled) }}true{{ end -}}
{{- end -}}

{{- define "lance.componentsOf" -}}
{{- if eq . "catalog" }}{{- include "lance.catalogComponents" . }}
{{- else if eq . "maintenance" }}{{- list "maintenance-worker" | toJson }}
{{- else }}{{- list . | toJson }}{{- end -}}
{{- end -}}

{{- define "lance.objectStoreClients" -}}
{{- $clients := list -}}
{{- range (include "lance.objectStoreIdentities" . | fromJsonArray) }}
{{- $clients = concat $clients (include "lance.componentsOf" . | fromJsonArray) }}
{{- end -}}
{{- toJson $clients -}}
{{- end -}}

{{- define "lance.busClients" -}}
{{- $clients := include "lance.catalogComponents" . | fromJsonArray -}}
{{- if .Values.maintenance.enabled }}{{- $clients = append $clients "maintenance-worker" }}{{- end -}}
{{- range $app, $_ := (.Values.openbao.externalReaders | default dict) }}{{- $clients = append $clients $app }}{{- end -}}
{{- toJson (append ($clients | uniq) "nats-stream") -}}
{{- end -}}

{{- define "lance.platformEgress" -}}
{{- $v := .Values -}}
{{- $rows := list -}}
{{- $api := list -}}
{{- if not $v.auth.serviceAccountIssuerPublic }}{{- $api = include "lance.tokenVerifiers" . | fromJsonArray }}{{- end -}}
{{- if include "lance.issuerMirrored" . }}{{- $api = append $api "issuer-mirror" }}{{- end -}}
{{- if $v.openbao.enabled }}{{- $api = append $api "openbao" }}{{- end -}}
{{- if not (include "rask.isRealDeployment" .) }}{{- $api = append $api "bus-signer" }}{{- end -}}
{{- if $api -}}
{{- $rows = append $rows (dict "name" "apiserver" "value" "networkPolicy.apiServerEgress" "rules" $v.networkPolicy.apiServerEgress "reaches" "the Kubernetes API server's endpoints, at the port a policy sees after the kubernetes Service's translation" "components" $api) -}}
{{- end -}}
{{- if not $v.openfga.enabled -}}
{{- $rows = append $rows (dict "name" "openfga" "value" "auth.fgaEgress" "rules" $v.auth.fgaEgress "reaches" "the platform's OpenFGA at auth.fgaApiUrl" "components" (append (include "lance.catalogComponents" . | fromJsonArray) "openfga-model")) -}}
{{- end -}}
{{- if not $v.postgres.enabled -}}
{{- $dialers := append (include "lance.catalogComponents" . | fromJsonArray) "catalog-migrate" -}}
{{- if $v.maintenance.enabled }}{{- $dialers = append $dialers "maintenance-worker" }}{{- end -}}
{{- if $v.openfga.enabled }}{{- $dialers = concat $dialers (list "authorization-controller" "openfga-migrate") }}{{- end -}}
{{- $rows = append $rows (dict "name" "postgres" "value" "postgres.egress" "rules" $v.postgres.egress "reaches" "the platform's Postgres at postgres.externalHost" "components" $dialers) -}}
{{- end -}}
{{- if not $v.openbao.enabled -}}
{{- $rows = append $rows (dict "name" "secret-store" "value" "openbao.egress" "rules" $v.openbao.egress "reaches" "the platform's secret store at openbao.externalAddr" "components" (splitList "," (include "lance.secretReaderComponents" .) | compact)) -}}
{{- end -}}
{{- if $v.observability.enabled -}}
{{- $rows = append $rows (dict "name" "telemetry-export" "value" "observability.export.egress" "rules" $v.observability.export.egress "reaches" "the platform's OTLP gateway at observability.export.endpoint" "components" (include "lance.otlpExporters" . | fromJsonArray)) -}}
{{- end -}}
{{- if not $v.objectStore.enabled -}}
{{- $rows = append $rows (dict "name" "object-store" "value" "objectStore.egress" "rules" $v.objectStore.egress "reaches" "the platform's S3 and its STS at objectStore.externalEndpoint" "components" (include "lance.objectStoreClients" . | fromJsonArray)) -}}
{{- end -}}
{{- if and $v.auth.enabled (not $v.dex.enabled) -}}
{{- $rows = append $rows (dict "name" "issuer" "value" "auth.oidc.egress" "rules" $v.auth.oidc.egress "reaches" "the platform's IdP at auth.oidc.issuer" "components" (include "lance.tokenVerifiers" . | fromJsonArray)) -}}
{{- end -}}
{{- if $v.auth.serviceAccountIssuerPublic -}}
{{- $readers := include "lance.tokenVerifiers" . | fromJsonArray -}}
{{- if $v.openfga.enabled }}{{- $readers = append $readers "authorization-controller" }}{{- end -}}
{{- if $v.objectStore.enabled }}{{- $readers = append $readers "rustfs" }}{{- end -}}
{{- if $readers -}}
{{- $rows = append $rows (dict "name" "service-account-issuer" "value" "auth.serviceAccountIssuerEgress" "rules" $v.auth.serviceAccountIssuerEgress "reaches" "the cluster's public ServiceAccount issuer at auth.serviceAccountIssuer" "components" $readers) -}}
{{- end -}}
{{- end -}}
{{- if include "rask.isRealDeployment" . -}}
{{- $rows = append $rows (dict "name" "bus" "value" "nats.egress" "rules" $v.nats.egress "reaches" "the platform's NATS bus at nats.url" "components" (include "lance.busClients" . | fromJsonArray)) -}}
{{- end -}}
{{- toJson $rows -}}
{{- end -}}

{{- define "lance.otelEnabled" -}}
{{- if .Values.observability.enabled -}}true{{- end -}}
{{- end -}}

{{- define "lance.vaultAddr" -}}
{{- if .Values.openbao.enabled -}}http://{{ include "lance.openbaoHost" . }}:{{ .Values.openbao.port }}
{{- else -}}{{ include "lance.platformStoreAddr" . }}
{{- end -}}
{{- end -}}

{{- define "lance.vaultAddrFQDN" -}}
{{- if .Values.openbao.enabled -}}http://{{ include "lance.openbaoHost" . }}.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.openbao.port }}
{{- else -}}{{ include "lance.platformStoreAddr" . }}
{{- end -}}
{{- end -}}

{{- define "lance.platformStoreAddr" -}}
{{- $addr := required "openbao.enabled is false, so the secret store is the platform's: set openbao.externalAddr to its Vault or OpenBao (https; docs/architecture/deployment.md, Prerequisites)" .Values.openbao.externalAddr -}}
{{- if not (hasPrefix "https://" $addr) -}}
{{- fail (printf "openbao.externalAddr is %q: every service sends its ServiceAccount token and its store token to it, so the platform's secret store is reached over https only" $addr) -}}
{{- end -}}
{{- $addr -}}
{{- end -}}

{{- define "lance.natsUrl" -}}
{{- required "NATS JetStream is a prerequisite: set nats.url to the bus every service and the stream Job connect to (docs/architecture/deployment.md, Prerequisites); rask never installs it" .Values.nats.url -}}
{{- end -}}

{{- define "lance.busEnv" -}}
{{- $root := index . 0 -}}{{- $user := index . 1 -}}
{{- include "lance.busSessionUser" (list $root $user) -}}
{{- $inbox := printf "_INBOX_%s.>" $user -}}
{{- if not (has $inbox ((get (include "lance.natsTable" $root | fromJson) $user).subscribe | default list)) }}{{- fail (printf "nats.auth.users.%s grants the service %s no inbox of its own (%s): the bus would hand it no reply, neither the acknowledgement of a publish nor a message it pulls" $user $user $inbox) }}{{- end }}
- { name: RASK_BUS_URL, value: {{ include "lance.natsUrl" $root | quote }} }
- { name: RASK_BUS_USER, value: {{ $user | quote }} }
- { name: RASK_BUS_TOKEN_FILE, value: {{ include "lance.busTokenFile" $root | quote }} }
- { name: RASK_BUS_SESSION_SECONDS, value: {{ include "lance.busSessionSeconds" $root | quote }} }
{{- if include "lance.busCaConfigMap" $root }}
- { name: RASK_BUS_CA_FILE, value: {{ include "lance.busCaFile" $root | quote }} }
{{- end }}
{{- end -}}

{{- define "lance.busSessionUser" -}}
{{- $root := index . 0 -}}{{- $user := index . 1 -}}
{{- if not (has $user (include "lance.natsUsers" $root | splitList " ")) }}{{- fail (printf "the service %s connects to the bus as the user %s, which nats.auth.users does not declare" $user $user) }}{{- end -}}
{{- if not (hasKey (include "lance.natsSessions" $root | fromJson) $user) }}{{- fail (printf "the service %s connects to the bus as the user %s, which is no session user: it holds no bus credential, only its ServiceAccount token" $user $user) }}{{- end -}}
{{- end -}}

{{- define "lance.busAudience" -}}
{{- $aud := required "nats.auth.audience names the audience each session user's pod projects its bus token for, which the signer's TokenReview names" .Values.nats.auth.audience | toString -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,52}[a-z0-9])?$" $aud) }}{{- fail (printf "nats.auth.audience %q must be a lowercase name: it names the pod's token volume" $aud) }}{{- end -}}
{{- $aud -}}
{{- end -}}

{{- define "lance.busTokenFile" -}}/var/run/secrets/rask/identity/{{ include "lance.busAudience" . }}/token{{- end -}}

{{- define "lance.busSessionSeconds" -}}
{{- $s := required "nats.auth.sessionSeconds is the longest a bus session lives" .Values.nats.auth.sessionSeconds -}}
{{- if not (kindIs "float64" $s) }}{{- if not (kindIs "int64" $s) }}{{- if not (kindIs "int" $s) }}{{- fail (printf "nats.auth.sessionSeconds is %v: a number of seconds" $s) }}{{- end }}{{- end }}{{- end -}}
{{- $n := int $s -}}
{{- if lt $n 60 }}{{- fail (printf "nats.auth.sessionSeconds is %d: a session lives at least a minute, so a pod's refresh never races its own connect" $n) }}{{- end -}}
{{- if ge $n 600 }}{{- fail (printf "nats.auth.sessionSeconds is %d: a session must end before the 600 s token the pod presents for it, or a refresh would present a token about to lapse" $n) }}{{- end -}}
{{- $n -}}
{{- end -}}

{{- define "lance.busCaFile" -}}/etc/rask/bus-ca/ca.crt{{- end -}}

{{- define "lance.busCaConfigMap" -}}
{{- $ca := .Values.nats.ca | default dict -}}
{{- if $ca.configMap -}}
{{- if not $ca.key }}{{- fail "nats.ca.key names the key of the ConfigMap nats.ca.configMap that holds the bus's CA bundle" }}{{- end -}}
{{- $ca.configMap -}}
{{- end -}}
{{- end -}}

{{- define "lance.busIdentity" -}}
{{- $root := index . 0 -}}{{- $part := index . 1 -}}
{{- $ca := include "lance.busCaConfigMap" $root -}}
{{- include "lance.identityTokens" (list $part (include "lance.busAudience" $root)) }}
{{- if $ca }}
{{- if eq $part "mounts" }}
- { name: bus-ca, mountPath: {{ dir (include "lance.busCaFile" $root) }}, readOnly: true }
{{- else }}
- name: bus-ca
  configMap:
    name: {{ $ca | quote }}
    items: [{ key: {{ $root.Values.nats.ca.key | quote }}, path: {{ base (include "lance.busCaFile" $root) }} }]
{{- end }}
{{- end }}
{{- end -}}

{{- define "lance.natsTable" -}}
{{- $t := deepCopy (.Values.nats.auth.users | default dict) -}}
{{- range $paths, $grants := (.Values.nats.auth.flagged | default dict) -}}
{{- $on := true -}}
{{- range $path := splitList "," $paths -}}
{{- $v := $.Values -}}
{{- range $k := splitList "." $path }}{{- if kindIs "map" $v }}{{- $v = get $v $k }}{{- else }}{{- $v = false }}{{- end }}{{- end -}}
{{- if not $v }}{{- $on = false }}{{- end -}}
{{- end -}}
{{- if $on -}}
{{- range $u, $g := $grants -}}
{{- $row := deepCopy (get $t $u | default dict) -}}
{{- $_ := set $row "publish" (concat ($row.publish | default list) ($g.publish | default list) | uniq) -}}
{{- $_ := set $row "subscribe" (concat ($row.subscribe | default list) ($g.subscribe | default list) | uniq) -}}
{{- $_ := set $t $u $row -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- toJson $t -}}
{{- end -}}

{{- define "lance.natsUsers" -}}
{{- $names := list -}}
{{- range $u, $p := (include "lance.natsTable" . | fromJson) -}}
{{- if not (regexMatch "^[a-z0-9][a-z0-9-]*$" $u) }}{{- fail (printf "nats.auth.users.%s: a user name must match ^[a-z0-9][a-z0-9-]*$" $u) }}{{- end -}}
{{- if or (not $p.publish) (not $p.subscribe) }}{{- fail (printf "nats.auth.users.%s: an empty publish or subscribe list is issued by nsc as unrestricted" $u) }}{{- end -}}
{{- range (concat ($p.publish | default list) ($p.subscribe | default list)) }}{{- if not (regexMatch "^[A-Za-z0-9_$.*>-]+$" .) }}{{- fail (printf "nats.auth.users.%s: %q is not a NATS subject this chart can pass to nsc" $u .) }}{{- end }}{{- end -}}
{{- $names = append $names $u -}}
{{- end -}}
{{- join " " $names -}}
{{- end -}}

{{- define "lance.natsOwnAccounts" -}}
{{- $v := .Values -}}
{{- toJson (dict $v.services.catalog.appId "catalog" "maintenance-worker" "maintenance" "admin" "jobs") -}}
{{- end -}}

{{- define "lance.natsSessions" -}}
{{- $root := . -}}
{{- $own := include "lance.natsOwnAccounts" . | fromJson -}}
{{- $lakehouse := append (include "lance.serviceAccounts" . | fromJsonArray) "default" -}}
{{- $out := dict -}}
{{- $table := include "lance.natsTable" . | fromJson -}}
{{- range $u := (include "lance.natsUsers" . | splitList " " | compact) -}}
{{- $row := get $table $u -}}
{{- if hasKey $own $u -}}
{{- if hasKey $row "serviceAccount" }}{{- fail (printf "nats.auth.users.%s.serviceAccount: the lakehouse's own bus user takes its ServiceAccount from the chart, never from values" $u) }}{{- end -}}
{{- $_ := set $out $u (include "lance.saName" (list $root (get $own $u))) -}}
{{- else if hasKey $row "serviceAccount" -}}
{{- $sa := $row.serviceAccount | default "" | toString -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,251}[a-z0-9])?$" $sa) }}{{- fail (printf "nats.auth.users.%s.serviceAccount names no ServiceAccount" $u) }}{{- end -}}
{{- if has $sa $lakehouse }}{{- fail (printf "nats.auth.users.%s.serviceAccount: %q is the lakehouse's own ServiceAccount or the namespace's shared default: a session user's token names an identity of its own" $u $sa) }}{{- end -}}
{{- $_ := set $out $u $sa -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "lance.natsSessionUsers" -}}
{{- keys (include "lance.natsSessions" . | fromJson) | sortAlpha | join " " -}}
{{- end -}}

{{- define "lance.natsStaticUsers" -}}
{{- $sessions := include "lance.natsSessions" . | fromJson -}}
{{- $out := list -}}
{{- range (include "lance.natsUsers" . | splitList " " | compact) }}{{- if not (hasKey $sessions .) }}{{- $out = append $out . }}{{- end }}{{- end -}}
{{- join " " $out -}}
{{- end -}}

{{- define "lance.natsPermissions" -}}
{{- $root := . -}}
{{- $table := include "lance.natsTable" . | fromJson -}}
{{- $users := dict -}}
{{- range $u, $sa := (include "lance.natsSessions" . | fromJson) -}}
{{- $row := get $table $u -}}
{{- $_ := set $users $u (dict "serviceAccount" (include "lance.accountOf" (list $root $sa)) "publish" $row.publish "subscribe" $row.subscribe) -}}
{{- end -}}
{{- toPrettyJson (dict "audience" (include "lance.busAudience" .) "sessionSeconds" (include "lance.busSessionSeconds" . | int) "users" $users) -}}
{{- end -}}

{{- define "lance.busConsumers" -}}
{{- $v := .Values -}}
{{- $mark := dict "rask.dev/release" .Release.Name -}}
{{- $out := list -}}
{{- if $v.maintenance.enabled -}}
{{- $queue := required "maintenance.queue is unset: upgrade with --reset-then-reuse-values, not --reuse-values" $v.maintenance.queue -}}
{{- $ackWait := mul (int (required "maintenance.queue.ackWaitSeconds is required" $queue.ackWaitSeconds)) 1000000000 -}}
{{- $lastDelivery := add1 (int (required "maintenance.queue.maxDeliver is required" $queue.maxDeliver)) -}}
{{- $out = append $out (dict "stream" "MAINTENANCE_TASKS" "name" "maintenance-worker" "config" (dict
  "durable_name" "maintenance-worker" "ack_policy" "explicit" "ack_wait" $ackWait "max_deliver" $lastDelivery "filter_subject" "maintenance.task.>"
  "deliver_policy" "all" "replay_policy" "instant" "max_ack_pending" 1000 "max_waiting" 512 "metadata" $mark)) -}}
{{- $out = append $out (dict "stream" "MAINTENANCE_SCHEDULES" "name" "maintenance-due" "config" (dict
  "durable_name" "maintenance-due" "ack_policy" "explicit" "ack_wait" 30000000000 "max_deliver" -1 "filter_subject" "maintenance.due.>"
  "deliver_policy" "all" "replay_policy" "instant" "max_ack_pending" 1000 "max_waiting" 512 "metadata" $mark)) -}}
{{- $out = append $out (dict "stream" "STORE_EVENTS" "name" "maintenance-store-events" "config" (dict
  "durable_name" "maintenance-store-events" "ack_policy" "explicit" "ack_wait" 30000000000 "max_deliver" $lastDelivery "filter_subject" "store.events"
  "deliver_policy" "all" "replay_policy" "instant" "max_ack_pending" 1000 "max_waiting" 512 "metadata" $mark)) -}}
{{- if $v.maintenance.arrivalEnabled -}}
{{- $out = append $out (dict "stream" "LINEAGE" "name" "maintenance-arrival" "config" (dict
  "durable_name" "maintenance-arrival" "ack_policy" "explicit" "ack_wait" 30000000000 "max_deliver" $lastDelivery "filter_subject" $v.pubsub.topic
  "deliver_policy" "new" "replay_policy" "instant" "max_ack_pending" 1000 "max_waiting" 512 "metadata" $mark)) -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "lance.mintsDevCredentials" -}}
{{- if .Values.openbao.enabled -}}true{{- end -}}
{{- end -}}

{{- define "lance.fgaMaintainers" -}}
{{- $out := list -}}
{{- if and .Values.maintenance.enabled .Values.maintenance.vendWriteCredentials -}}
{{- $out = append $out (include "lance.saSubject" (list . "maintenance")) -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}

{{- define "lance.devCredentials" -}}
{{- $root := . -}}
{{- $out := dict -}}
{{- range $key := list "object-store-secret-key" "postgres-password" "database-issuer-password" -}}
{{- $_ := set $out $key (printf "%s-dev-credential-%s" (include "lance.fullname" $root) $key) -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}

{{- define "lance.natsMints" -}}
{{- include "lance.mintsDevCredentials" . -}}
{{- end -}}

{{- define "lance.natsFiles" -}}
{{- $files := dict -}}
{{- if include "lance.natsMints" . }}
{{- $_ := set $files "nats-box-creds" (list "nats-user-monitor") }}
{{- $_ := set $files "nats-auth" (list "nats-server" "nats-route") }}
{{- $_ := set $files "nats-signer" (list "nats-callout") }}
{{- if .Values.objectStore.enabled }}{{- $_ := set $files "object-store-bus-creds" (list "nats-user-object-store") }}{{- end }}
{{- end -}}
{{- toJson $files -}}
{{- end -}}

{{- define "lance.otelEnv" -}}
{{- $root := index . 0 -}}
{{- $svc := index . 1 -}}
{{- $o := $root.Values.observability -}}
- { name: OTEL_SERVICE_NAME, value: {{ $svc | quote }} }
- { name: OTEL_EXPORTER_OTLP_ENDPOINT, value: "{{ include "lance.otlpEndpoint" $root }}" }
- { name: OTEL_EXPORTER_OTLP_PROTOCOL, value: "http/protobuf" }
- { name: OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER, value: "rask_service_account" }
- { name: RASK_OTLP_TOKEN_FILE, value: {{ include "lance.otlpTokenFile" $root | quote }} }
- { name: OTEL_TRACES_EXPORTER, value: "otlp" }
- { name: OTEL_METRICS_EXPORTER, value: "otlp" }

- { name: OTEL_LOGS_EXPORTER, value: "otlp" }

- { name: OTEL_METRIC_EXPORT_INTERVAL, value: "15000" }
- { name: OTEL_EXPORTER_OTLP_COMPRESSION, value: "gzip" }
- { name: OTEL_TRACES_SAMPLER, value: "always_on" }
- { name: OTEL_PROPAGATORS, value: "tracecontext" }
- { name: OTEL_PYTHON_DISABLED_INSTRUMENTATIONS, value: "fastapi,sqlalchemy,system_metrics" }
- { name: OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED, value: "true" }
- { name: OTEL_SEMCONV_STABILITY_OPT_IN, value: "http" }
- { name: OTEL_RESOURCE_ATTRIBUTES, value: "{{ include "rask.otelResourceAttrs" $root }}" }
{{- end -}}

{{- define "lance.preStop" -}}
lifecycle:
  preStop:
    exec:
      command: ["sh", "-c", "sleep {{ .Values.lifecycle.preStopSeconds }}"]
{{- end -}}

{{- define "lance.deadlineGrace" -}}
{{- $root := index . 0 -}}{{- $deadline := index . 1 -}}{{- $l := $root.Values.lifecycle -}}
{{- add $l.preStopSeconds (int (required "a service's requestDeadlineSeconds" $deadline)) (required "lifecycle.teardownSeconds" $l.teardownSeconds) -}}
{{- end -}}

{{- define "rask.shutdownArg" -}}
{{- $r := . -}}{{- $g := 0 -}}
{{- if kindIs "slice" . }}{{ $r = index . 0 }}{{ $g = index . 1 }}{{ else }}{{ $g = .Values.lifecycle.terminationGracePeriodSeconds }}{{ end -}}
{{- $l := $r.Values.lifecycle -}}
{{- $t := sub $g (add $l.preStopSeconds (required "lifecycle.teardownSeconds" $l.teardownSeconds)) -}}
{{- if or (le $t 0) (lt (int $l.teardownSeconds) 0) }}{{ fail "lifecycle: need 0 <= teardownSeconds < grace - preStopSeconds" }}{{ end -}}
- "--timeout-graceful-shutdown={{ $t }}"
{{- end -}}

{{- define "lance.resources" -}}
{{- $tier := (index .root.Values.resources .comp) | default .root.Values.resources.default -}}
{{- toYaml $tier -}}
{{- end -}}

{{- define "lance.spreadConstraints" -}}
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: DoNotSchedule
    nodeTaintsPolicy: Honor
    labelSelector:
      matchLabels:
        app.kubernetes.io/component: {{ . }}
{{- end -}}

{{- define "rask.headerLimitArgs" -}}
- "--http=h11"
- "--h11-max-incomplete-event-size=65536"
{{- end -}}

{{- define "rask.proxyHeaderArgs" -}}
{{- $cidr := .Values.forwardedAllowIps | default "127.0.0.1" -}}
{{- if eq (toString $cidr) "*" -}}
{{- fail "forwardedAllowIps must not be '*': it trusts every peer, so any client can forge its own source IP via x-forwarded-for. Set it to the ingress controller's pod CIDR." -}}
{{- end -}}
- "--proxy-headers"
- "--forwarded-allow-ips={{ $cidr }}"
- "--timeout-keep-alive={{ required "backendKeepAliveSeconds" .Values.backendKeepAliveSeconds | int }}"
{{- end -}}

{{/*
The kubelet's probes of a lakehouse app. The port `probes` is served by a thread of its own: on the serving port a burst of
requests holds a probe past these timeouts.
*/}}
{{- define "lance.appProbes" -}}
{{/**/}}
startupProbe:
  httpGet: { path: /livez, port: probes }
  periodSeconds: 10
  failureThreshold: 30
readinessProbe:
  httpGet: { path: /readyz, port: probes }
  initialDelaySeconds: 5
  periodSeconds: 10
livenessProbe:
  httpGet: { path: /livez, port: probes }
  initialDelaySeconds: 10
  periodSeconds: 20
  timeoutSeconds: 3
  failureThreshold: 3
{{- end -}}

{{- define "lance.rootSecurityContext" -}}
securityContext:
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities:
    drop: ["ALL"]
  seccompProfile:
    type: RuntimeDefault
{{- end -}}

{{- define "lance.rootlessSecurityContext" -}}
securityContext:
  runAsNonRoot: true
  runAsUser: {{ . }}
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities:
    drop: ["ALL"]
  seccompProfile:
    type: RuntimeDefault
{{- end -}}

{{- define "lance.podSecurityContext" -}}
securityContext:
  runAsNonRoot: true
  seccompProfile:
    type: RuntimeDefault
{{- end -}}

{{- define "lance.databasePodSecurityContext" -}}
{{ include "lance.podSecurityContext" . }}
  fsGroup: 10001
{{- end -}}

{{- define "lance.securityContext" -}}
securityContext:
  runAsNonRoot: true
  allowPrivilegeEscalation: false
  {{/**/}}
  readOnlyRootFilesystem: {{ .Values.security.readOnlyRootFilesystem }}
  capabilities:
    drop: ["ALL"]
  seccompProfile:
    type: RuntimeDefault
{{- end -}}

{{- define "lance.tmpMount" -}}
- { name: tmp, mountPath: /tmp }
{{- end -}}

{{- define "lance.tmpVolume" -}}
- { name: tmp, emptyDir: { sizeLimit: {{ .Values.security.tmpSizeLimit | default "2Gi" | quote }} } }
{{- end -}}

{{- define "rask.image" -}}
{{- $root := index . 0 -}}{{- $name := index . 1 -}}

{{- $override := "" -}}{{- if gt (len .) 2 -}}{{- $override = index . 2 -}}{{- end -}}
{{- $i := $root.Values.image -}}

{{- $perDigest := "" -}}{{- if $i.digests -}}{{- $perDigest = index $i.digests $name | default "" -}}{{- end -}}
{{- $perTag := "" -}}{{- if $i.tags -}}{{- $perTag = index $i.tags $name | default "" -}}{{- end -}}
{{- $digest := $perDigest | default ($i.digest | default "") -}}
{{- $override = $perTag | default $override -}}
{{- if $i.localImages -}}

{{- printf "%s:%s" $name (required "image.tag must be set" ($override | default $i.tag)) -}}
{{- else -}}
{{- $repo := required "image.repository must be set to a registry (e.g. ghcr.io/<org>/<repo>), or set image.localImages=true if the images are side-loaded into the node (make k3s-import). A bare name resolves to Docker Hub and will ImagePullBackOff." $i.repository -}}
{{- if $digest -}}
{{- printf "%s/%s@%s" $repo $name $digest -}}
{{- else -}}
{{- printf "%s/%s:%s" $repo $name (required "image.tag must be set (a release tag in prod; `dev` locally), or set image.digest" ($override | default $i.tag)) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "lance.governedAuthAck" -}}
- { name: RASK_INSECURE_ALLOW_UNAUTHENTICATED, value: "true" }
{{- end -}}

{{- define "lance.identityTokens" -}}
{{- $part := first . -}}
{{- range rest . }}
{{- if eq $part "volumes" }}
- name: identity-{{ . }}
  projected:
    sources:
      - serviceAccountToken: { path: token, audience: {{ . }}, expirationSeconds: 600 }
{{- else }}
- { name: identity-{{ . }}, mountPath: /var/run/secrets/rask/identity/{{ . }}, readOnly: true }
{{- end }}
{{- end }}
{{- end -}}

{{- define "lance.accountOf" -}}
{{- $root := index . 0 -}}
{{- printf "system:serviceaccount:%s:%s" $root.Release.Namespace (index . 1) -}}
{{- end -}}

{{- define "lance.subjectOf" -}}
{{- printf "kubernetes~%s" (include "lance.accountOf" .) -}}
{{- end -}}

{{- define "lance.saName" -}}
{{- printf "%s-sa-%s" (include "lance.fullname" (index . 0)) (index . 1) -}}
{{- end -}}

{{- define "lance.saSubject" -}}
{{- include "lance.subjectOf" (list (index . 0) (include "lance.saName" .)) -}}
{{- end -}}

{{- define "lance.saComponents" -}}
{{- $components := list "catalog" "catalog-migrate" "maintenance" "jobs" "issuer-mirror" "hooks" -}}
{{- toJson $components -}}
{{- end -}}

{{- define "lance.objectStoreIdentities" -}}
{{- $root := . -}}
{{- $identities := list -}}
{{- range (include "lance.saComponents" . | fromJsonArray) }}
{{- if and (has . (list "catalog" "maintenance")) (or (ne . "maintenance") $root.Values.maintenance.enabled) }}{{- $identities = append $identities . }}{{- end }}
{{- end -}}
{{- toJson $identities -}}
{{- end -}}

{{- define "lance.objectStorePolicy" -}}
{{- $statements := include (printf "lance.objectStorePolicy.%s" (index . 1)) (index . 0) | fromJsonArray -}}
{{- toPrettyJson (dict "Version" "2012-10-17" "Statement" $statements) -}}
{{- end -}}

{{- /* The tagging actions are for the bucket tag `rask.warehouse`, which marks a bucket as one warehouse's. */ -}}
{{- define "lance.objectStorePolicy.catalog" -}}
{{- toJson (list (dict "Sid" "TheWholeDataPlaneItGoverns" "Effect" "Allow" "Action" (list "s3:ListBucket" "s3:ListBucketVersions" "s3:GetBucketLocation" "s3:ListAllMyBuckets" "s3:GetObject" "s3:PutObject" "s3:DeleteObject" "s3:DeleteObjectVersion" "s3:AbortMultipartUpload" "s3:CreateBucket" "s3:DeleteBucket" "s3:GetBucketTagging" "s3:PutBucketTagging") "Resource" (list "arn:aws:s3:::*" "arn:aws:s3:::*/*"))) -}}
{{- end -}}

{{- /* Every bucket is granted because the catalog creates warehouse buckets at runtime, which no render can name. */ -}}
{{- define "lance.objectStorePolicy.maintenance" -}}
{{- toJson (list
  (dict "Sid" "ListAccountForReconcileDriftReport" "Effect" "Allow" "Action" (list "s3:ListAllMyBuckets") "Resource" (list "arn:aws:s3:::*"))
  (dict "Sid" "ListEveryBucketItSweeps" "Effect" "Allow" "Action" (list "s3:ListBucket" "s3:GetBucketLocation") "Resource" (list "arn:aws:s3:::*"))
  (dict "Sid" "ReadEachTablesHistoryAndNoData" "Effect" "Allow" "Action" (list "s3:GetObject") "Resource" (list "arn:aws:s3:::*/_versions" "arn:aws:s3:::*/_versions/*.manifest" "arn:aws:s3:::*/_refs/*.json" "arn:aws:s3:::*/_transactions/*.txn" "arn:aws:s3:::*/__manifest/*" "arn:aws:s3:::*/tree"))
  (dict "Sid" "ReadEachBucketsEventConfiguration" "Effect" "Allow" "Action" (list "s3:GetBucketNotification") "Resource" (list "arn:aws:s3:::*"))) -}}
{{- end -}}

{{- define "lance.objectStoreSessionEnv" -}}
{{- $root := index . 0 -}}{{- $prefix := index . 1 -}}{{- $component := index . 2 -}}
{{- $identity := $root.Values.objectStore.identity -}}
- { name: {{ $prefix }}_S3_WEB_IDENTITY_TOKEN_FILE, value: "/var/run/secrets/rask/identity/{{ include "lance.objectStoreAudience" $root }}/token" }
- { name: {{ $prefix }}_S3_STS_ENDPOINT, value: {{ include "lance.s3Endpoint" $root | quote }} }
- { name: {{ $prefix }}_S3_ASSUME_ROLE_ARN, value: {{ required (printf "objectStore.identity.roleArns.%s names the role the %s token is exchanged for" $component $component) (index $identity.roleArns $component) | quote }} }
- { name: {{ $prefix }}_S3_SESSION_SECONDS, value: {{ required "objectStore.identity.sessionSeconds is how long each store session lasts" $identity.sessionSeconds | quote }} }
{{- end -}}

{{- define "lance.objectStoreCaFile" -}}/etc/rask/object-store-ca/ca.crt{{- end -}}

{{- define "lance.objectStoreCaConfigMap" -}}
{{- $ca := .Values.objectStore.ca | default dict -}}
{{- if $ca.configMap -}}
{{- if .Values.objectStore.enabled }}{{- fail "objectStore.ca names the CA of the platform's object store, and objectStore.enabled reads the development store, which serves plain HTTP inside the namespace: unset one of them" }}{{- end -}}
{{- if not $ca.key }}{{- fail "objectStore.ca.key names the key of the ConfigMap objectStore.ca.configMap that holds the CA bundle" }}{{- end -}}
{{- $ca.configMap -}}
{{- end -}}
{{- end -}}

{{- define "lance.objectStoreCa" -}}
{{- $root := index . 0 -}}{{- $part := index . 1 -}}
{{- $file := include "lance.objectStoreCaFile" $root -}}
{{- with include "lance.objectStoreCaConfigMap" $root -}}
{{- if eq $part "env" }}
- { name: RASK_S3_CA_BUNDLE, value: {{ $file | quote }} }
- { name: SSL_CERT_FILE, value: {{ $file | quote }} }
{{- else if eq $part "mounts" }}
- { name: object-store-ca, mountPath: {{ dir $file }}, readOnly: true }
{{- else }}
- name: object-store-ca
  configMap: { name: {{ . | quote }}, items: [{ key: {{ $root.Values.objectStore.ca.key | quote }}, path: {{ base $file }} }] }
{{- end }}
{{- end -}}
{{- end -}}

{{- define "lance.extraStoreIdentities" -}}
{{- $root := . -}}
{{- $own := include "lance.serviceAccounts" . | fromJsonArray -}}
{{- $names := list -}}
{{- range $name, $_ := .Values.objectStore.identity.extra | default dict }}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" $name) }}{{- fail (printf "objectStore.identity.extra: %q names no ServiceAccount" $name) }}{{- end -}}
{{- if or (has $name $own) (hasPrefix (printf "%s-sa-" (include "lance.fullname" $root)) $name) (eq $name "default") }}{{- fail (printf "objectStore.identity.extra: %q is the lakehouse's own ServiceAccount, whose policy the chart alone grants" $name) }}{{- end -}}
{{- $names = append $names $name -}}
{{- end -}}
{{- toJson $names -}}
{{- end -}}

{{- /* `objectStore.provisioning.clients`, checked, as JSON: `buckets`, `owners` (`<bucket>=<client>`) and `identities`
(`{subject, policy}`). A policy lists only the keys its prefixes match. */ -}}
{{- define "lance.storeClients" -}}
{{- $root := . -}}
{{- $clients := .Values.objectStore.provisioning.clients | default dict -}}
{{- if and $clients (not .Values.objectStore.enabled) }}{{- fail "objectStore.provisioning.clients declares a client on the development store, which this release does not provision: a platform store's operator provisions a client" }}{{- end -}}
{{- $lakehouse := concat (list .Values.objectStore.bucket) (splitList "," (include "lance.maintenancePlatformBuckets" .)) -}}
{{- $subjects := list -}}
{{- range $name := include "lance.extraStoreIdentities" . | fromJsonArray }}{{- $subjects = append $subjects (printf "system:serviceaccount:%s:%s" $root.Release.Namespace $name) }}{{- end -}}
{{- $buckets := list -}}{{- $owners := list -}}{{- $identities := list -}}
{{- range $client, $entry := $clients }}
{{- $own := $entry.buckets | default list -}}
{{- range $own }}
{{- /* RustFS 1.0.3 reserves the bucket name `rustfs`. */ -}}
{{- if or (has . $lakehouse) (eq . "rustfs") }}{{- fail (printf "objectStore.provisioning.clients.%s: bucket %q is the lakehouse's, which no client is granted" $client .) }}{{- end -}}
{{- if has . $buckets }}{{- fail (printf "objectStore.provisioning.clients.%s: bucket %q is declared by another client" $client .) }}{{- end -}}
{{- $buckets = append $buckets . -}}{{- $owners = append $owners (printf "%s=%s" . $client) -}}
{{- end -}}
{{- range $name, $policy := $entry.policies | default dict }}
{{- $subject := $policy.subject -}}
{{- if not (regexMatch "^system:serviceaccount:[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?:[a-z0-9]([-.a-z0-9]{0,251}[a-z0-9])?$" ($subject | default "")) }}{{- fail (printf "objectStore.provisioning.clients.%s.policies.%s: subject %q names no ServiceAccount" $client $name $subject) }}{{- end -}}
{{- if hasPrefix (printf "system:serviceaccount:%s:" $root.Release.Namespace) $subject }}{{- fail (printf "objectStore.provisioning.clients.%s.policies.%s: subject %q is in the release's namespace, whose store identities the chart alone grants" $client $name $subject) }}{{- end -}}
{{- if has $subject $subjects }}{{- fail (printf "objectStore.provisioning.clients.%s.policies.%s: subject %q holds another entry's policy" $client $name $subject) }}{{- end -}}
{{- $subjects = append $subjects $subject -}}
{{- $objects := list -}}{{- $listed := false -}}
{{- range $policy.actions | default list }}
{{- if eq . "s3:ListBucket" }}{{- $listed = true }}{{- else if has . (list "s3:GetObject" "s3:PutObject" "s3:DeleteObject" "s3:AbortMultipartUpload" "s3:ListMultipartUploadParts") }}{{- $objects = append $objects . }}{{- else }}{{- fail (printf "objectStore.provisioning.clients.%s.policies.%s: action %q is not an object action a client may hold" $client $name .) }}{{- end -}}
{{- end -}}
{{- if not (or $objects $listed) }}{{- fail (printf "objectStore.provisioning.clients.%s.policies.%s names no action" $client $name) }}{{- end -}}
{{- $keys := dict -}}{{- $resources := list -}}
{{- range $policy.prefixes | default list }}
{{- $bucket := first (splitList "/" .) -}}{{- $key := trimPrefix (printf "%s/" $bucket) . -}}
{{- if or (not (has $bucket $own)) (eq $key "") (eq $key .) }}{{- fail (printf "objectStore.provisioning.clients.%s.policies.%s: prefix %q is not a key pattern in one of the client's own buckets" $client $name .) }}{{- end -}}
{{- $resources = append $resources (printf "arn:aws:s3:::%s" .) -}}
{{- /* RustFS does not match the prefix `x/` against `x/*`, so the folder's own prefix is granted beside the pattern. */ -}}
{{- $listedKeys := ternary (list (trimSuffix "*" $key) $key) (list $key) (and (hasSuffix "/*" $key) (ne $key "*")) -}}
{{- $_ := set $keys $bucket (concat (get $keys $bucket | default list) $listedKeys) -}}
{{- end -}}
{{- if not $resources }}{{- fail (printf "objectStore.provisioning.clients.%s.policies.%s names no prefix" $client $name) }}{{- end -}}
{{- $statements := list -}}
{{- if $objects }}{{- $statements = append $statements (dict "Sid" "Objects" "Effect" "Allow" "Action" $objects "Resource" $resources) }}{{- end -}}
{{- if $listed }}
{{- range $index, $bucket := keys $keys | sortAlpha }}{{- $patterns := get $keys $bucket -}}
{{- $listing := dict "Sid" (printf "ListBucket%d" $index) "Effect" "Allow" "Action" (list "s3:ListBucket") "Resource" (list (printf "arn:aws:s3:::%s" $bucket)) -}}
{{- /* `StringLike` on `s3:prefix` refuses a listing that sends no prefix, so a grant on the whole bucket carries no condition. */ -}}
{{- if not (has "*" $patterns) }}{{- $_ := set $listing "Condition" (dict "StringLike" (dict "s3:prefix" $patterns)) }}{{- end -}}
{{- $statements = append $statements $listing -}}
{{- end -}}
{{- end -}}
{{- $identities = append $identities (dict "subject" $subject "policy" (dict "Version" "2012-10-17" "Statement" $statements)) -}}
{{- end -}}
{{- end -}}
{{- toJson (dict "buckets" $buckets "owners" $owners "identities" $identities) -}}
{{- end -}}

{{- define "lance.extraStorePolicy" -}}
{{- toPrettyJson (dict "Version" "2012-10-17" "Statement" (index (index . 0).Values.objectStore.identity.extra (index . 1))) -}}
{{- end -}}

{{- define "lance.serviceAccounts" -}}
{{- $root := . -}}{{- $fullname := include "lance.fullname" . -}}
{{- $names := list (printf "%s-openfga" .Release.Name) -}}
{{- range (include "lance.saComponents" . | fromJsonArray) }}{{- $names = append $names (include "lance.saName" (list $root .)) }}{{- end -}}
{{- if .Values.console.enabled }}{{- $names = append $names (include "lance.saName" (list $root "console")) }}{{- end -}}
{{- toJson $names -}}
{{- end -}}

{{- define "lance.saAccount" -}}
{{- include "lance.accountOf" (list (index . 0) (include "lance.saName" .)) -}}
{{- end -}}

{{- define "lance.saVerifier" -}}
{{- $root := index . 0 -}}{{- $part := index . 1 -}}{{- $door := index . 2 -}}
{{- if $root.Values.auth.enabled -}}
{{- if eq $part "env" }}
- { name: RASK_SA_ISSUER, value: {{ required "auth.serviceAccountIssuer names the issuer of the cluster's ServiceAccount tokens, which every door verifies a service's token against; with none, no service account is admitted and no refusal says why" $root.Values.auth.serviceAccountIssuer | quote }} }
- { name: RASK_SA_AUDIENCE, value: {{ printf "rask-%s" $door }} }
- { name: RASK_SA_MAX_TOKEN_SECONDS, value: {{ $root.Values.auth.serviceAccountMaxTokenSeconds | quote }} }
{{- if not $root.Values.auth.serviceAccountIssuerPublic }}
- { name: RASK_SA_FETCH_TOKEN_FILE, value: /var/run/secrets/rask/sa-fetch/token }
- { name: RASK_SA_CA_FILE, value: /var/run/secrets/rask/sa-fetch/ca.crt }
{{- end }}
{{- else if not $root.Values.auth.serviceAccountIssuerPublic }}
{{- include "lance.saFetch" $part }}
{{- end }}
{{- end -}}
{{- end -}}

{{- define "lance.saFetch" -}}
{{- if eq . "volumes" }}
- name: sa-fetch
  projected:
    sources:
      - serviceAccountToken: { path: token, expirationSeconds: 3600 }
      - configMap: { name: kube-root-ca.crt, items: [{ key: ca.crt, path: ca.crt }] }
{{- else }}
- { name: sa-fetch, mountPath: /var/run/secrets/rask/sa-fetch, readOnly: true }
{{- end }}
{{- end -}}

{{- define "lance.oidcIssuer" -}}
{{- $issuer := required "auth.oidc.issuer must name the IdP every governed door trusts: the development Dex's issuer with dex.enabled, the platform's IdP otherwise" .Values.auth.oidc.issuer -}}
{{- if and (not .Values.dex.enabled) (not (hasPrefix "https://" $issuer)) -}}
{{- fail (printf "auth.oidc.issuer=%s is not https. Without the development Dex (dex.enabled=false) the issuer is the platform's IdP, and every governed door fetches the keys it checks each token against from it: over http, whoever answers that address on the path chooses them. Name the IdP's https issuer." $issuer) -}}
{{- end -}}
{{- $issuer -}}
{{- end -}}

{{- define "lance.oidcIdpIdFormat" -}}
{{- $setting := index . 0 -}}{{- $idp := index . 1 -}}
{{- if or (not (kindIs "string" $idp)) (eq $idp "kubernetes") (hasSuffix "-client" $idp) (not (regexMatch "^[a-z0-9-]+$" $idp)) -}}
{{- fail (printf "%s=%v is not a person's idp id: lower-case letters, digits and '-', never kubernetes and never ending in -client, the machine identities'" $setting $idp) -}}
{{- end -}}
{{- end -}}

{{- define "lance.oidcIdpId" -}}
{{- $idp := .Values.auth.oidc.idpId | default (ternary "dex" "" .Values.dex.enabled) -}}
{{- if not $idp -}}
{{- fail "auth.oidc.idpId must name the idp id of the IdP's people and clients (e.g. corp): a person is <idp-id>~<subject>, a client signed in for itself <idp-id>-client~<client id>" -}}
{{- end -}}
{{- include "lance.oidcIdpIdFormat" (list "auth.oidc.idpId" $idp) -}}
{{- $idp -}}
{{- end -}}

{{- define "lance.oidcConnectors" -}}
{{- $connectors := deepCopy (.Values.auth.oidc.connectors | default dict) -}}
{{- if and .Values.dex.enabled (not .Values.auth.oidc.subjectClaims) (not (hasKey $connectors "local")) -}}
{{- $_ := set $connectors "local" "dex" -}}
{{- end -}}
{{- range $connector, $idp := $connectors -}}
{{- if not $connector -}}
{{- fail "auth.oidc.connectors names an empty connector id: Dex names every connector" -}}
{{- end -}}
{{- include "lance.oidcIdpIdFormat" (list (printf "auth.oidc.connectors.%s" $connector) $idp) -}}
{{- end -}}
{{- if $connectors -}}{{- toJson $connectors -}}{{- end -}}
{{- end -}}

{{- define "lance.oidcClientMarkerFormat" -}}
{{- $setting := index . 0 -}}{{- $marker := index . 1 -}}
{{- if or (not (kindIs "string" $marker.claim)) (not $marker.claim) (has $marker.claim (list "iss" "sub" "aud" "exp" "iat")) -}}
{{- fail (printf "%s.claim must name the claim the IdP marks its client's own token with (e.g. client_id), never one every token carries" $setting) -}}
{{- end -}}
{{- toJson (pick $marker "claim" "value") -}}
{{- end -}}

{{- define "lance.oidcClientMarker" -}}
{{- with .Values.auth.oidc.clientMarker -}}
{{- include "lance.oidcClientMarkerFormat" (list "auth.oidc.clientMarker" .) -}}
{{- end -}}
{{- end -}}

{{- define "lance.oidcProviders" -}}
{{- $providers := list -}}
{{- $primary := include "lance.oidcIssuer" . | trimSuffix "/" -}}
{{- $claimed := dict -}}
{{- $connectors := include "lance.oidcConnectors" . | default "{}" | fromJson -}}
{{- range $idp := append (values $connectors) (include "lance.oidcIdpId" .) -}}{{- $_ := set $claimed $idp $primary -}}{{- end -}}
{{- $issuers := list $primary -}}
{{- range $index, $provider := .Values.auth.oidc.providers | default list -}}
{{- $at := printf "auth.oidc.providers[%d]" $index -}}
{{- $issuer := required (printf "%s.issuer names the issuer's https URL" $at) $provider.issuer -}}
{{- if not (hasPrefix "https://" $issuer) -}}
{{- fail (printf "%s.issuer=%s is not https: every governed door fetches the keys it checks each token against from it" $at $issuer) -}}
{{- end -}}
{{- if has (trimSuffix "/" $issuer) $issuers -}}
{{- fail (printf "%s.issuer=%s is named as an issuer twice: one token would be named by two rules" $at $issuer) -}}
{{- end -}}
{{- $issuers = append $issuers (trimSuffix "/" $issuer) -}}
{{- $idp := required (printf "%s.idpId names the issuer's idp id" $at) $provider.idpId -}}
{{- include "lance.oidcIdpIdFormat" (list (printf "%s.idpId" $at) $idp) -}}
{{- $out := dict "issuer" $issuer "idp_id" $idp -}}
{{- $own := list $idp -}}
{{- with $provider.connectors -}}
{{- range $connector, $mapped := . -}}
{{- if not $connector -}}{{- fail (printf "%s.connectors names an empty connector id" $at) -}}{{- end -}}
{{- include "lance.oidcIdpIdFormat" (list (printf "%s.connectors.%s" $at $connector) $mapped) -}}
{{- $own = append $own $mapped -}}
{{- end -}}
{{- $_ := set $out "connectors" . -}}
{{- end -}}
{{- range $own | uniq -}}
{{- if hasKey $claimed . -}}
{{- fail (printf "%s names the idp id %s, which %s names too: their people would share one namespace" $at . (get $claimed .)) -}}
{{- end -}}
{{- $_ := set $claimed . $issuer -}}
{{- end -}}
{{- with $provider.subjectClaims -}}
{{- if $provider.connectors -}}{{- fail (printf "%s.subjectClaims is never set beside its connectors" $at) -}}{{- end -}}
{{- range . -}}{{- if or (not (kindIs "string" .)) (not .) -}}{{- fail (printf "%s.subjectClaims names %v, which is no claim" $at .) -}}{{- end -}}{{- end -}}
{{- $_ := set $out "subject_claims" . -}}
{{- end -}}
{{- with $provider.discoveryUrl -}}{{- $_ := set $out "discovery_url" . -}}{{- end -}}
{{- with $provider.clientMarker -}}
{{- $_ := set $out "client_marker" (include "lance.oidcClientMarkerFormat" (list (printf "%s.clientMarker" $at) .) | fromJson) -}}
{{- end -}}
{{- $providers = append $providers $out -}}
{{- end -}}
{{- if $providers -}}{{- toJson $providers -}}{{- end -}}
{{- end -}}

{{- define "lance.oidcSubjectClaims" -}}
{{- $claims := .Values.auth.oidc.subjectClaims | default list -}}
{{- if $claims -}}
{{- if include "lance.oidcConnectors" . -}}
{{- fail "auth.oidc.subjectClaims is never set beside auth.oidc.connectors: a Dex connector reports its user id in federated_claims" -}}
{{- end -}}
{{- range $claims -}}
{{- if or (not (kindIs "string" .)) (not .) -}}
{{- fail (printf "auth.oidc.subjectClaims names %v, which is no claim" .) -}}
{{- end -}}
{{- end -}}
{{- toJson $claims -}}
{{- end -}}
{{- end -}}

{{- define "lance.bootstrapAdmin" -}}
{{- $admin := .Values.auth.bootstrapAdmin | default "" | toString -}}
{{- if and $admin (or (hasPrefix "kubernetes~" $admin) (regexMatch "^[a-z0-9-]*-client~" $admin) (not (regexMatch "^[a-z0-9-]+~[^[:cntrl:]]+$" $admin))) -}}
{{- fail (printf "auth.bootstrapAdmin=%s is not a person's principal (never kubernetes~ nor an <idp-id>-client~ machine): name them <idp-id>~<subject>, auth.oidc.idpId and the subject the issuer names them by, or the idp id auth.oidc.connectors gives their Dex connector and the user id it reports (dex~<userID> for a development Dex user)" $admin) -}}
{{- end -}}
{{- $admin -}}
{{- end -}}

{{- define "lance.declaration" -}}
{{- $admin := include "lance.bootstrapAdmin" . -}}
{{- $roles := list -}}
{{- range $principal, $relations := (include "lance.fgaEstateRoles" . | fromJson) -}}
{{- range $relations -}}{{- $roles = append $roles (dict "relation" . "principal" $principal) -}}{{- end -}}
{{- end -}}
{{- dict "admins" (ternary (list $admin) list (ne $admin "")) "roles" $roles | toJson -}}
{{- end -}}

{{- define "lance.oidcAudience" -}}
{{- $audience := required "auth.oidc.audience names the lakehouse's own audience, which every governed door checks" .Values.auth.oidc.audience -}}
{{- $audience -}}
{{- end -}}

{{- define "lance.oidcAudienceScope" -}}
{{- .Values.auth.oidc.audienceScope | default (printf "audience:server:client_id:%s" (include "lance.oidcAudience" .)) -}}
{{- end -}}

{{- define "lance.governedOidcEnv" -}}
{{- $root := . }}
- { name: RASK_OIDC_ENABLED, value: "true" }
- { name: RASK_OIDC_ISSUER, value: {{ include "lance.oidcIssuer" $root | quote }} }
{{- if $root.Values.dex.enabled }}
- { name: RASK_OIDC_DISCOVERY_URL, value: "http://{{ include "lance.dexHost" $root }}:{{ $root.Values.dex.port }}/dex" }
{{- end }}
- { name: RASK_OIDC_AUDIENCE, value: {{ include "lance.oidcAudience" $root | quote }} }
- { name: RASK_OIDC_ALLOW_INSECURE, value: {{ ternary "true" "false" $root.Values.dex.enabled | quote }} }
- { name: RASK_OIDC_IDP_ID, value: {{ include "lance.oidcIdpId" $root | quote }} }
{{- with include "lance.oidcSubjectClaims" $root }}
- { name: RASK_OIDC_SUBJECT_CLAIMS, value: {{ . | quote }} }
{{- end }}
{{- with include "lance.oidcConnectors" $root }}
- { name: RASK_OIDC_CONNECTORS, value: {{ . | quote }} }
{{- end }}
{{- with include "lance.oidcClientMarker" $root }}
- { name: RASK_OIDC_CLIENT_MARKER, value: {{ . | quote }} }
{{- end }}
{{- with include "lance.oidcProviders" $root }}
- { name: RASK_OIDC_PROVIDERS, value: {{ . | quote }} }
{{- end }}
{{- end -}}

{{- define "lance.fgaListDeadline" -}}
{{- $deadline := toString .Values.auth.fgaListDeadline }}
{{- if not (regexMatch "^[0-9]+(\\.[0-9]+)?s$" $deadline) }}
{{- fail (printf "auth.fgaListDeadline is %q: give it in seconds with an `s`, as `3s`" $deadline) }}
{{- end }}
{{- $deadline }}
{{- end -}}

{{- define "lance.governedFgaEnv" -}}
{{- $root := index . 0 }}{{- $name := index . 1 }}
- { name: RASK_FGA_ENABLED, value: "true" }
{{- if include "lance.isFgaWriter" (list $root $name) }}
- { name: RASK_FGA_API_URL, value: {{ include "lance.openfgaUrl" $root | quote }} }
- { name: RASK_FGA_LIST_DEADLINE_SECONDS, value: {{ trimSuffix "s" (include "lance.fgaListDeadline" $root) | quote }} }
- { name: RASK_FGA_TIMEOUT_SECONDS, value: {{ required "auth.fgaTimeoutSeconds is required" $root.Values.auth.fgaTimeoutSeconds | quote }} }
{{- include "lance.governedFgaPins" $root }}
{{- end }}
{{- include "lance.fgaCredential" (list $root "env" $name) }}
{{- end -}}

{{- define "lance.openfgaAudience" -}}rask-openfga{{- end -}}

{{- define "lance.fgaWriters" -}}
catalog
{{- end -}}

{{- define "lance.isFgaWriter" -}}
{{- if has (index . 1) (include "lance.fgaWriters" (index . 0) | splitList " ") }}true{{ end -}}
{{- end -}}

{{- define "lance.openfgaClients" -}}
{{- list "catalog" "hooks" | sortAlpha | join "," -}}
{{- end -}}

{{- define "lance.openfgaSubjects" -}}
{{- $v := .Values -}}{{- $p := printf "system:serviceaccount:%s:" .Release.Namespace -}}{{- $sa := printf "%s%s-sa-" $p (include "lance.fullname" .) -}}
{{- $out := list -}}
{{- if $v.auth.enabled -}}
{{- range splitList "," (include "lance.openfgaClients" .) }}{{ $out = append $out (printf "%s%s" $sa .) }}{{ end -}}
{{- end -}}
{{- $out | uniq | sortAlpha | join "," -}}
{{- end -}}

{{- define "lance.fgaEstateRoles" -}}
{{- $out := dict -}}
{{- if .Values.auth.enabled -}}
{{- if .Values.maintenance.enabled }}{{- $_ := set $out (include "lance.saSubject" (list . "maintenance")) (list "reclaimer" "reconciler") -}}{{- end -}}
{{- if .Values.operator.enabled -}}
{{- $name := required "operator.serviceAccount.name names the rask operator's ServiceAccount, which operator.enabled declares the estate role for" .Values.operator.serviceAccount.name -}}
{{- $_ := set $out (printf "kubernetes~system:serviceaccount:%s:%s" (.Values.operator.serviceAccount.namespace | default .Release.Namespace) $name) (list "operator") -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "lance.ownAccounts" -}}
{{- $root := . -}}{{- $out := list -}}
{{- $console := include "lance.saName" (list $root "console") -}}
{{- range (include "lance.serviceAccounts" . | fromJsonArray) }}{{- if ne . $console }}{{- $out = append $out (include "lance.subjectOf" (list $root .)) }}{{- end }}{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "lance.fgaCredential" -}}
{{- $root := index . 0 -}}{{- $part := index . 1 -}}{{- $name := index . 2 -}}
{{- if include "lance.isFgaWriter" (list $root $name) }}
{{- include "lance.fgaToken" (list $part) }}
{{- end }}
{{- end -}}

{{- define "lance.fgaToken" -}}
{{- $aud := include "lance.openfgaAudience" . -}}
{{- if eq (first .) "env" }}
- { name: RASK_FGA_TOKEN_FILE, value: /var/run/secrets/rask/identity/{{ $aud }}/token }
{{- else }}
{{- include "lance.identityTokens" (list (first .) $aud) }}
{{- end }}
{{- end -}}

{{- define "lance.governedFgaPins" -}}
{{- $root := . }}
{{- with $root.Values.auth.fgaStoreId }}
- { name: RASK_FGA_STORE_ID, value: {{ . | quote }} }
{{- end }}
{{- end -}}

{{- define "lance.bootstrapJobDeadlineSeconds" -}}1800{{- end -}}

{{- define "lance.bootstrapJobDeadline" -}}
activeDeadlineSeconds: {{ include "lance.bootstrapJobDeadlineSeconds" . }}
{{- end -}}

{{- define "lance.storeLogins" -}}
{{- $out := dict -}}
{{- range $app, $_ := include "lance.storeReads" . | fromJson }}{{- $_ := set $out $app true }}{{- end -}}
{{- range $consumer, $c := include "lance.databaseConsumers" . | fromJson }}{{- if eq $c.delivery "process" }}{{- $_ := set $out (printf "database-%s" $consumer) true }}{{- end }}{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "lance.objectStoreAudience" -}}
{{- required "objectStore.identity.audience names the audience every lakehouse workload's store token is projected for, which the store trusts as its identity provider's client; no workload holds a store key (ADR 0170)" .Values.objectStore.identity.audience -}}
{{- end -}}

{{- define "lance.secretNamePattern" -}}^[a-z0-9][a-z0-9-]{0,252}${{- end -}}

{{- define "lance.storeReads" -}}
{{- $v := .Values -}}{{- $root := . -}}
{{- $reads := dict -}}
{{- $sa := printf "%s-sa-" (include "lance.fullname" .) -}}
{{- $doors := ne (($v.signing).doors | toString) "off" -}}
{{- $everySigner := list -}}
{{- range (include "lance.signingKeys" (list .) | splitList " " | compact) }}{{- $everySigner = append $everySigner (printf "signing-public-%s" .) }}{{- end -}}
{{- $own := dict -}}
{{- range (include "lance.signers" . | fromJsonArray) }}{{- $_ := set $own .app (concat (get $own .app | default list) (list (printf "signing-key-%s" .key) (printf "signing-public-%s" .key))) }}{{- end -}}
{{- $apps := list
  (dict "app" $v.services.catalog.appId "sa" "catalog" "api" (concat (list "commit-id-key") $everySigner)) -}}
{{- if $v.maintenance.enabled -}}
{{- $apps = append $apps (dict "app" $v.maintenance.appId "sa" "maintenance" "api" (ternary $everySigner list (and $v.auth.enabled $doors $v.maintenance.arrivalEnabled))) -}}
{{- end -}}
{{- range $apps -}}
{{- $api := concat .api (get $own .app | default list) | compact | uniq | sortAlpha -}}
{{- if $api -}}
{{- $_ := set $reads .app (dict "sa" (printf "%s%s" $sa .sa) "api" $api) -}}
{{- end -}}
{{- end -}}
{{- $held := concat (include "lance.esoReads" . | fromJsonArray) (list "nats-root" "nats-route" "nats-server" "nats-callout" "openbao-seeded" "commit-id-key" "object-store-root" "postgres" .Values.postgres.catalog.issuer.secret) -}}
{{- range $reads }}{{- $held = concat $held .api }}{{- end -}}
{{- $lakehouseApps := list $v.services.catalog.appId $v.maintenance.appId -}}
{{- range $consumer, $_ := include "lance.databaseConsumers" . | fromJson }}{{- $lakehouseApps = append $lakehouseApps (printf "database-%s" $consumer) }}{{- end -}}
{{- $external := $v.openbao.externalReaders | default dict -}}
{{- $sessions := include "lance.natsSessions" . | fromJson -}}
{{- range $app, $reader := $external -}}
{{- if not (regexMatch "^[a-z][a-z0-9-]{0,62}$" $app) }}{{- fail (printf "openbao.externalReaders: %q is no app id" $app) }}{{- end -}}
{{- if has $app $lakehouseApps }}{{- fail (printf "openbao.externalReaders: %q is the lakehouse's own app" $app) }}{{- end -}}
{{- $own := printf "%s-" $app -}}
{{- $claims := list -}}
{{- range $held }}{{- if or (hasPrefix $own .) (eq . (printf "nats-user-%s" $app)) }}{{- $claims = append $claims . }}{{- end }}{{- end -}}
{{- range $other, $_ := $external }}{{- if and (ne $other $app) (hasPrefix $own $other) }}{{- $claims = append $claims (printf "%s's names" $other) }}{{- end }}{{- end -}}
{{- range $family := list "nats-user-" "signing-key-" "signing-public-" }}{{- if or (hasPrefix $own $family) (hasPrefix $family $own) }}{{- fail (printf "openbao.externalReaders: %q is a reserved app id: its own names (%s<name>) would cover the store's %s<name> secrets" $app $own $family) }}{{- end }}{{- end -}}
{{- if $claims }}{{- fail (printf "openbao.externalReaders: %q is a reserved app id: its own names would cover %s" $app (join ", " ($claims | uniq))) }}{{- end -}}
{{- if eq (include "lance.storeRole" (list $root $app)) $v.externalSecrets.role }}{{- fail (printf "openbao.externalReaders: %q would log in as %s, the External Secrets Operator's own role (externalSecrets.role)" $app $v.externalSecrets.role) }}{{- end -}}
{{- $account := ($reader).serviceAccount | default "" | toString -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,251}[a-z0-9])?$" $account) }}{{- fail (printf "openbao.externalReaders.%s.serviceAccount names no ServiceAccount" $app) }}{{- end -}}
{{- if has $account (append (include "lance.serviceAccounts" $root | fromJsonArray) "default") }}{{- fail (printf "openbao.externalReaders.%s.serviceAccount: %q is the lakehouse's own ServiceAccount or the namespace's shared default: a reader's role binds an identity of its own" $app $account) }}{{- end -}}
{{- if not ($reader).secrets }}{{- fail (printf "openbao.externalReaders.%s.secrets names no secret: a reader with no read is no reader" $app) }}{{- end -}}
{{- range $reader.secrets }}
{{- if not (regexMatch (include "lance.secretNamePattern" $root) (toString .)) }}{{- fail (printf "openbao.externalReaders.%s.secrets: %q is no secret name (a path or a wildcard would widen the store policy)" $app (toString .)) }}{{- end -}}
{{- if not (or (eq . (printf "nats-user-%s" $app)) (hasPrefix $own .) (hasPrefix "signing-public-" .)) }}{{- fail (printf "openbao.externalReaders.%s.secrets: %q is not the reader's own: a reader holds only nats-user-%s, names of its own (%s<name>) and signing-public-<name>" $app . $app $own) }}{{- end -}}
{{- if and (eq . (printf "nats-user-%s" $app)) (hasKey $sessions $app) }}{{- fail (printf "openbao.externalReaders.%s.secrets: %s is a session user, which presents its ServiceAccount token to the bus and holds no nats-user-%s" $app $app $app) }}{{- end -}}
{{- end -}}
{{- $_ := set $reads $app (dict "sa" $reader.serviceAccount "api" ($reader.secrets | uniq | sortAlpha)) -}}
{{- end -}}
{{- toJson $reads -}}
{{- end -}}

{{- define "lance.esoReads" -}}
{{- $v := .Values -}}
{{- $reads := list -}}
{{- $issuer := $v.postgres.catalog.issuer.secret -}}
{{- if not (regexMatch (include "lance.secretNamePattern" $) (toString $issuer)) }}{{- fail (printf "postgres.catalog.issuer.secret: %q is no secret name (a path or a wildcard would widen ESO's store policy)" (toString $issuer)) }}{{- end -}}
{{- if or $v.openfga.enabled $v.postgres.enabled }}{{- $reads = append $reads "postgres" }}{{- end -}}
{{- if $v.postgres.enabled }}{{- $reads = append $reads $issuer }}{{- end -}}
{{- if $v.objectStore.enabled }}{{- $reads = append $reads "object-store-root" }}{{- end -}}
{{- range $files := include "lance.natsFiles" . | fromJson }}{{- $reads = concat $reads $files }}{{- end -}}
{{- toJson ($reads | uniq | sortAlpha) -}}
{{- end -}}

{{- define "lance.storeRole" -}}
{{- printf "%s-%s" (include "lance.fullname" (index . 0)) (index . 1) -}}
{{- end -}}

{{- define "lance.storePolicy" -}}
{{- $mount := (index . 0).Values.externalSecrets.kvMount -}}
{{- $paths := dict "auth/token/lookup-self" (dict "capabilities" (list "read")) -}}
{{- if index . 2 }}{{- $_ := set $paths "auth/token/renew-self" (dict "capabilities" (list "update")) }}{{- end -}}
{{- range (index . 1) }}{{- $_ := set $paths (printf "%s/data/%s" $mount .) (dict "capabilities" (list "read")) }}{{- end -}}
{{- toJson (dict "path" $paths) -}}
{{- end -}}

{{- define "lance.storeIdentity" -}}
{{- $root := index . 0 -}}{{- $appId := index . 1 -}}{{- $part := index . 2 -}}
{{- if hasKey (include "lance.storeLogins" $root | fromJson) $appId -}}
{{- $ca := include "lance.storeCaConfigMap" $root -}}
{{- if eq $part "mounts" }}
- { name: openbao-identity, mountPath: {{ dir (include "lance.storeTokenFile" $root) }}, readOnly: true }
{{- if $ca }}
- { name: secret-store-ca, mountPath: {{ dir (include "lance.storeCaFile" $root) }}, readOnly: true }
{{- end }}
{{- else }}
- name: openbao-identity
  projected:
    sources:
      - serviceAccountToken: { path: {{ base (include "lance.storeTokenFile" $root) }}, audience: {{ include "lance.storeAudience" $root | quote }}, expirationSeconds: 600 }
{{- if $ca }}
- name: secret-store-ca
  configMap:
    name: {{ $ca | quote }}
    items: [{ key: {{ $root.Values.openbao.ca.key | quote }}, path: {{ base (include "lance.storeCaFile" $root) }} }]
{{- end }}
{{- end }}
{{- end -}}
{{- end -}}

{{- define "lance.storeTokenSeconds" -}}
{{- $name := index . 0 -}}{{- $value := index . 1 | toString -}}
{{- if not (regexMatch "^(0|[1-9][0-9]{0,4})[smh]?$" $value) }}{{- fail (printf "openbao.identity.%s is %q: write it as <n>s, <n>m or <n>h, a number of five digits at most with no leading zero, the forms this chart reads as the store does and can hold to the hour a store token lives at most" $name $value) }}{{- end -}}
{{- $seconds := mul (regexFind "^[0-9]+" $value | int) (get (dict "s" 1 "m" 60 "h" 3600) (regexFind "[smh]$" $value | default "s")) -}}
{{- if lt $seconds 1 }}{{- fail (printf "openbao.identity.%s is %q: a role with no lifetime of its own issues tokens at the store's default, which is weeks" $name $value) }}{{- end -}}
{{- if lt $seconds 60 }}{{- fail (printf "openbao.identity.%s is %q: a store token lives at least a minute, the least that leaves a service's loop a pass to log in again before the token is used up, and a service refuses a login with a shorter lease" $name $value) }}{{- end -}}
{{- if gt $seconds 3600 }}{{- fail (printf "openbao.identity.%s is %q: a store token lives at most an hour (ADR 0169), and a service refuses a login with a longer lease" $name $value) }}{{- end -}}
{{- $seconds -}}
{{- end -}}

{{- define "lance.storeTokenFile" -}}/var/run/secrets/rask/openbao/token{{- end -}}

{{- define "lance.storeCaFile" -}}/etc/rask/secret-store-ca/ca.crt{{- end -}}

{{- define "lance.storeCaConfigMap" -}}
{{- $ca := .Values.openbao.ca | default dict -}}
{{- if $ca.configMap -}}
{{- if .Values.openbao.enabled }}{{- fail "openbao.ca names the CA of the platform's secret store, and openbao.enabled reads the development store, which serves plain HTTP inside the namespace: unset one of them" }}{{- end -}}
{{- if not $ca.key }}{{- fail "openbao.ca.key names the key of the ConfigMap openbao.ca.configMap that holds the CA certificate" }}{{- end -}}
{{- $ca.configMap -}}
{{- end -}}
{{- end -}}

{{- define "lance.secretStoreEnv" -}}
{{- $root := index . 0 -}}{{- $appId := index . 1 -}}
{{- if hasKey (include "lance.storeLogins" $root | fromJson) $appId -}}
- { name: RASK_SECRET_STORE_ADDR, value: {{ include "lance.vaultAddr" $root | quote }} }
- { name: RASK_SECRET_STORE_ROLE, value: {{ include "lance.storeRole" (list $root $appId) | quote }} }
- { name: RASK_SECRET_STORE_AUTH_MOUNT, value: {{ $root.Values.externalSecrets.kubernetesAuthPath | quote }} }
- { name: RASK_SECRET_STORE_KV_MOUNT, value: {{ $root.Values.externalSecrets.kvMount | quote }} }
- { name: RASK_SECRET_STORE_TOKEN_FILE, value: {{ include "lance.storeTokenFile" $root }} }
{{- if include "lance.storeCaConfigMap" $root }}
- { name: RASK_SECRET_STORE_CA_FILE, value: {{ include "lance.storeCaFile" $root }} }
{{- end }}
{{- end -}}
{{- end -}}

{{- define "lance.storeAudience" -}}
{{- required "openbao.identity.audience names the audience each pod's store token is projected for; a role bound to none admits any token its ServiceAccount holds" .Values.openbao.identity.audience -}}
{{- end -}}

{{- define "lance.secretScopes" -}}
{{- keys (include "lance.storeReads" . | fromJson) | sortAlpha | join "," -}}
{{- end -}}

{{- define "lance.secretReaderComponents" -}}
{{- $components := list -}}
{{- range (splitList "," (include "lance.secretScopes" .) | compact) -}}
{{- if eq . $.Values.services.catalog.appId }}{{- $components = concat $components (include "lance.catalogComponents" $ | fromJsonArray) }}
{{- else if and $.Values.maintenance.enabled (eq . $.Values.maintenance.appId) }}{{- $components = append $components "maintenance-worker" }}
{{- else }}{{- $components = append $components . }}{{- end -}}
{{- end -}}
{{- range $consumer, $c := include "lance.databaseConsumers" . | fromJson }}{{- if eq $c.delivery "process" }}{{- $components = append $components $c.sa }}{{- end }}{{- end -}}
{{- $components | uniq | sortAlpha | join "," -}}
{{- end -}}

{{- define "lance.allocatorEnv" -}}
{{- $root := index . 0 -}}
- { name: MALLOC_ARENA_MAX, value: {{ $root.Values.allocator.arenaMax | quote }} }
- { name: ARROW_DEFAULT_MEMORY_POOL, value: {{ $root.Values.allocator.arrowMemoryPool | quote }} }
- { name: MALLOC_MMAP_THRESHOLD_, value: {{ $root.Values.allocator.returnBytes | int64 | quote }} }
- { name: MALLOC_TRIM_THRESHOLD_, value: {{ $root.Values.allocator.returnBytes | int64 | quote }} }
{{- end -}}

{{- define "lance.logLevelEnv" -}}
{{- $root := index . 0 -}}
- { name: RASK_LOG_LEVEL, value: {{ required "observability.logLevel is unset: upgrade with --reset-then-reuse-values, not --reuse-values" $root.Values.observability.logLevel | quote }} }
{{- end -}}

{{- define "lance.fileAuditEnv" -}}
{{- $root := index . 0 -}}
{{- with $root.Values.observability.lanceLog }}
- { name: LANCE_LOG, value: {{ . | quote }} }
{{- end -}}
{{- end -}}

{{- define "lance.signers" -}}
{{- $v := .Values -}}{{- $s := list (dict "id" (include "lance.saSubject" (list . "catalog")) "key" (printf "%s-sa-catalog" (include "lance.fullname" .)) "app" $v.services.catalog.appId "role" "catalog") -}}
{{- if $v.maintenance.enabled }}{{- $s = append $s (dict "id" (include "lance.saSubject" (list . "maintenance")) "key" (printf "%s-sa-maintenance" (include "lance.fullname" .)) "app" $v.maintenance.appId "role" "maintenance") }}{{- end -}}
{{- toJson $s -}}
{{- end -}}

{{- define "lance.signingIdentities" -}}
{{- $ids := list -}}
{{- range (include "lance.signers" . | fromJsonArray) }}{{- $ids = append $ids .id }}{{- end -}}
{{- join " " ($ids | uniq | sortAlpha) -}}
{{- end -}}

{{- define "lance.signingKeys" -}}
{{- $keys := list -}}
{{- range (include "lance.signers" (first .) | fromJsonArray) }}
{{- if or (eq (len $) 1) (eq .app (index $ 1)) }}
{{- if not (regexMatch "^[a-z0-9][a-z0-9-]*$" .key) }}{{- fail (printf "signing key name %q must match ^[a-z0-9][a-z0-9-]*$: it becomes a shell word and an OpenBao path" .key) }}{{- end }}
{{- $keys = append $keys .key }}
{{- end }}
{{- end -}}
{{- join " " ($keys | uniq | sortAlpha) -}}
{{- end -}}

{{- define "lance.delegatorIdentities" -}}{{- include "lance.saSubject" (list . "catalog") -}}{{- end -}}

{{- define "lance.signingIdentitiesForApp" -}}
{{- $app := index . 1 -}}{{- $mine := list -}}
{{- range (include "lance.signers" (index . 0) | fromJsonArray) }}{{- if eq .app $app }}{{- $mine = append $mine .id }}{{- end }}{{- end -}}
{{- join " " ($mine | uniq | sortAlpha) -}}
{{- end -}}

{{- define "lance.signingEnv" -}}
{{- range (include "lance.signingIdentitiesForApp" . | splitList " " | compact) }}- { name: RASK_SIGNING_IDENTITY, value: {{ . | quote }} }{{- end }}
{{- end -}}

{{- define "lance.controlSignerRoles" -}}
{{- $m := dict "catalog" (list) "maintenance" (list) -}}
{{- range (include "lance.signers" . | fromJsonArray) }}{{- if .role }}{{- $_ := set $m .role (append (get $m .role) .id | uniq | sortAlpha) }}{{- end }}{{- end -}}
{{- toJson $m -}}
{{- end -}}

{{- define "lance.doorEnv" -}}
{{- $r := index . 0 -}}{{- $mode := ($r.Values.signing).doors -}}
{{- if not (has $mode (list "off" "observe" "enforce")) }}{{- fail (printf "signing.doors is %v, not the string off, observe or enforce" $mode) }}{{- end }}
{{- if $r.Values.auth.enabled }}
{{- $signers := include "lance.signingIdentities" $r | splitList " " | compact }}
{{- if and (ne $mode "off") (not $signers) }}{{- fail (printf "signing.doors=%s but no identity signs: the doors would verify nothing" $mode) }}{{- end }}
{{- if gt (len .) 2 }}{{- $roles := include "lance.controlSignerRoles" $r | fromJson }}{{- $signers = list }}{{- range (index . 2) }}{{- $signers = concat $signers (get $roles .) }}{{- end }}{{- $signers = $signers | uniq | sortAlpha }}{{- end }}
- { name: RASK_SIGNATURE_DOORS, value: {{ $mode | quote }} }
- { name: RASK_EVENT_SIGNERS, value: {{ $signers | toJson | quote }} }
- { name: RASK_EVENT_DELEGATORS, value: {{ include "lance.delegatorIdentities" $r | splitList " " | compact | toJson | quote }} }
{{- end }}
{{- if index . 1 }}
- { name: RASK_CONTROL_SIGNER_ROLES, value: {{ include "lance.controlSignerRoles" $r | quote }} }
{{- end }}
{{- end -}}

{{- define "lance.signingShapes" -}}
B32=ABCDEFGHIJKLMNOPQRSTUVWXYZ234567
nkey_shaped() { case "$1" in "$2"*) ;; *) return 1 ;; esac; case "$1" in *[!$B32]*) return 1 ;; esac; [ "${#1}" -eq "$3" ]; }
seed_shaped() { nkey_shaped "$1" SU 58; }
pub_shaped() { nkey_shaped "$1" U 56; }
keys_shaped() { case "$1" in *,) return 1 ;; *,*) pub_shaped "${1%%,*}" && pub_shaped "${1#*,}" ;; *) pub_shaped "$1" ;; esac; }
{{- end -}}

{{- define "lance.platformBuckets" -}}
{{- $buckets := .Values.objectStore.buckets | default list -}}
{{- join "," (compact $buckets | uniq) -}}
{{- end -}}

{{- define "lance.maintenancePlatformBuckets" -}}
{{- $buckets := splitList "," (include "lance.platformBuckets" .) -}}
{{- range ((.Values.catalog).multibase).dataBases | default list -}}
{{- $buckets = append $buckets (first (splitList "/" (trimPrefix "s3://" .))) -}}
{{- end -}}
{{- join "," (compact $buckets | uniq) -}}
{{- end -}}

{{- define "lance.externalBlobBases" -}}
{{ .Values.vending.externalBlobBases | default dict | toJson }}
{{- end }}

{{- define "rask.catalogPublicPrefix" -}}/api/catalog{{- end -}}

{{- define "rask.lineageDatasetNamespace" -}}
{{- $host := first .Values.route.hostnames | default (printf "%s-catalog.%s" (include "lance.fullname" .) .Release.Namespace) -}}
{{- printf "lance-namespace://%s%s" $host (include "rask.catalogPublicPrefix" .) -}}
{{- end -}}

{{- define "rask.apiRoutes" -}}
{{- $root := . -}}
{{- $rows := list -}}
{{- $docs := ternary (list "/docs" "/redoc" "/openapi.json") (list) .Values.docs.enabled -}}
{{- $rows = append $rows (dict "prefix" (include "rask.catalogPublicPrefix" $root) "component" "catalog" "service" (printf "%s-catalog" (include "lance.fullname" $root)) "port" .Values.services.catalog.port "paths" (concat (list "/v1" "/management/v1") $docs)) -}}
{{- toJson $rows -}}
{{- end -}}

{{- define "lance.databaseConnections" -}}
{{- $v := .Values -}}
{{- $held := dict -}}
{{- range $component := include "lance.catalogComponents" . | fromJsonArray -}}
{{- $pods := (include "lance.replicaBounds" (list $ $component) | fromJson).max | int -}}
{{- $_ := set $held $component (mul (add $pods (div (add $pods 3) 4)) (add (include "lance.databasePool" (list $ $component) | int) 1)) -}}
{{- end -}}
{{- $_ := set $held "catalog" (add $held.catalog 9 1) -}}
{{- if $v.maintenance.enabled -}}
{{- $_ := set $held "maintenance" (mul (add ($v.maintenance.worker.replicas | int) 1) (add ($v.postgres.catalog.pool.maintenanceSize | int) 1)) -}}
{{- end -}}
{{- if $v.openfga.enabled -}}
{{- $fga := $v.openfga.replicaCount | int -}}
{{- $_ := set $held "openfga" (add (mul (add $fga (div (add $fga 3) 4)) ($v.openfga.datastore.maxOpenConns | int)) 1) -}}
{{- end -}}
{{- $total := 0 -}}
{{- range $held }}{{ $total = add $total . }}{{ end -}}
{{- $allowed := sub ($v.postgres.maxConnections | int) ($v.postgres.reservedConnections | int) -}}
{{- if gt $total $allowed -}}
{{- fail (printf "the database connections these values can hold at once (%d: %s) exceed postgres.maxConnections less postgres.reservedConnections (%d): lower a maxReplicas under autoscaling, postgres.catalog.pool.size, postgres.catalog.pool.rowsSize or openfga.datastore.maxOpenConns, or declare the larger server postgres.maxConnections names" $total (toJson $held) $allowed) -}}
{{- end -}}
{{- $total -}}
{{- end -}}
