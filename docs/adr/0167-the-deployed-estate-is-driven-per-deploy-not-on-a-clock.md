# 0167. The deployed estate is driven per deploy, not on a clock; the e2e lane runs every module it can serve (2026-10-18)

**Status:** accepted, amended by [ADR 0214](0214-the-e2e-lane-runs-the-telemetry-chain.md) (the lane runs the telemetry
chain and its suite).

## Context

A lane that names its suites as a list of files leaves out every module nobody adds, and nothing holds the list to the
directory.

## Decision

1. **The e2e-stack lane runs every `tests/e2e-py` module it can serve, chosen by the markers a module does not carry.** A
   module that needs what the lane does not stand up carries a marker the lane leaves out, with its reason beside it in
   `scripts/e2e_stack.sh`. A new module runs the day it lands, and one the lane cannot serve fails the lane under
   `--require-live` instead of running nowhere. The Dagger lanes that run an e2e module run it the same way.
2. **The deployed estate is driven per deploy, not on a clock.** The read-back after a deploy drives it. No timer does.

## Considered options

- **A nightly host timer over the live estate.** It would see drift between deploys: a rotation that breaks a door, a
  filling store. A timer on a developer's host is not cloud native, its failures land in a log nobody reads, it writes
  scratch tenants into the live estate every night, and a canary against production belongs to the platform that runs it.

## Consequences

A drift on the deployed estate between deploys is seen at the next deploy's read-back, not sooner.
