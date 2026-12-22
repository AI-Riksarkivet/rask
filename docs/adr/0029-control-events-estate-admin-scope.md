# 0029. control-events — estate-admin scope

**Status:** accepted.

**Decision.** `GET /management/v1/events` asks `can_observe_events` on the estate's fixed root object
(`settings.fga_root_object`), an owner-tier privilege. A project admin gets 403, and a client treats that 403 as final.
A poll that delivers events or a reset is audited (`event_stream_opened`); an empty one is not, so a console polling every
5 s does not flood the audit trail.

**Rationale.** The control stream holds every project's governance changes with no partition per tenant, so the scope of
the authorization has to equal the scope of the data. A check on a project the caller names would let any project admin
read the whole estate.

The cost is that live refresh is for estate admins only: a person whose own access just changed is not refreshed.
