# 0232. A request no door can read is 400 at every door (2026-12-06)

**Status:** accepted. Source: the owner's decision of 2026-12-06 ("400 everywhere"), taken on a reading of
`lance_docs/ns_catalog/spec.yaml` and of Lakekeeper, Polaris, Gravitino and the Iceberg REST specification from source.
Amends ADR 0226 §7, which published a rask-only operation's 422.

## Context

A body or a parameter that fails validation carried the spec's code 13 (`InvalidInput`) at two statuses: 400 on the 54
operations of the Lance Namespace specification and 422, FastAPI's default, on the catalog's 126 own operations. A client
that dispatches on the code met one condition at two statuses.

What the references answer, each read from source on 2026-12-06:

| Reference | A request that fails validation |
| --- | --- |
| `lance_docs/ns_catalog/spec.yaml` | 400 (`BadRequestErrorResponse`), code 13; the document holds no 422 |
| Iceberg REST specification | 400: "an unexpected request body format or other forms of request validation failure"; 422 once, for a property named in both `removals` and `updates` |
| Polaris (`113cbf188`) | 400 from its constraint-violation and JSON mappers; its management specification declares 400 and no 422 |
| Gravitino (`4b6a83448`) | 400 on its own API, its Iceberg server and its Lance REST server (`LanceExceptionMapper`) |
| Lakekeeper (`b56846715`) | 400 for malformed JSON and 422 for a wrong type or a missing field, on both its APIs: its web framework's default, which it does not override; every check it wrote itself answers 400 |
| RFC 9110, RFC 9457 | either status is allowed; RFC 9457's own example of a field that fails validation is a 422 |

## Decision

`lakehouse.problems.ns_errors.handle_validation_error` answers 400 at every door: the problem body with code 13 and its
`errors` list, unchanged. The published document declares that 400 on every operation that takes a body or a parameter,
and no operation declares a 422.

## Consequences

- One code arrives at one status, on the spec's operations and the catalog's own alike.
- A client that read a 422 from a management door reads a 400. The console read it in two places; a client in a
  repository of its own changes there.
- A 400 from a management door is a validation failure when its body carries `errors`, and a refusal the door raised
  itself (`InvalidInputError`) when it does not.
