# chart/templates/ha.yaml

## `{{- if .Values.podDisruptionBudget.enabled }}`

Disruption budgets for the catalog, the maintenance worker, the console and the chart's own OpenFGA. The first three
render only above one replica: `minAvailable: 1` over a single pod blocks every voluntary drain, so draining its node
hangs. OpenFGA's has no such check, so give it more than one replica before turning budgets on.

## `{{- range $name := list "catalog" }}`

The services are named here, so a key under `.Values.services` for a service the chart does not run renders no budget.
The replica count is the lowest the service may run at: `autoscaling.minReplicas` while autoscaling is on, otherwise its
own `replicas` (`lance.replicaBounds`).

## `behavior:`

How long the load must stay low before a replica is removed. A shorter window lets the replica count follow each burst up
and back down.
