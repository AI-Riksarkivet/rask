# chart/templates/catalog-declaration.yaml

Rationale for `chart/templates/catalog-declaration.yaml`. It lives here because Helm stores the chart's templates in
every release revision, under a 1 MiB ceiling. Each section is headed by the template line it explains.

## `kind: ConfigMap`

What git declares of the estate itself (XC-011, ADR 0235 §3): its administrators and the roles the release's services
hold on the estate root, as one JSON document the catalog mounts at `/etc/rask/declaration/declaration.json`
(`LANCE_DECLARATION_FILE`) and converges the estate's own grants onto on its `catalog.declarationConverge` tick
(`services/catalog/src/catalog/api/declaration_converge.py`). The estate's tenants (projects, warehouses, roles and
their grants) are not here: they are lakehouse resources the rask operator reconciles at the catalog's doors.

A ConfigMap and not an env value, because a mounted volume is refreshed in place by the kubelet, so a changed
declaration reaches the running catalog within about a minute and rolls no pod: the tick reads the file each time it
runs. The catalog converges these grants itself because no other identity may grant the estate's first administrator
and the operator its own role: it is already the authorization store's only client, so converging adds no workload, no
ServiceAccount and no role.

It carries no secret: principals and rung names only.

## `declaration.json: {{ include "lance.declaration" . | quote }}`

`lance.declaration` (`_helpers.tpl`) renders the two lists the catalog's `Declaration` model reads: `admins`, which is
`auth.bootstrapAdmin` when it names one and empty otherwise, and `roles`, each machine role `lance.fgaEstateRoles`
gives a release's own account (the operator's `operator` among them where `operator.enabled` names its
ServiceAccount).
