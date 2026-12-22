# chart/templates/signing-provisioned.yaml

## `{{- if and (not .Values.openbao.enabled) (not (.Values.signing).provisioned) }}`

This renders no object. The chart creates no keys in the platform's secret store, and a service without its signing key
never becomes Ready, so the render stops until the operator sets `signing.provisioned`.
