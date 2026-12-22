# 0207. The lakehouse runs no Dapr, and each pod asks the bus for a session with its own token (2026-11-15)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md): a timer's window is claimed
on the catalog's database. The per-app permission table of
[ADR 0086](0086-nats-authenticates-every-client-one-user-per-app-xc-078.md) stands; its stored credential does not.

## Context

A sidecar gave the lakehouse three things: a bus client, secret reads and fixed timers. Each cost more than it gave.

- After a bus outage of about two minutes its subscriptions closed for good, and it could not change a consumer it held or send an
  in-progress acknowledgement.
- Its timers fired on every replica.
- A production platform had to run its control plane.
- The credentials behind it, a bus seed and a shared app token, never expired.

## Decision

1. **No lakehouse pod runs a sidecar**, the chart renders no `dapr.io` object, and no lakehouse package imports `dapr`. The
   `rask-dapr` skill says where each need is met instead.
2. **The bus is each process's own connection** (`lakehouse.events.bus`). Each event goes out under its own message id inside a
   CloudEvent the lakehouse builds. Deliveries are pulled from durable consumers the chart's stream Job declares. Each catalog
   replica follows the control topic by reading the stream by sequence, with no consumer on the bus.
3. **A pod holds no bus credential.** Each connection presents the pod's projected ServiceAccount token under its bus user's name,
   over a TLS handshake that comes first. The bus's signer, a NATS auth callout, checks the token with a TokenReview and grants a
   session of at most `nats.auth.sessionSeconds` (300). The server enforces that user's row of `nats.auth.users`, whatever the
   signer writes. The bus, its TLS and its signer are the platform's.
4. **Each service logs in to the secret store itself**, as its own role, with its own projected token.
5. **A fixed timer is a loop of its own service that claims each window**, so it runs once a window whatever the replica count. A
   time per object is a NATS message schedule. A new time-shaped need is one of the two.

## Consequences

- A reload of the bus's configuration ends every session. Each service opens another, and a maintenance worker starts again.
- A `tls://` bus must serve the TLS handshake first. nats-py encrypts only when the server's unencrypted greeting asks for it, so
  a server that leaves the request out would be sent the pod's token in the clear.
- Whether a platform's signer can answer the server's re-check of an open connection after a reload is not tried.
