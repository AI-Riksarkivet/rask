# 0233. The commit feed is the integration contract, and the bus stays internal (2026-12-07)

**Status:** accepted. Source: the owner's decision of 2026-12-07 ("Quota ADR, feed is the contract"), taken on a
re-reading of #818 (XC-211) after ADR 0231. Closes the first of the two items ADR 0199 left waiting on the owner (a
public CloudEvents stream for clients). Supersedes the owner's answer of 2026-11-26 on the same item ("Do as
Lakekeeper: one subject"), which was never built.

## Context

The audit of 2026-11-09 asked whether a client should be pushed the lakehouse's events on a stream of its own (item R3).
On 2026-11-26 the owner chose to make the envelope on `lineage.events.v1` a stable contract for integrations the estate
trusts, each reached with a bus user declared in `nats.auth.users`. Lakekeeper does that: every change is published as a
CloudEvent on one configured subject for the whole server, best effort, with no scoping per tenant
(`crates/lakekeeper-events-nats/src/lib.rs`, read from `main` that day).

Two things changed before any of it was written:

- **ADR 0231 gave every follower one door.** The catalog keeps provenance and serves the commit feed
  (`GET /management/v1/commit-events`), and everything that follows commits reads it: maintenance, a client's lineage
  graph tool, a notifier. The lakehouse runs no lineage service whose bus topic a client could be said to share.
- **The feed already scopes what a reader sees.** A caller is served the events of the tables its grants reach, and the
  whole feed only as an account holding `event_reader` (`can_read_event_feed` on the estate root,
  `lakehouse/governed/auth/model.fga`). A bus subject has no such scope: NATS admits a subscriber to a subject or not,
  so a bus user for an integration reads every project's events, every table's schema facet and storage location among
  them.

Judged by the four facts:

| Fact | A bus user per integration | The commit feed |
| --- | --- | --- |
| Zero trust | broken: an estate-wide read granted by position on the bus, with no per-table judgement and no way to narrow it | met: each request is authenticated, and each event is judged against the caller's grants |
| GitOps | met (`nats.auth.users` is declared in the client's values) | met (a grant at the catalog's access door, or `catalog.declared.grants`) |
| Cloud native | a client must reach the platform's bus, which production runs for the lakehouse alone | met: one HTTP door through the Gateway |
| Lance-namespace idiomatic | neutral: the spec defines no event stream | neutral |

What the feed costs a follower is polling. It pages by cursor, a follower that falls behind reads what it missed, and a
restart loses nothing, where a best-effort push loses what it published while the subscriber was away.

## Decision

1. **The commit feed is the one contract a client integrates against** for the lakehouse's events: its request, its
   cursor, the event it serves and the targeting contract, all in `docs/COMMIT-EVENTS.md` and
   `docs/catalog-openapi.json`.
2. **The bus topics stay internal.** `lineage.events.v1` and `catalog.control.v1` carry the lakehouse's own traffic
   between its own services, their subjects and stream layout may change with any release, and the product chart
   declares no bus user for a client. The generic seam `nats.auth.users` stays, with empty defaults, for a platform
   that runs something of its own on the bus; what it reads there is under no contract.
3. **No per-project subject and no pushed stream is built.** A client that wants to be pushed to runs a follower of the
   feed on its own compute, as an account holding the grants that scope it.

## Consequences

- `docs/COMMIT-EVENTS.md` § Telling people already says the topics are internal and names the feed as how a client
  reads the commit topic; this record is the decision it rests on.
- A follower's latency is its polling interval. A push door (a long poll or server-sent events on the feed, carrying
  the same per-caller judgement) would be a new door of the catalog and is not planned; it is reopened by a measured
  need, not by this record.
- Nothing in the chart, the alert rules or the fixtures changes.
