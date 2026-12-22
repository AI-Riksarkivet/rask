# chart/templates/nats-provisioned.yaml

## `{{- if and (not (include "lance.natsMints" .)) (not .Values.nats.auth.provisioned) }}`

This renders no object. Against the platform's secret store the chart issues no bus user, so the render stops until the
operator sets `nats.auth.provisioned`. The message lists what must be in place first.
