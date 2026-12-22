# 0183. An erasure names every table a run declared it read (2026-10-28)

**Status:** accepted, amended by
[ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md): the catalog's provenance rows,
written with each commit, are the one place a declaration is read from.

## Context

[ADR 0178](0178-an-erasure-is-held-until-every-table-derived-from-it-has-an-obligation.md) holds an erasure until every table
derived from its table has an obligation of its own, and a release is final. So a derived table the catalog does not know of
at the release escapes for good.

- The catalog cannot see what a pipeline read, since a vended credential reads the store directly. It knows what the pipeline
  declares.
- A commit's `rask.*` transaction properties name its inputs, but Lance documents a transaction only for commit retries and
  conflict detection, and cleanup removes old version metadata, so the format promises no lasting record.
- A declared input names a table by name. A name renamed or reused later names another table, or none.

## Decision

1. **Derived means declared.** A table is derived from another when a run writing it declared that table, or a table derived
   from it, among its inputs, at any version and on any branch. The catalog cannot cheaply tell which versions held the
   subject, and naming one table too many costs its owner one following obligation. A write that declares no inputs derives
   from nothing, and the obligation's report says that this lies outside the guarantee.
2. **A declaration is checked when it is committed.** Every catalog door and `version/create` resolve each declared input, under
   the committer's grant, to the uuid it names at that moment. An input that names no table, or one the committer may not read
   at the version and branch it names, refuses the commit 400 code 13 naming the input.
3. **The catalog records each declaration before the commit is finalized**, keyed by the uuids of the writing table and the
   input. The record stands while the table stands, untouched by Lance's cleanup.
4. **The verification reads those records**, following chains through them, so a derived table is named the moment its write
   commits, whoever made the commit. A record that cannot be read keeps the obligation open.
5. **A release stays final, and is watched.** On each tick the commit reconciler checks new declarations against every released
   obligation's source and its derived chain. A table found that way pages (`ErasureDerivedAfterRelease`) and is listed on the
   obligation for whoever may erase it, shown only to a reader who may see it. Released obligations are watched for as long as
   they are kept.

## Consequences

- A pipeline names each input its run read as a table the committer may read, or its commit is refused.
- A run that declares nothing is accepted, and an erasure says it cannot reach what that run wrote.

## Considered options

- **A settle window before a release:** a delay narrows the gap and does not close it.
- **Read Lance's transactions instead of a record:** the format does not promise one, and a version cleaned up before it was
  read is lost.
- **Resolve input names when the verification runs:** a rename in between either blocks the release or names the wrong table.
- **Treat a write with no declared inputs as suspect:** every untagged write would block every erasure until someone attested
  it did not read the source.
- **Reopen a released obligation on a late derived table:** the release's tag drops cannot be undone, so "open" would mean
  "owed" for a source already released.
