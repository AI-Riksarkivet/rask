# chart/templates/openfga-model.yaml

## `apiVersion: batch/v1`

Writes the authorization model into OpenFGA. The model is read from the catalog's image, so the store gets the one the
services were built with.

Each service looks its image's model up when it starts, so an upgrade writes the model before the new pods start, and an
install writes it right after OpenFGA is up. Under Argo CD the Job is a `Sync` hook. Argo CD would map `pre-upgrade` to
`PreSync`, where a first sync would wait for ever for the ServiceAccount and the OpenFGA that only `Sync` applies.

## `command: ["python", "-m", "lakehouse.governed.auth.write_model"]`

An OpenFGA model is immutable, and each write adds one. The module writes only a model the store has never held, so the
store does not grow with each upgrade.
