# 0021. Gateway checks — where auth lives (2026-07-23)

**Status:** accepted, amended by [ADR 0165](0165-the-edge-is-the-platforms-gateway-api.md) (the edge is the platform's
Gateway).

**Decision.** The gateway authorizes nothing, ever, and authenticates nobody today. The identity provider issues JWTs and
every service verifies their signatures itself against the cached JWKS. The service that owns an object resolves it to
its canonical id, from the path, the body or the query, and asks OpenFGA. An edge that filters JWTs or limits rates in
front of the public API is allowed as a cheap pre-check: it is configuration only, and the services keep verifying.

**Rationale.** Enforcement belongs where the object is known. A check needs a user, a relation and a canonical object id,
and only the owning service can produce the id: it splits the delimiter, reads the body, parses the plan, where a gateway
sees an opaque string. OpenFGA's guidance says the same, with the gateway an optional coarse layer, and Lakekeeper has no
authorizing gateway. Changing the gateway product therefore moves routing objects and no line of authorization.
