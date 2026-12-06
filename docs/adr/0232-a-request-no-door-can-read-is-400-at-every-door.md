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

A query parameter a door does not define is refused the same way: 400, code 13, naming the parameter and the ones the
door takes (`catalog.api.authz.request_reads`, the router's shape rung, read off each route's own declaration). The
framework drops an undeclared parameter unread, so `describe?version=3` answered 200 for the latest version. With the
refusal in place the query forms of `version`, `tag`, `vend_credentials` and `branch` on `describe`, and of `limit`,
`page_token` and `branch` on `index/list`, are removed: the spec gives `describe` three query parameters
(`with_table_uri`, `load_detailed_metadata`, `check_declared`) and `index/list` none, and the rest ride the body.
Lakekeeper, Polaris and Gravitino ignore an unknown query parameter, as their frameworks do; rask refuses it because a
pin read as absent is a wrong answer at 200.

## Consequences

- One code arrives at one status, on the spec's operations and the catalog's own alike.
- A client that read a 422 from a management door reads a 400. The console read it in two places; a client in a
  repository of its own changes there.
- A caller that sent a pin or a page size in the query of those two doors sends it in the body. `describe`'s body
  stays optional, where the spec marks it required.
- A 400 from a management door is a validation failure when its body carries `errors`, and a refusal the door raised
  itself (`InvalidInputError`) when it does not.
