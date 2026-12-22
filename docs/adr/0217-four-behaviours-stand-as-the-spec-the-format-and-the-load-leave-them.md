# 0217. Four behaviours stand as the spec, the format and the measured load leave them (2026-11-17)

**Status:** accepted.

## Context

Three of the four follow from a limit: the spec has no such field, the format offers no such write, or the load does not ask for
it. The fourth, what a merge does when another writer took its version, has a real alternative and changes what a caller is
answered.

## Decision

1. **The spec's query door takes no inline-bytes option.** `QueryTable` answers a blob column as Lance does, with a descriptor. A
   caller reads the bytes through `GET /management/v1/table/{id}/blobs` or with the credential the catalog vends. The spec names no
   blob field, so a parameter of rask's own would sit on a spec route no stock client could use.
2. **A tag move is last-writer-wins.** Lance's `tags.update` takes no expected prior reference and the spec's `UpdateTableTag` lists
   no 409, so two moves both answer 200 and the tag names whichever landed second. Arbitrating one would make the catalog a second
   writer of a file Lance owns. A pipeline that needs one mover grants `tagger` to one identity.
3. **The catalog keeps no query store for its listings until listing load is interactive.** A listing is read from the root's
   `__manifest` and the registries, each item judged on every request. A store of names is a second record that can disagree with
   the catalog's own. The alert `CatalogListingLoadReachedInteractiveFrequency` fires when listings are served above one request a
   second for 30 minutes, which is when this is reopened.
4. **A merge that lost its version is planned again on the rows that won, and commits** (owner). It takes the ref's turn for its
   remaining attempts ([ADR 0186](0186-a-commit-that-lost-its-race-takes-its-refs-turn.md)) and answers 409 code 14 after ten. The
   later merge wins a matched row, and neither caller is told. The door never commits a merge planned on rows it did not read.

## Consequences

- A caller that wants optimistic concurrency on a row states it in `when_matched_update_all_filt`, over a version or timestamp
  column of its own.

## Considered options

- **Refuse every merge that lost its version:** it refuses one that raced a write to other rows.
- **Refuse only when the matched rows changed:** Lance detects a merge conflict per fragment, so it could refuse only a merge whose
  fragments another writer rewrote.
