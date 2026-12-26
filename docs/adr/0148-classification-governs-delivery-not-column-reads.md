# 0148. Classification governs delivery, not column reads (2026-10-10)

**Status:** accepted.

## Context

Neither the Lance format nor the namespace spec defines a column-level read control. A vended credential's unit is an
object, and which columns share a data file depends on the table's write history, so no session policy can express "this
prefix except that column". The spec's data operations are the server-mediated alternative to a vended credential
(`lance_docs/ns_catalog/spec.yaml`).

## Decision

- `can_read_data` reads every column. A column carrying `rask.classification` decides only how bytes leave the store:
  through the catalog's data operations, never by a vended credential. The vend answers `server_mediated`.
- Refusing to vend for a classified table when the caller sets `vend_credentials=true` deviates from the spec's SHOULD.
  The deviation is deliberate, and the refusal states it. The answer names the store without a key.
- The data doors do not mask the column.

## Consequences

No column-level read control exists. One would need a surface that covers query, filter and full text, the plan doors,
describe-index and queries with `with_row_id`.
