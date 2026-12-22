# Domain Docs

How the engineering skills should consume this repo's domain documentation when exploring the codebase.

rask is **single-context**: one root `CONTEXT.md` glossary and numbered ADRs in
`docs/adr/`. `docs/adr/` is the only decision log; it also holds the history the comment rule in
`CLAUDE.md` keeps out of code comments.

## Before exploring, read these

- **`CONTEXT.md`** at the repo root.
- **`docs/adr/`**: read ADRs that touch the area you're about to work in.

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

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `CONTEXT.md`. Don't drift to synonyms the glossary explicitly avoids.

If the concept you need isn't in the glossary yet, that's a signal: either you're inventing language the project doesn't use (reconsider) or there's a real gap (note it for `/domain-modeling`).

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR 0230 (records in Postgres), but worth reopening because…_
