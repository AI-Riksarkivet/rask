# 0201. The console holds its API client and graph views (2026-11-11)

**Status:** accepted, amended by [ADR 0223](0223-the-console-takes-its-design-system-from-the-ui-repository.md): the design
system is a dependency from its own repository, and the console is the workspace's one member.

## Context

A frontend package with one consumer costs a manifest that drifts from its siblings' and, where it has a build step, a build that
every gate pays for.

## Decision

- **Code with one consumer lives in that consumer.** The typed `/api/*` client is `frontend/console/src/lib/api/`, with the types
  generated from `docs/*-openapi.json` beside it. The graph views are `frontend/console/src/lib/flow/`.

## Consequences

- Nothing builds before the console's check, test, dev server or image build.
- A client's own frontend takes its own copy of the API client.

## Considered options

- **A package per concern:** one consumer each, a manifest each, and a build step every gate pays for.
