# 0232. A request no door can read is 400 at every door (2026-12-06)

**Status:** accepted. Amends [ADR 0226](0226-every-lakehouse-door-answers-the-specs-error-response.md) §7.

## Context

A body or a parameter that fails validation carries the spec's code 13. At 400 on the spec's operations and at 422, the framework's
default, on the catalog's own, a client that dispatches on the code meets one condition at two statuses.

| Reference | A request that fails validation |
| --- | --- |
| `lance_docs/ns_catalog/spec.yaml` | 400, code 13; the document holds no 422 |
| Iceberg REST specification | 400; 422 only for a property named in both `removals` and `updates` |
| Polaris, Gravitino | 400 on every API |
| Lakekeeper | 400 for malformed JSON, 422 for a wrong type or a missing field: its web framework's default |
| RFC 9110, RFC 9457 | either status is allowed |

A query parameter a door does not define is dropped unread by the framework, so `describe?version=3` would answer 200 for the latest
version.

## Decision

- **Every door answers 400** with code 13 and the body's `errors` list. The published document declares that 400 on every operation
  that takes a body or a parameter, and no operation declares a 422.
- **A query parameter a door does not define is refused the same way**, naming the parameter and the ones the door takes. A pin read
  as absent is a wrong answer at 200.
- **What the spec puts in a body rides the body only.** `describe` takes the spec's three query parameters and `index/list` none.

## Consequences

- One code arrives at one status, on the spec's operations and the catalog's own alike.
- A 400 from a management door is a validation failure when its body carries `errors`, and a refusal the door raised itself when it
  does not.
- `describe`'s body stays optional, where the spec marks it required.
