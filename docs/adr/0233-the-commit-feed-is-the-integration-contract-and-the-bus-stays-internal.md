# 0233. The commit feed is the integration contract, and the bus stays internal (2026-12-07)

**Status:** accepted. Closes the first item
[ADR 0199](0199-nats-is-the-one-bus-and-the-design-review-reopens-eight-decisions.md) left open: a public stream of events for
clients.

## Context

A client that follows the lakehouse's events could be given a bus user of its own, or read the commit feed
(`GET /management/v1/commit-events`), which everything that follows commits already reads.

| Fact | A bus user per integration | The commit feed |
| --- | --- | --- |
| Zero trust | broken: a subject is admitted or not, so the client reads every project's events, schema facets and storage locations among them | met: each request is authenticated and each event judged against the caller's grants |
| GitOps | met | met |
| Cloud native | the client must reach the platform's bus | met: one HTTP door through the Gateway |
| Lance-namespace idiomatic | neutral: the spec defines no event stream | neutral |

What the feed costs a follower is polling. It pages by cursor, so a follower that falls behind reads what it missed and a restart
loses nothing.

## Decision

1. **The commit feed is the one contract a client integrates against** for the lakehouse's events: its request, its cursor, the event
   it serves and the targeting contract, in `docs/COMMIT-EVENTS.md` and `docs/catalog-openapi.json`.
2. **The bus topics stay internal.** Their subjects and stream layout may change with any release, and the product chart declares no
   bus user for a client. The generic seam `nats.auth.users` stays, with empty defaults, for a platform that runs something of its own
   on the bus. What that reads there is under no contract.
3. **No per-project subject and no pushed stream is built.** A client that wants to be pushed to runs a follower of the feed on its
   own compute, as an account holding the grants that scope it.

## Consequences

- A follower's latency is its polling interval. A push door on the feed, with the same per-caller judgement, is reopened by a measured
  need.
