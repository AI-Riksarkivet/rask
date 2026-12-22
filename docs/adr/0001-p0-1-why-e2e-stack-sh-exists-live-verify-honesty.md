# 0001. P0.1 — why e2e_stack.sh exists (live-verify honesty)

**Status:** accepted.

**Decision.** CI boots a real kind stack and runs the e2e suites against it through `scripts/e2e_stack.sh`, and the
runner fails if any test skips. A condition that no test and no live assertion with a durable artifact proves is a
claim, not a condition.

**Rationale.** A suite run by hand from a terminal proves nothing about the next commit, and a CI job that has never
been green proves nothing at all. A skip is the same failure with a green tick: a suite whose environment variable is
misnamed skips itself, and the run then reports success over tests that never ran.
