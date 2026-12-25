# deploy/fixtures/observability/chart/templates/collector.yaml

Why the observability fixture's `templates/collector.yaml` is written as it is. Each section is headed by the template
line it explains.

## `{{- $c := .Values.collector }}`

This Collector stands in for the platform's OTLP gateway in development (ADR 0215). rask's own chart renders none: the
catalog and the maintenance worker export OTLP/HTTP straight to `observability.export.endpoint`, here
`http://otel-collector.observability:4318`, with their pod's ServiceAccount token for `observability.identity.audience`
(`rask-otlp`) as a bearer. This one:

- takes an export on OTLP/HTTP only with such a token (the `oidc` extension);
- sends the `lance.audit` instrumentation scope to a GreptimeDB table of its own (`store.auditTable`, `lance_audit`) and
  every other signal to the shared tables;
- reads every pod's stdout with the `file_log` receiver, and drops from rask's pods only the lines their SDK also exported;
- scrapes OpenFGA's metrics port, found through Kubernetes service discovery;
- takes OpenFGA's traces on an OTLP/gRPC receiver without authentication (`otlp/platform`, port 4317).

A platform's gateway must do the first two; how it ships logs and scrapes is its own choice. It is a Deployment with one
pod rather than a DaemonSet: `file_log` reads the node it lands on, which is right on a single development node.

## `apiVersion: rbac.authorization.k8s.io/v1`

`k8sattributes` reads pods, namespaces, replica sets and nodes to enrich a record, and the prometheus receiver lists pods
to find what to scrape. Both work across the cluster and only read. `nodes/proxy` is left out: nothing here reads the
kubelet, and that right hands its holder the kubelet's API through the API server, which includes running a command in
every pod on the node.

## `- name: cluster-keys`

The `oidc` extension checks a token's signature against the issuer's keys. It reads them from a file rather than by
discovery, because the cluster's issuer (`https://kubernetes.default.svc.cluster.local`) serves its keys from the API
server, behind the cluster's own CA and authentication. This init container fetches `/openid/v1/jwks` with the Collector's
own ServiceAccount token. Every ServiceAccount may read it by default (the `system:service-account-issuer-discovery`
binding), so the fixture grants nothing for it.

The keys are read once, when the pod starts. After a rotation of the cluster's signing key the Collector refuses tokens
until it is restarted: `kubectl -n observability rollout restart deploy/otel-collector`.

## `oidc:`

`issuer_url` must equal the token's `iss` and `audience` its `aud`, so a ServiceAccount token made for the API server, or
for any other audience, is refused. An export proves which pod sent it; where it comes from on the network proves nothing.

## `otlp/platform:`

OpenFGA has no token of this audience to present, so its traces arrive here without authentication. The receiver feeds
only the `traces` pipeline, so nothing unauthenticated can write a log line, let alone an audit record.

## `exclude:`

The Collector does not read its own log. An export error it logs would go out through the same failing path and be logged
again. Nor does it read the store's: GreptimeDB logs what each write made it do, so its own log would be most of what it
keeps (19,811 of about 24,000 container lines in a quarter of an hour on the development estate).

## `- type: regex_parser`

A container's line arrives with no severity, so nobody could ask for the errors. The expression finds the level where each
program of the estate writes it: a JSON field, `level=`, a bracket or a word after the date, or the word that opens a
Postgres line. A line that names none keeps no severity (`on_error: send_quiet`). The level is removed as a field once it
is the record's severity.

## `filter/drop_app_file_logs:`

rask's pods export their logs over OTLP already, with the trace each belongs to, so the copy read from the file is dropped.

The pod's label alone cannot tell the two copies apart, because `k8sattributes` stamps `lance.dev/logs=otlp` on both. A
filter on the label drops the original with its copy: every application log is lost while each pipeline reports healthy.
`log.file.path` tells them apart, since `file_log` sets it and an OTLP record never carries it. The third condition drops only
lines that open with a date, the services' own format, or with `{"time":`, the operator's, so uvicorn's lines and a
crash's output, which have no OTLP copy, are kept.

## `filter/audit_only:`

`lance.audit` is the governance trail, not telemetry. In the shared `opentelemetry_logs` table it would be deleted after 14
days with everything else, so it has a table of its own. `filter/audit_only` and `filter/drop_audit` are each other's
opposite, so a record lands in exactly one of the two tables. A filter processor drops what its conditions match, which is
why the audit pipeline's condition is the negation.

Any ServiceAccount of the cluster can ask for a token of this audience, so the audience alone admits telemetry but no
audit record. `attributes/sender` stamps each record with the subject the `oidc` extension verified, and the second
condition drops an audit record whose sender is absent or outside `collector.identity.auditSubjects`, the lakehouse's own
ServiceAccounts. The filter runs with `error_mode: propagate`, so a condition that cannot be evaluated refuses the batch;
`ignore` would keep the record.

The filter reads the record's instrumentation scope and never its text. The SDK names the scope after the Python logger
that made the record, so `lance.audit` selects exactly that logger's records. `make lint` keeps every other writer off that
logger.

## `otlphttp/traces:`

Traces need GreptimeDB's trace header (`x-greptime-pipeline-name`), and metrics and logs must not carry it, so each
destination has an exporter of its own.

Every exporter queues and retries, because `batch` holds its records in memory and loses them when the process dies. The
queue is on disk (`storage: file_storage`), so it also survives a restart of the Collector. The extension's id must appear
in `service.extensions`: a queue that names an extension nobody registered passes `otelcol validate` and then stops the
Collector at start with `no storage client extension found`.

The queue shares its volume with `file_log`'s read offsets, so `queue_size` and the volume's `sizeLimit` bound it; without a
bound a store outage would fill the node. `max_elapsed_time` ends a retry after five minutes, and the queue carries the data
from there.

## `otlphttp/audit:`

`x-greptime-log-table-name` names the table GreptimeDB writes these records to. Everything else is as in the shared
exporter.

## `traces:`

There is no filter here. The kubelet's probe requests are the noise worth dropping, and rask's services leave them out
themselves (`_trace_every_request` in `lakehouse.service_app.factory`).

## `logs/audit:`

Only the receiver that checks tokens feeds this pipeline. A line from `file_log` is container output, and anyone on the
network can reach `otlp/platform`, so taking either would let anything that can print or connect forge an audit record.

## `checksum/config: {{ include "observability.collectorConfig" . | sha256sum }}`

The Collector restarts when its own configuration changes, and on nothing else.

## `livenessProbe: { httpGet: { path: /, port: 13133 }, initialDelaySeconds: 30, periodSeconds: 30, failureThreshold: 3 }`

A pod that is not Ready only loses its traffic, and every signal of the estate goes through this one pod, so a hung
Collector has to be restarted. Both probes ask the same endpoint. Liveness is the slower of the two, about two minutes,
because a liveness probe that fires before readiness turns a slow start into a crash loop.

## `- { name: varlogpods, mountPath: /var/log/pods, readOnly: true }`

`file_log` reads the node's container logs. On a node that runs Docker, `/var/log/pods` holds links into
`/var/lib/docker/containers`, so both are mounted.

## `- { name: offsets, emptyDir: { sizeLimit: 2Gi } }`

The `file_storage` extension's directory: `file_log`'s read offsets and the exporters' queues, writable through `fsGroup`
65534.
