# 0189. The product chart carries no engine seam: a bring-your-own engine is a client like any other (2026-11-01)

**Status:** accepted, amended by
[ADR 0192](0192-a-services-roles-are-granted-at-the-catalogs-doors-scoped-to-the-tenants-it-serves.md): no chart value names a
client, and a client's roles are grants.

## Context

The compute engine is the user's ([ADR 0153](0153-the-app-chart-is-the-product.md)). Lance describes an engine's relation to a
catalog as a client's: engines interact with Lance tables through the namespace interface "while remaining agnostic to the
underlying catalog deployment" (`lance_docs/ns_catalog/namespace/index.md` § Engine Interoperability). Nothing in that relation
needs the catalog to know the engine's address, hold its token, scrape it, or admit it by a label, which a pod can stamp on
itself.

## Decision

- **The product chart names no part of an engine:** no address, token, scrape job, alert, network peer or engine-only
  credential.
- **An engine reaches governed tables as every client does**, through the catalog's namespace doors, on the credentials the
  catalog vends. A deployment whose engine workers read the store directly admits them through
  `networkPolicy.objectStoreExtraFrom`, by a selector the deployment states.
- **What an engine and its companions need of their own is theirs to provide**, in their own releases: its token, a
  model-download token, a scrape of it and the alerts on it.

## Consequences

- Observing the engine is the engine owner's, and the lakehouse's telemetry carries none of its series.
- The lakehouse uses no third-party credential.
