# 0079. 2026-09-26 — Phase 1's five criteria, and the backlog does not grow without the owner

**Status:** accepted.

**Decision.** Phase 1, the lakehouse, is finished when five conditions hold together on the estate:

1. provenance and lineage are correct;
2. the catalog is correct for lance-namespace and for authorization and governance;
3. the lakehouse is not coupled to a workflow engine or to Ray;
4. events are correct;
5. it is resilient.

One live scenario proves them together (XC-090, #108).

A row is added to the backlog only with the owner's say. Without that rule the backlog had grown from 241 rows to 282
while none closed.
