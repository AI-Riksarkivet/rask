# 0179. Branch creates take turns, leases run on one shared clock, and edges name a branch's incarnation (2026-10-26)

**Status:** accepted, amended by
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (holds and leases are rows timed on the database's
clock, not records timed on the store's) and by
[ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md) (the edges are the catalog's own
provenance rows).

## Context

- **Nesting names.** The create door refuses a branch name that nests with another, judging the table's branch listing. Lance
  lets `/` into a branch name, joins the name onto `tree/` verbatim, keeps each ref in a file of its own
  (`lance_docs/lance/format/table/branch_tag.md` § Branch Name, § Branch Metadata Path, § Branch Dataset Layout), and
  specifies no arbitration of concurrent ref writes. So `a` and `a/b` are two keys no conditional write on a ref can make
  collide, and two creates that each judge the listing before the other changed it would both land.
- **Clocks.** A lease stamped with one pod's clock and judged on another's lapses early or late by the skew between them.
- **Edges.** A branch deleted and created again under one name restarts its numbering, so `(table, ref, version)` can name two
  commits.

## Decision

1. **Branch creates on one table take turns.** The table's history hold
   ([ADR 0176](0176-a-tables-history-is-fenced-between-reclaims-and-ref-writes.md)) has a kind, `branch`, that excludes its own
   kind and reclaims, and shares with tag writes. The create door and an erasure release's branch re-creation hold it around
   the listing, the nesting check and the create. A concurrent create answers 409 code 14.
2. **Every lease and hold is stamped and judged on one shared clock**, never a pod's.
3. **An edge names each branch's incarnation**, the last uuid of pylance's `branch_identifier` chain, for its output and for
   each input.

## Consequences

- A crashed create holds the table's branch creates for at most 15 minutes.
- An input branch's incarnation is the one standing when the commit declares it, read best-effort. A branch recreated between a
  pipeline's read and its commit is named by the new incarnation.
