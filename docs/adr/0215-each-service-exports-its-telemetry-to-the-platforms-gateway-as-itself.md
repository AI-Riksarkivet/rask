# 0215. Each service exports its telemetry to the platform's gateway as itself; the product chart renders no Collector (2026-11-16)

**Status:** accepted. It carries [ADR 0153](0153-the-app-chart-is-the-product.md) into telemetry and amends
[ADR 0116](0116-the-otel-collector-is-the-only-log-shipper-r13-2026-07-27.md): the Collector that ships every log is the platform's.

## Context

The telemetry pipeline is a platform service. A Collector in the product's release needs host-path mounts for the logs of the node
it lands on, and it queues the audit trail on a volume a reschedule loses. It also needs a shared secret for the store.

## Decision

1. **The product chart renders no Collector.**
2. **Each lakehouse service exports OTLP/HTTP to `observability.export.endpoint`**, the platform's gateway. Its governance trail is
   the `lance.audit` instrumentation scope, which is what a gateway routes it by.
3. **Every export presents the pod's projected ServiceAccount token** for `observability.identity.audience`, read from file on each
   request through the OTel SDK's own credential entry point (`lakehouse.governed.otlp_identity`). No telemetry secret exists.
4. **The audience admits telemetry; the audit trail is admitted by subject.** Any ServiceAccount of the cluster can ask for a token
   of the audience, so a gateway keeps a `lance.audit` record only when the token's subject is one of the lakehouse's own accounts.
5. **Development's gateway is the observability fixture's Collector**, which does the same. Its unauthenticated receiver takes the
   platform's own traces and feeds no log pipeline, so nothing unauthenticated can write the audit trail.

## Consequences

- A platform's gateway verifies ServiceAccount tokens for the audience, routes by the `lance.audit` scope and admits that scope by
  subject. `docs/architecture/deployment.md` lists these as prerequisites.
- The audit trail's durability in transit is the SDK's in-memory batch per pod, and then the gateway's.

## Considered options

- **Pull** (JSON logs on stdout, a scrape port): declined by the owner; rask pushes OTLP.
- **Push with no credential**, the gateway admitting by network position: a sender trusted by where it stands.
- **A highly available Collector of rask's own:** rask would run a platform service.
