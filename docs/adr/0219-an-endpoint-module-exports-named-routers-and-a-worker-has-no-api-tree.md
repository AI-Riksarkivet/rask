# 0219. An endpoint module exports named routers, one list mounts them, and a worker has no api tree (2026-11-18)

**Status:** accepted.

## Context

A router found by `getattr` on a module mounts nothing, and says nothing, when its name is misspelled. A prefix set where a router
is included is not where a reader of the router looks for it.

## Decision

1. **An endpoint module exports its routers by name, each carrying its own prefix.** A `spec_router` serves the Lance Namespace
   spec's doors under `/v1`. Every other router, `management_router` or one named for what it is addressed by, serves rask's own
   doors under `/management/v1`. No module exports an empty router or an aggregate of its own.
2. **One explicit list mounts them** (`catalog/api/v1/router.py`), with no `getattr` and no prefix at the include. A router the list
   does not name is mounted nowhere, and a name it gets wrong fails the import.
3. **A worker has no api tree.** A service gets `api/` when it serves a door of its own.

## Consequences

- The dependencies every catalog route passes stay on the parent router, so a route keeps its gate whichever named router carries
  it.
