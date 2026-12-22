# 0195. The lakehouse has one library (2026-11-07)

**Status:** accepted. [ADR 0224](0224-the-library-holds-what-two-services-share.md) decides what the library holds and how it is
grouped.

## Context

A package split by audience, one part "a client may pin" and one part "no client imports", costs seams that exist only for the
split: optional extras, duplicated constants, and import contracts that guard nothing else. Every importer is the lakehouse, and
each installs all of it.

## Decision

1. **One package, `packages/lakehouse`, import name `lakehouse`**, with no extras.
2. **A client imports nothing of the lakehouse's.** It reaches the lakehouse through the published doors
   (`docs/*-openapi.json`) and events (`docs/COMMIT-EVENTS.md`, the facet schemas under `spec/facets/rask/`).
3. **The library's test seams are the repository's**, fixtures of the root `conftest.py`, and no plugin ships for a client's
   suite.
4. **The image gates the library itself**, since the chart runs modules of it directly.
5. **The services are entrypoints of one image**, run with a command each.

## Consequences

- A new package is made only for a reason of its own: a backend swapped behind an interface, a leaf with no lakehouse imports, or
  a language necessity. Never for an audience.
