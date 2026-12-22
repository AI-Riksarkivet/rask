# chart/templates/object-store-identities.yaml

## `kind: ConfigMap`

The store policy of each workload (ADR 0170). A workload holds no store key: it exchanges its ServiceAccount token at the
store's STS, and the store grants the policy named after the token's subject. The ConfigMap renders in every mode. For a
platform's S3, its operator creates the policies from it.

For the development store, the hook in `object-store-provisioning.yaml` writes the same documents from the same helper. It
does not mount this ConfigMap, because a pre-upgrade hook would read the previous revision's.

## `{{- range $component := include "lance.objectStoreIdentities" . | fromJsonArray }}`

The catalog, and maintenance while `maintenance.enabled`. A workload with no policy here is refused every token exchange
and does not start.

## `{{ include "lance.saName" (list $ $component) }}.json: |`

The key is the ServiceAccount's name. The store must know the policy by the token's full subject,
`system:serviceaccount:<namespace>:<release>-sa-<component>`, which a ConfigMap key cannot hold because of its colons.
