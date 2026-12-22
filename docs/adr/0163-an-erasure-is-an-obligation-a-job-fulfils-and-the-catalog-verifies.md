# 0163. An erasure is an obligation a bring-your-own job fulfils and the catalog verifies (2026-10-15)

**Status:** accepted, amended by
[ADR 0178](0178-an-erasure-is-held-until-every-table-derived-from-it-has-an-obligation.md) (the obligation is also held
until every derived table has one of its own) and by
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (obligations and releases are rows).

## Context

Rewriting a table to remove a subject is table-sized work, which the lakehouse does not run
([ADR 0162](0162-the-lakehouse-builds-nothing-maintenance-decides.md)). What the catalog must keep is the proof. An
erasure that reports success while a branch, a tag, a deletion vector or an index segment still holds the subject has not
erased it, and only the catalog reads every ref's history on bytes.

## Decision

1. **The erasure door records an obligation and commits no data.** `POST /management/v1/table/{id}/erasure` plans the
   predicate on main, so one Lance refuses answers 400 with nothing recorded. It disarms auto-cleanup on every ref, since
   `version/create` refuses a commit that arms it, records the obligation and answers 202. The obligation holds the
   table, the SHA-256 of the predicate's exact text, `retain_days`, each ref with its head version, the requester and a
   deadline (`catalog.erasure.deadlineDays`, 30 days, GDPR's month). The predicate itself is never stored, because it
   names the subject.
2. **A bring-your-own job rewrites**, holding `writer` and `maintainer`. On each ref, branches included, it deletes the
   subject's rows by row id, so the history records ids and never the identifier; compacts every fragment that held them;
   and drops every user index. It rebuilds its indexes once the obligation is released.
3. **The catalog verifies, and only its own reading releases the obligation.**
   `POST /management/v1/table/{id}/erasure/{obligation_id}/verify` takes the predicate and refuses one whose digest is
   not the obligation's, since a predicate nothing matches would verify clean. It then:
   - judges every ref's head on bytes: rows that still answer, rows behind a deletion vector, and index segments nothing
     proves free of the subject. Every probe reads the data and never a scalar index, because an index rebuilt after the
     delete hides a row the deletion vector still covers;
   - takes no index segment committed after the obligation was recorded as proof. Its provenance is written by whoever
     commits it, so a job could commit a copied segment as freshly built;
   - drops the tags pinning the subject once every head is clean, reclaims each clean ref with the obligation's
     `retain_days`, and verifies every retained version of every ref.
   The obligation is released when every head is clean and only the refs it names hold a residual. Those refs are released
   after the notice of [ADR 0138](0138-an-erasure-rebases-a-pinning-branch-after-a-seven-day-notice.md). Otherwise it
   stays open with every open surface named.
4. **A missed deadline is visible, and nothing acts on it.** `GET /management/v1/erasures` lists the obligations a caller
   may maintain, with `overdue` set on one open past its deadline. The catalog never does or retries the job's work.

## Considered options

- **The catalog keeps the rewrite.** Table-sized work on the pods that serve every request.
- **Release a branch that holds the subject** by deleting and recreating it. It loses every row the branch wrote, not only
  the subject's.
- **Store the predicate for the catalog to verify with on a clock.** The identifier would sit in the catalog's own
  records.
- **Prove a job's index segment by reading its keys.** It needs a reader per index type and index-sized reads on a catalog
  pod, and every type without a documented file layout would still need dropping.

## Consequences

- An erasure needs the owner's own compute. A table no job erases is listed overdue once the deadline passes.
- The table's queries run without its user indexes from the job's drop until the rebuild.
- A residual the requester's `retain_days` window keeps leaves the obligation open; a verification after the window
  releases it.
