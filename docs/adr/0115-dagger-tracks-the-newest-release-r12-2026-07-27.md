# 0115. Dagger tracks the newest release (R12, 2026-07-27)

**Status:** accepted.

Source: `docs/architecture/lance-ns-merge.md:447` (at `44b354f3`) (owner ruling R12, 2026-07-27, wave 2; supersedes the same-day v0.20.3 hold).

## Context

The first copy wave held Dagger at v0.20.3, because the copied module had to prove itself at the pins before
any version moved. The merged `.dagger` module combines rask's functions with lance-ns's (charts, checks, e2e,
frontend, openapi).

## Decision

Dagger tracks the newest release. The CLI, `dagger.json`'s `engineVersion` and the regenerated SDK bindings
move together, and the merged module must compile and list its functions at the new version.

## Consequences

- `dagger.json` (repo root) pins `engineVersion`, and that one line is the version everything runs at: the CLI
  `scripts/dagger.sh` fetches (held to the archive digests in that script), the engine `make dagger-engine` starts, and
  CI's CLI. Whether it is the newest release on any given day is not something the tree can show.
- An upgrade moves `engineVersion`, the two archive digests and the regenerated Go requirements together, refreshes
  `dagger.lock` with `scripts/dagger.sh lock update`, and re-runs `make dagger-engine` on each host.
- `dagger.lock` pins, by digest, every image and git ref the module's lanes resolve from a tag, so a lane runs what git
  names and not what a tag points at that day. Dagger adds an entry for a lookup it has none for.
- The engine is named `rask-dagger-engine`, outside the `dagger-engine-*` prefix every Dagger CLI on a host clears when it
  starts an engine of its own (measured on 0.21.8 and 1.0.0), and other repositories on the host keep theirs.
- Dagger is the only image driver; this ruling is about its version, and the no-docker rule in `CLAUDE.md`
  stands independently of it.
