# chart/templates/nats-permissions.yaml

## `name: {{ include "lance.fullname" . }}-nats-permissions`

What the bus's signer needs to admit the lakehouse's pods, in the key `permissions.json`:

- `audience`: the audience of the token a pod presents (`nats.auth.audience`).
- `sessionSeconds`: the longest a session lives (`nats.auth.sessionSeconds`).
- `users`: each user of `nats.auth.users` that has a ServiceAccount, with that account and the subjects it may publish and
  subscribe to.

The signer must admit a token only under the user whose `serviceAccount` it belongs to. It signs the session with a key
scoped to that user's subjects, so the bus itself enforces them. In development the NATS fixture's signer reads this
ConfigMap. In production the platform's signer does, and `nats.auth.provisioned` confirms it.
