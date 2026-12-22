# chart/templates/catalog-declaration.yaml

## `kind: ConfigMap`

The estate's administrators and the roles its services hold on the estate itself. The catalog mounts the document at
`/etc/rask/declaration/declaration.json` and makes its own grants match it every
`catalog.declarationConverge.periodSeconds`. Projects, warehouses, roles and their grants are declared as lakehouse
resources, which the rask operator applies (ADR 0235).

It is a mounted file because the kubelet refreshes one in place, so a changed declaration takes effect within about a
minute and no pod restarts.

## `declaration.json: {{ include "lance.declaration" . | quote }}`

`admins` is `auth.bootstrapAdmin`, or empty when that names nobody. `roles` is what `lance.fgaEstateRoles` gives the
release's own accounts, the operator's `operator` role among them when `operator.enabled` is set.
