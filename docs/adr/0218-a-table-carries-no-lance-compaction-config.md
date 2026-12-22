# 0218. A table carries no `lance.compaction.*` config: its compaction is planned from its maintenance policy (2026-11-17)

**Status:** accepted.

## Context

Lance keeps a table's config in its manifest, and "any library that reads or writes the Lance format is expected to understand and
honor" the `lance.` keys (`lance_docs/lance/format/table/table_config.md`). Any writer of the table can set them. Lance's planner
reads them, and they win even where the caller passes an option of its own: `lance.compaction.max_source_fragments=2` makes it plan
nothing for a table that needs compacting.

Maintenance decides what is due with that same planner, at the fragment size the table's maintenance policy names. The policy is
set at an owner's door, audited, and inherited from the namespace and the project.

## Decision

**No door stores a `lance.compaction.*` key, and a table that carries one is refused where it would enter.** The doors that take
`properties` answer 400, and `version/create`, register and restore refuse a manifest that carries one. The refusal is by prefix, so
a key a later Lance honours is refused before it is documented.

- **Zero trust.** With the key accepted, any identity holding a write credential could silence the due list for a table, or steer
  every rewrite of it, with no audit record and no grant that names the act.
- **GitOps.** A table's maintenance is stated in one place. A second source in the manifest is state no reconcile reads.
- **Lance-idiomatic.** Nothing here reads a table past such a key. What the catalog declines is storing it, as it declines
  `lance.auto_cleanup.*`.

## Consequences

- A stock client that sets compaction config is refused at `version/create` and told to set the table's maintenance policy. The
  knobs the policy does not carry are a job's own `compact_files` arguments, which the refusal does not touch.
- A table registered from elsewhere has the keys removed first.
- Reopen this when the policy must carry a knob Lance reads only from config, or when the due list stops being planned by
  `Compaction.plan`.
