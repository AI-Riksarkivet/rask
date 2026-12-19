# Domain Docs

How the engineering skills should consume this repo's domain documentation when exploring the codebase.

rask is **single-context**: one root `CONTEXT.md` glossary and numbered ADRs in
`docs/adr/`. `docs/adr/` is the only decision log; it also holds the history the comment rule in
`CLAUDE.md` keeps out of code comments.

## Before exploring, read these

- **`CONTEXT.md`** at the repo root, or
- **`CONTEXT-MAP.md`** at the repo root if it exists: it points at one `CONTEXT.md` per context. Read each one relevant to the topic.
- **`docs/adr/`**: read ADRs that touch the area you're about to work in. In multi-context repos, also check `src/<context>/docs/adr/` for context-scoped decisions.

If any of these files don't exist, **proceed silently**. Don't flag their absence; don't suggest creating them upfront. The `/domain-modeling` skill (reached via `/grill-with-docs` and `/improve-codebase-architecture`) creates them lazily when terms or decisions actually get resolved.

## Judge every output by the four facts

Every design, option, spec, ticket, refactor proposal and review is held to the four facts in `CLAUDE.md`
§ Engineering principles, GitOps first: **GitOps** (the estate is what git declares, and a reconciler re-applying it
converges), **cloud native**, **Lance-namespace/table-idiomatic** (settled from `lance_docs/`) and **zero trust**. Name
the fact each option meets or breaks; an option that breaks one is offered only with that said.

Three questions then test its shape:

- **Which way does it fail?** A failure that already errs safe (a refusal, a 503, nothing written) needs no mechanism
  of its own.
- **Does an override stand in for a default that should change?** Change the default.
- **Does a deferred part decide a door's fields or a record's shape?** Then it is undecided, not deferred, and is
  decided now.

## File structure

Single-context repo (most repos):

```
/
├── CONTEXT.md
├── docs/adr/
│   ├── 0001-event-sourced-orders.md
│   └── 0002-postgres-for-write-model.md
└── src/
```

Multi-context repo (presence of `CONTEXT-MAP.md` at the root):

```
/
├── CONTEXT-MAP.md
├── docs/adr/                          ← system-wide decisions
└── src/
    ├── ordering/
    │   ├── CONTEXT.md
    │   └── docs/adr/                  ← context-specific decisions
    └── billing/
        ├── CONTEXT.md
        └── docs/adr/
```

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `CONTEXT.md`. Don't drift to synonyms the glossary explicitly avoids.

If the concept you need isn't in the glossary yet, that's a signal: either you're inventing language the project doesn't use (reconsider) or there's a real gap (note it for `/domain-modeling`).

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR-0007 (event-sourced orders), but worth reopening because…_
