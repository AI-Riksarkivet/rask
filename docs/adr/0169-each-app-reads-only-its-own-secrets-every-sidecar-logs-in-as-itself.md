# 0169. Each app reads only its own secrets, and logs in to the store as its own ServiceAccount (2026-10-18)

**Status:** accepted, amended by [ADR 0207](0207-the-lakehouse-runs-no-dapr-and-each-pod-asks-the-bus-for-a-session.md)
(no sidecar reads or delivers a secret).

## Context

A store that sees one token from every app cannot tell them apart, so every app reads every secret. A static token per app
is scoped but not short-lived, and it is held because a Secret was delivered.

## Decision

1. **One secret per reader set.** Each value is its own secret, read by exactly its readers. Two readers of one value read
   one secret, never a copy, so a rotation writes one place. `docs/architecture/deployment.md` lists them.
2. **A service reads under its own login.** Its pod projects a ServiceAccount token for `rask-openbao`, and the service
   presents it at the store's Kubernetes auth method as the role `<release>-<app id>`, bound to that ServiceAccount and
   audience. The role holds one policy naming exactly what the app reads. No store token exists to deliver, mount or
   rotate (`lakehouse.governed.secrets`).
3. **A login is short-lived and replaced, never renewed.** A service logs in before it serves, fails its start closed when
   the store never admits it, and logs in again at half its lease. A lease lives a minute to an hour; the render and the
   service both refuse one outside that range.
4. **A refused secret is the store's answer, and the store says whether a token is dead.** The store answers 403 both to a
   token it dropped and to a secret the policy does not name, so a reader never logs in on a refusal. The loop that keeps
   the login asks the store about its own token (`auth/token/lookup-self`) and logs in again when the token is refused,
   backing off while the store refuses each new one.
5. **One table decides every read.** `lance.storeReads` (`chart/templates/_helpers.tpl`) lists what each app reads, and
   the token volumes, roles and policies are views of it. They render in every mode; the development seed applies them,
   and a platform store's operator creates them. ESO's role reads exactly the secrets the chart's ExternalSecrets name.
6. **No published token reads the development store.** It starts uninitialized from a config file. The seed initializes
   and unseals it, mints an administrator token under an id generated in-cluster and mounted into the seed alone, and
   revokes the init token.
7. **A secret is read again while the process runs**, each holder on a period of its own of at most five minutes. A value
   read once at boot would make every rotation an outage until the pods restart (the part of the deleted ADR 0166 that
   still binds).

## Consequences

- A missing role, a sealed store or a store that is down fails a service's start closed. A running service keeps its token
  for nine tenths of its lease.
- ESO is one identity for every pod it writes a Secret for.
- The development store speaks plain HTTP inside the cluster. Production refuses anything but https, and names a private
  CA once (`openbao.ca.configMap`) for every reader.
