# deploy/fixtures/observability/chart/templates/dashboards.yaml

Rationale for the observability fixture's `templates/dashboards.yaml`, kept beside the fixture rather than in its
templates. Each section is headed by the template line it explains.

## `apiVersion: v1`

Perses dashboards-as-code. Provisioned by mounting this ConfigMap into a folder listed in
perses.config.provisioning.folders (see values.yaml); Perses loads the Project + Dashboards
on startup and reconciles them every provisioning interval. Queries target the default
`greptimedb` Prometheus datasource.

ONE project ("rask"), seven dashboards — the estate is one platform under one release, so one
project holds them all:
  fleet-red    — rask's fleet RED view (OTLP http.server metrics from `opentelemetry-instrument`)
  service-flow — per-service activity, the events the catalog owes the bus, and the events that did not reach it
  processes    — what each service's process uses, the dependencies that do not answer it, and the telemetry it lost
  commits      — the catalog's commits, its conflicts, the wait for a table's turn, and the database's time
  maintenance  — the worker's passes: the tasks it ended, the refusals, and what it RECLAIMED
  storage      — the object store under the lakehouse, as Lance in each service meets it
  messaging    — publishes, deliveries and each fixed timer's turns

Gated on observability.enabled ALONE, matching Chart.yaml's `condition: observability.enabled`
on the perses dependency — so the dashboards exist exactly when Perses does.

NB: Perses `seriesNameFormat` uses {{`{{label}}`}} syntax — escaped here so Helm emits the
literal braces instead of evaluating them as template actions.
