# chart/templates/ha.yaml

## `{{- if .Values.podDisruptionBudget.enabled }}`

Disruption budgets for the catalog, its rows pods, the maintenance worker, the console and the chart's own OpenFGA. All
but the last render only above one replica: `minAvailable: 1` over a single pod blocks every voluntary drain, so draining its node
hangs. OpenFGA's has no such check, so give it more than one replica before turning budgets on.

## `{{- range $name := include "lance.catalogComponents" . | fromJsonArray }}`

The replica count is the lowest the Deployment may run at: its `minReplicas` under `autoscaling` while autoscaling is on,
otherwise its `replicas` under `services` (`lance.replicaBounds`).

## `behavior:`

How long the load must stay low before a replica is removed. A shorter window lets the replica count follow each burst up
and back down.
