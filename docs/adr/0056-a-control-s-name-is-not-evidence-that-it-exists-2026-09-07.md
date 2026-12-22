# 0056. A control's NAME is not evidence that it exists (2026-09-07)

**Status:** accepted.

**Decision.** Verify a control where its value lands, not where its name appears. For a credential that is the request on
the wire, for an environment variable the settings field that binds it, for a log field the record, for provenance the
artifact.

**Why.** Three findings were wrong in this one way, and one command settled each:

- a variable naming a scoped credential sat on live Deployments and was quoted as proof the credential was in use, while
  no service read it;
- audit records were said to carry no trace id, because no call site passes one, while a filter on the root log handler
  stamps every record;
- a build function named `provenance()` emitted three image labels and no attestation.

A search for a name produces a count, and the count is what gets scheduled as work. Measure the finding before scheduling
it.
