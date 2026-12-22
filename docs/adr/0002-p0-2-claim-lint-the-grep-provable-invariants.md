# 0002. P0.2 — claim-lint (the grep-provable invariants)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (the outbox one of
the invariants guarded is gone: an event owed is a row).

**Decision.** A bug class that has recurred is pinned as a mechanical test over every similar case, run in CI. The ones
the chart can show are in `tests/chart/test_invariants.py` and are judged on the rendered manifests: every first-party
Deployment is hardened, no workload is given one environment variable twice, and a values key the chart does not declare
fails the render.

**Rationale.** Each such class was violated silently before a test covered it. A value set on a key that does not exist,
for one, makes an unconfigured stack look configured. Testing every similar case at once keeps the next one from
entering beside the fixed one.
