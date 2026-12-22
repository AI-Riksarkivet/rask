# 0186. A commit that lost its race takes its ref's turn (2026-10-31)

**Status:** accepted, amended by
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md): a turn is a row of `rask.commit_turns`, timed on the
database's clock. The research on waiting is in
[commit-turn-waiting-findings.md](../architecture/commit-turn-waiting-findings.md).

## Context

The catalog finalizes every version of a table, as exactly the one after the version its writer planned or staged on
(`lance_docs/ns_catalog/spec.yaml` CreateTableVersion). The loser of a race plans or stages again, so a writer that commits more
often than another plans and finalizes wins every version. Against `/insert` appending in a tight loop, a schema change lost all
ten of its plans, and a stock writer landed no append at all.

Lance cannot rebase a `Merge` over an Append (`lance_docs/lance/format/table/transaction.md` § Merge Compatibility). Its answer
is to make schema changes while no other write happens, which a shared table cannot promise.

## Decision

1. **A catalog door's commit that lost its race takes its ref's turn** for its remaining attempts, whether Lance refused the plan
   or the finalize lost. A table holds at most one turn per ref.
2. **Every other catalog writer of the ref waits while a turn is held**, at most 30 s in all, and then races as it would with no
   turn. A writer waits rather than being refused, because a stock writer whose finalize is refused with no version at its
   target fails its commit as of unknown outcome.
3. **A stock writer that lost its race is handed the next turn**, under its verified caller and its transaction's uuid, which
   pylance keeps when it stages the commit again. Its retry finalizes as the holder. A transaction naming no uuid is handed none,
   and neither is a `Merge`, which pylance never stages again.
4. **A handed turn holds the catalog's own writers, not the stock writer's peers.** The doors commit in-process, far faster than
   a stock writer's round trip. Other stock writers race it, as Lance's own backoff spreads them; waiting on each other's turns
   they landed fewer commits than racing.
5. **A turn lapses after 30 s**, the budget of Lance's own commit retries, so it covers every retry a stock writer makes. One
   that lapses unused has no other consequence.
6. **A waiter holds no request thread where it can avoid one.** `/insert` and `version/create` wait in the event loop. A wait
   only a thread can make takes one of a few seats, past which the commit is refused at once with the retryable code 14. A
   ref's waiters in one process share one watch of its row.
7. **The 409 stays a plain code 14**, with no `Retry-After`.

## Consequences

- A plan longer than 30 s loses the turn's protection, and a contended commit holds the ref's other writers for as long as its
  plan runs. A table's other refs are not held.
- A writer can slow a table's other writers by losing races on purpose. It could already starve them by appending in a tight
  loop, and each loss is audited under its subject.
- Many stock writers of one table still contend as Lance's own retries let them. One version per commit is managed versioning's
  ceiling, and the turn does not raise it.

## Considered options

- **Optimistic retry with backoff only**, as Iceberg REST catalogs do. An Iceberg schema change still holds after a concurrent
  append. A Lance `Merge` never does, so retry alone never lands one beside a tight writer.
- **A turn only for commits that write no data:** it leaves the update, the delete, the merge and the computed add losing.
- **Refusing other writers while a turn is held:** it fails a stock writer's commit as of unknown outcome.
- **A short turn renewed by a heartbeat:** a stock client knows nothing of its turn and sends nothing between attempts.
- **A cooldown on a writer whose turn lapsed:** a pipeline's workers share one identity, so one lapse would withhold turns from
  all of them.
- **A larger thread pool:** it moves the point at which waiters exhaust the pool and bounds nothing.
- **Letting a waiter past the seats commit without waiting:** the holder would lose the protection it was given.
- **`Retry-After` on the 409:** the namespace spec names it on 503 only, and LanceDB's client does not read it on a 409.
