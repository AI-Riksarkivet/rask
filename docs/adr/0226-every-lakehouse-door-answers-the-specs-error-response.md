# 0226. Every lakehouse door answers the spec's ErrorResponse (2026-11-22)

**Status:** accepted, amended by [ADR 0232](0232-a-request-no-door-can-read-is-400-at-every-door.md) (§7: a request that fails
validation is 400 everywhere) and by
[ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md) (§3: the relay went with the lineage
service).

## Context

Two exception families, one answering the spec's `ErrorResponse` with its `code` and one answering a body of its own without one,
give a client two shapes to read for the same condition. The second also let a 5xx name an internal address or a token's path. The
spec requires `code` (`lance_docs/ns_catalog/spec.yaml`). Owner: "every failure uses the one format with the Lance failure number".

## Decision

1. **The `lance_namespace` hierarchy is the one exception family at every door**, with one set of handlers
   (`install_problem_handlers`) and one body (`envelope.problem_body`).
2. **A rask error that needs a name of its own subclasses the spec class whose code it answers.** The issuer mirror therefore answers
   503 and not 502: the spec's error table has no 502, and one code rides one status. The mirror logs the issuer's URL and answer
   before it raises.
3. **The lineage service's relay of the catalog's refusals** is gone with that service.
4. **One redaction rule.** Every 5xx `detail` is `Internal Server Error`, whatever class raised it, and the message reaches the log
   only.
5. **One carrier for extension members**, `ns_errors.ProblemExtensions`. The envelope leaves out any that names a member it owns.
6. **`Retry-After` rides built responses only.** No raised error carries a header. A refusal that says when to come back is built
   through `envelope.problem_response`, or `envelope.send_problem` in a pure-ASGI layer.
7. **The published document says what every door answers.** Every operation of `docs/catalog-openapi.json` declares a `default` naming
   `ProblemDetails`.
8. **The probes are not error bodies.** `/readyz` and `/livez` answer their own models at 503, which the kubelet reads by status.

## Consequences

- A client dispatches on one field at every door, the spec's and rask's own.
- A 5xx tells its caller nothing about the cause. The log does.
