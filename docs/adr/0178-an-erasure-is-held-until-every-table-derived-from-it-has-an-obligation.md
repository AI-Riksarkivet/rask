# 0178. An erasure is held until every table derived from its table has an obligation of its own (2026-10-26)

**Status:** accepted, amended by
[ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md): the derived tables are read
from the catalog's own provenance rows, written with each commit, and not from a lineage service's edge list.

## Context

An erasure is an obligation on one table
([ADR 0163](0163-an-erasure-is-an-obligation-a-job-fulfils-and-the-catalog-verifies.md)). A run that read that table wrote
its rows into another, which keeps them whatever the job does to the source. The source's predicate cannot judge a derived
table, which may keep the subject under columns of its own.

## Decision

1. **The verification names every table derived from the erased one, by uuid**, walking the catalog's provenance to its last
   table (`catalog.services.erasure_derived`). Each is a `derived:<uuid>` surface.
2. **Each holds the obligation open until an obligation following it is recorded on it**, open or released. The link is the
   new obligation's own `follows`, and a chain of them counts. An obligation without the link counts for nothing, because
   one recorded there for another subject would release this one.
3. **A derived table holds the obligation while anything of it stands.** A deregistered table whose bytes remain holds it,
   and so does a dropped one until its bytes are gone, since it can be undropped or wait for the purge. One with no row and
   no bytes does not.
4. **A reader is shown a derived table only while they may see it** (`can_get_metadata`). The rest are left out of the
   report and counted in one surface.
5. **The verification's own tag drops are announced on the control lane**, naming the tag and the obligation. A tag delete
   makes no version, so no commit announces it.

## Considered options

- **Count any obligation on the derived table.** One for another subject would release this one. The owner: "it must never
  be forgotten".
- **Name every derived table to every maintainer of the source.** It discloses tables they hold no grant on.
- **Judge a derived table with the source's predicate.** The predicate names the source's columns.

## Consequences

- Before a source's obligation is released, whoever may erase each derived table records an obligation on it with
  `follows`.
- Only what a commit declared is known. A run that left an input out leaves no link.
- A deregistered table registered again becomes a table of a new uuid that no link names.
