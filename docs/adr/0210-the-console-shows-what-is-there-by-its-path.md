# 0210. The console shows what is there, by its path (2026-11-15)

**Status:** accepted, amended by [ADR 0236](0236-the-console-lives-inside-a-project.md): a page lives under its project, and the
breadcrumb starts there.

## Context

An entry in the menu that opens a page saying it cannot work costs a click and teaches the reader to distrust the menu. An object
named only by its flat `$` identifier says nothing of where it lies. Pipelines on their own compute reach tables through the
catalog, so a page about a table has to say how.

## Decision

1. **A page the console offers works.** A view that needs what no route serves a browser has no page and no menu row.
2. **Home is the caller's own summary**, read from doors the caller already reads. What only an estate admin may read is read only
   for one.
3. **A catalog object is named by its path** (`acme › bronze › orders`) in its heading, its title and its breadcrumb, where each
   ancestor links to its own page. A child listed on its parent's page shows its own name. The `$` identifier appears only where
   it is something to copy.
4. **A table and a namespace have a Connect tab**, with a pylance and a LanceDB snippet that reach the object through the catalog's
   Lance REST namespace. The bearer is read from `RASK_TOKEN`, the storage credential is the one the catalog vends, and the snippet
   holds no secret.
5. **The signed-in person is named** as `GET /management/v1/me` names them, and the console keeps no directory of its own.

## Consequences

- A view returns as a working page once a door serves it.
- A reader moves from a table to its namespace and its warehouse in one click each.
