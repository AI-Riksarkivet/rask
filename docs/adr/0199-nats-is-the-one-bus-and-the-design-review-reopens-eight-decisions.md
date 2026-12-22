# 0199. NATS is the one bus, and a recorded decision is judged by the four facts (2026-11-09)

**Status:** accepted. Every decision this review reopened is settled in a record of its own: 0185, 0205, 0206, 0207, 0215, 0216,
0218, 0224, 0233 and 0235.

## Context

A decision record can be read as a shield, so that a gap counts as accepted because a number exists for it. The owner's rule is
that a recorded decision is judged by the four facts like any other design.

The chart declares JetStream streams, durable consumers, work queues and a key-value bucket, and maintenance depends on message
schedules and in-progress acknowledgements. Replacing the broker by configuration would break both.

## Decision

1. **A recorded decision is judged by the four facts.** An audit or a design reports "reopen ADR N" where a record loses to
   GitOps, cloud native, Lance-idiomatic or zero trust, names the fact, and never lists a gap as accepted because it has a
   number. Reopening stays the owner's.
2. **NATS JetStream is the lakehouse's one bus.** Changing the broker by configuration is no requirement, and no second bus
   adapter is built. Publishing goes through one small interface, so a second sink stays possible.

## Consequences

- A row that implements a reopened record amends that record in its own commit, with the measurement that settled it.
