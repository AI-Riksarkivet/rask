# chart/templates/bootstrap-inputs.yaml

## `apiVersion: v1`

Argo CD leaves its hooks out of the state it compares, and every bootstrap Job but OpenFGA's migration is a hook there. A
value that changed
only a Job, such as a store policy, would therefore leave the Application Synced and the Job would not run. This
ConfigMap holds a digest of each bootstrap template's Jobs, so such a change shows as a difference and the sync runs the
hooks again. Under Helm nothing reads it.

A new template that renders an Argo CD hook must be added to the list.
