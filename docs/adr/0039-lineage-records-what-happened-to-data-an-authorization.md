# 0039. Lineage records what happened to DATA; an authorization denial is not a data event (2026-08-16)

**Status:** accepted.

**Decision.** Lineage answers what happened to a dataset and who produced it. The control lane answers what changed for a
person. Metrics answer how often something is happening. A fact that names a principal and touches no data is never
lineage, so a job refused by OpenFGA emits no OpenLineage `FAIL`: the refusal is counted and logged.

**Rationale.** An OpenLineage `RunEvent` describes a run of a job over datasets, and `FAIL` asserts that producing a
dataset was attempted and failed. A refused job read nothing and wrote nothing. A `FAIL` for it is provenance for
something that did not happen, and it degrades every later answer to "where did version 7 come from". A gap in provenance
can be recovered; fiction in it cannot.

A refusal is also a steady state. A principal with no grant would emit a `FAIL` on every trigger, for ever, and turn
provenance into an alert stream. A repeating condition is a metric: bounded, cheap and alertable.

That a person's work was stopped for want of a grant is a governance fact about a principal. Where someone should hear of
it, it is a control event that names them.
