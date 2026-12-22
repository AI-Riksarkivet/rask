# 0031. control-events — fail-open emit contract

**Status:** accepted, amended by [ADR 0205](0205-a-changes-announcements-are-filed-before-it-and-a-failed-doors-are-finished.md)
and [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md): the catalog's event is a row it owes and relays
until the bus takes it, no longer a publish attempted once after the change.

**Decision.** An event is a refresh hint, never authoritative data. A reader that receives one reads the state again
through the normal governed doors, so the feed discloses no more than its reader may already see, and a duplicated or late
event costs one redundant or delayed read. The audit trail is the durable record of who changed what. The actor an event
names is the verified OIDC subject, never one the caller asserts. A change that did not happen is never announced, and a
bus that is down fails no change.

**Rationale.** Eventing must not be able to fail a mutation. That holds because nothing that matters is only in the
stream: compliance reads the audit trail, and state is read from the catalog.
