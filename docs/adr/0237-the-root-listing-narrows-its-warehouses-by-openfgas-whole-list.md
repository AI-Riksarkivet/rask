# 0237. The root listing narrows its warehouses by OpenFGA's whole list (2026-12-20)

**Status:** accepted; amends [[LH-223]]'s rule that every listing judges every candidate and asks OpenFGA for no list.
Source: the owner, 2026-12-20, through the question tool, on #909's load run at helm revision 281: "Ask OpenFGA for the
list (Recommended)", then "List call + time guard (Recommended)".

## Context

`GET /v1/namespace/$/list` answers the warehouses a caller may see. It batch-checked `can_get_metadata` on every
warehouse that stands. On a warehouse, `can_get_metadata` includes `visible_below from child`, a grant anywhere beneath,
so OpenFGA answers a refusal only after walking the warehouse's whole subtree.

Measured on #909's size leg (100 tenants of 20 tables each, two catalog replicas, 16 workers): the listing, asked by a
caller who sees one warehouse of 101, answered p50 2.0 s and p99 4.4 s against 0.37 s on the quiet estate. Its trace
was three batch checks of 1.3 to 3.0 s each; OpenFGA ran about 6,100 datastore queries a second on its 10 connections,
at a mean of 320 ms each against 0.46 ms quiet, with 50 to 200 queries a check. The catalog asks every read with
`HIGHER_CONSISTENCY` ([[LH-488]]), so OpenFGA's caches answer none of it. The listing's cost grows with the estate, not
with what the caller may see.

A reference catalog lists warehouses inside one project the caller names and batch-checks those, and asks OpenFGA's
ListObjects only for projects. rask's root listing spans every project, and a grant inside a project does not make the
project visible in rask's model, so a project filter first would hide warehouses a caller may see.

OpenFGA (v1.18.3, `pkg/server/commands/list_objects.go`) ends a ListObjects at its deadline, 3 s by default, and answers
what it found by then as a success; the deadline's error is elided.

## Decision

- The root listing asks OpenFGA's ListObjects for the warehouses the caller holds `can_get_metadata` on, and reads only
  those that stand as its candidates. ListObjects expands from the caller's own grants, so its cost follows them.
- The list only narrows the candidates: each warehouse served is still batch-checked and the page audited, so a wrong
  list can hide a warehouse and never show one.
- The list is trusted only when it is whole (`fga_reads.whole_object_list`): answered before OpenFGA's deadline (the
  server's time is inside the time the catalog measures, so an answer sooner was never cut) and under the 1,000-result
  cap. Otherwise the listing judges every warehouse, as before.
- The deadline is one chart value, `auth.fgaListObjectsDeadline`, rendered as OpenFGA's `OPENFGA_LIST_OBJECTS_DEADLINE`
  and the catalog's `RASK_FGA_LIST_OBJECTS_DEADLINE_SECONDS`; a render where they differ is refused. Against the
  platform's OpenFGA it names that server's deadline.

## Consequences

- Other listings (a namespace's children, a namespace's tables) still judge every candidate; their candidates are one
  container's children, bounded by that container.
- A listing whose list was cut costs what it did before; `openfga_list_objects_not_whole` is logged each time.
- GitOps: one value in git. Zero trust: every served item is still decided by a fresh check. Lance-idiomatic and cloud
  native: unchanged.
