# 0124. Chart unification: one control plane each, one object store, every hook pod labelled (P4, 2026-07-24)

**Status:** accepted, amended by [ADR 0153](0153-the-app-chart-is-the-product.md): operators, the bus and the object
store are prerequisites, so the chart carries none of them and the rules below apply to what it still renders.

## Context

Two control planes for one concern, or two templates rendering one object name, each fail silently. So does a pod no
network policy selects: the default-deny policies select pods by component label, and a hook pod without the label
reaches nothing, which wedges an install before a bucket exists.

## Decision

- **Every Job and CronJob pod template carries an explicit component label.** `scripts/prod_render_check.sh` fails the
  render on one without it.
- **No object name renders from two templates**, under any values.
- **The product chart mounts no hostPath.**
