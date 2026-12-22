# 0220. Pod-to-pod transport encryption is the platform's; rask serves no TLS between its own pods (2026-11-18)

**Status:** accepted.

## Context

Between the release's own pods, a caller presents its projected ServiceAccount token over `http://`, and whoever can observe the
pod network can read it. Two answers meet the four facts: rask serves TLS on its own Services with certificates from the platform's
issuer, or encryption between pods is the platform's, as its network is.

## Decision

**Encryption of traffic between pods is the platform's**: the CNI's transparent encryption or a service mesh with mTLS. rask renders
no certificate for its own Services, and its first-party clients dial `http://` Service names.

What rask holds on that hop itself:

- **The token is bound to its audience and short-lived.** Read off the wire, it is useless at any other service, and at its own for
  at most ten minutes.
- **The callee authenticates every request itself.** Position on the network admits nothing.
- **Under `networkPolicy.enabled`, ingress is denied by default.**
- **Every hop that leaves the release is encrypted**, and a plaintext one is refused at render on a real deployment: the platform's
  OpenFGA, the object store, the telemetry gateway, the secret store, the bus, and Postgres at `verify-full`.

## Consequences

- No certificate rotation is rask's.
- A deployment whose platform encrypts nothing between pods accepts that a party able to read the pod network can replay a
  first-party token against its one audience for its remaining life. `docs/architecture/deployment.md` states the prerequisite.
- A deployment that must run with neither CNI encryption nor a mesh reopens this record.
