# 0153. The app chart is the product; operators, compute and observability are prerequisites (2026-10-11)

**Status:** accepted, amended by [ADR 0189](0189-the-product-chart-carries-no-engine-seam.md) (the lakehouse names no
engine endpoint or token), [ADR 0215](0215-each-service-exports-its-telemetry-to-the-platforms-gateway-as-itself.md) (no
Collector in the chart) and [ADR 0228](0228-the-chart-runs-no-postgres.md) (no Postgres in the chart).

## Context

A chart that installs rask together with the operators, shared servers and compute beneath it breaks in two ways. Helm
stores every revision in one Secret capped at 1,048,576 bytes, and bundled CRDs and template prose filled 98% of it. And
an operator serves a whole cluster, so removing its subchart deletes its CRDs and every object of their kinds, another
team's among them.

Helm's own practice is separate charts for CRDs and the resources that use them. Lakekeeper ships one chart with two
optional databases it calls not production ready, and Polaris ships one chart with no subcharts and throwaway databases
from fixtures.

## Decision

- **The product chart holds rask and nothing else**: its services, its console, their configuration and RBAC, installed
  with `helm install` and a values file. rask's own resources of a prerequisite stay in it (the NATS stream
  declarations, the OpenFGA store and model), and the chart refuses to render when a prerequisite's API is absent rather
  than installing it.
- **Compute is bring-your-own and not in the chart.**
- **Operators and shared servers are documented prerequisites**: NATS JetStream, the External Secrets Operator and the
  observability chain.
- **OpenFGA is an optional subchart**, enabled for development and pointed at an external instance in production.
- **Development and CI get prerequisites from fixtures** (`deploy/fixtures`), kept out of the product chart and labelled
  not for production.
- **Templates carry no essays.** Each setting is described by a one-line `# --` comment in `values.yaml`, helm-docs
  generates the chart README, and longer rationale lives under `docs/chart/`.

## Consequences

- The release stays well under the Secret ceiling.
- Development installs the fixtures and the product chart as separate releases.
- Before a CRD-owning subchart leaves a chart, its CRDs are annotated `helm.sh/resource-policy=keep` and handed to their
  new release.
