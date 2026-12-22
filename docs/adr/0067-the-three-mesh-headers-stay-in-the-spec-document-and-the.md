# 0067. The three mesh headers stay in the spec document, and the quota has no upstream precedent (owner, 2026-09-20)

**Status:** accepted, amended by [ADR 0207](0207-the-lakehouse-runs-no-dapr-and-each-pod-asks-the-bus-for-a-session.md) (the
mesh headers are gone) and [ADR 0234](0234-a-warehouses-byte-quota-is-the-platform-stores-and-a-full-store-is-answered-507.md)
(a byte quota is the platform store's). The rule on headers stands.

**Decision.** A header a spec route reads that the Lance Namespace spec does not define stays in the published OpenAPI.
There are two, `Idempotency-Key` and `x-lance-originator`. A test holds the set, so a third is a new decision.

**Why.** Hiding a header with `include_in_schema=False` makes a cleaner document and a worse check: a client generated
from the document can lose the header, and a gate that compares client and document can no longer see it. A spec client
can ignore a header it does not know. A query parameter outside the spec is hidden instead, since a spec client has no
vocabulary for it.
