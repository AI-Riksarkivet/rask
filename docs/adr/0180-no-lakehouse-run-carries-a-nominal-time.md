# 0180. No lakehouse run carries a nominal time (2026-10-27)

**Status:** accepted.

## Context

OpenLineage's `nominalTime` run facet is the time a run was scheduled for, not the time it ran. A consumer schedules and
back-fills on it, so a wrong value misleads it where an absent one does not.

## Decision

**No run the lakehouse emits carries `nominalTime`.** A write through a door is its caller's request, and a stock client's
commit follows whatever schedule the client keeps, which the catalog does not know. A re-announced commit is the original
commit's run, sent late. A maintenance run follows a commit or a due time and appears only when a pass reclaims something, so
no planned slot stands behind it.

A pipeline knows its own schedule and may carry the facet on the runs it emits itself.

## Consequences

- An absent `nominalTime` on a lakehouse run reads as "not scheduled", which is what the run is.

## Considered options

- **A wall-clock maintenance schedule whose slot is stamped:** not taken. No reader of an expiry run acts on the slot, and
  the passes with no work would still read as gaps.
