# 0032. P3b — alerting: rule logic proven hermetically; the live transport is a drill

**Status:** accepted, amended by [ADR 0153](0153-the-app-chart-is-the-product.md) (the evaluator and the receiver are the
platform's; rask ships the rules).

**Decision.** The alert rules are `deploy/alerting/rules.yml`, and three proofs cover three failures:

- `make alert-rules-check` runs `promtool test rules` over `deploy/alerting/rules_test.yml`, which shows each rule firing
  on synthetic series. It needs no cluster and runs in CI.
- `make alert-rules-drill` replays every rule against a real GreptimeDB, whose PromQL is not Prometheus's.
- A page reaching a person through a real receiver is the platform's acceptance step. Nothing here claims it.

**Rationale.** A rule can render and parse while its PromQL never trips, and that is the part that regresses silently, so
it is pinned in CI. The part that needs a real cluster and a real paging endpoint is a named step instead of a pretended
green.
