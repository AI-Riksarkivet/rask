# 0194. The dev estate's release values are composed from git alone (2026-11-07)

**Status:** accepted, amended by [ADR 0196](0196-an-install-from-git-converges-under-argo-cd.md): the image pins are committed.

## Context

An upgrade that feeds the live release's values back into itself carries forward whatever was once set by hand, so the estate is
not what git declares and no reconciler re-applying the repository can converge it. A values schema that admits any key cannot
tell a typo or a removed seam from a setting.

## Decision

- **`make k3s-up` composes the release's values from git's files and derived flags, and reads nothing back from the release.**
  Every upgrade passes `--reset-values`, `deploy/values-local.yaml`, where its images come from, the pins file, and three derived
  values: the issuer, the vended store endpoint and the estate admin.
- **Image tags come from the pins file alone,** `deploy/values-live-pins.yaml`, which `make k3s-pins` writes. An install from the
  registry is refused when the file pins no tag for an image the release renders.
- **The estate admin is derived** from the Dex fixture's own values. The composition is refused when it, or the vended endpoint,
  comes out empty.
- **`make k3s-values` prints the composition** through a server dry run, which writes nothing.
- **The values schema refuses an undeclared top-level key**, and a pin for an image the chart does not render.

## Consequences

- After an upgrade, the release's values equal what `make k3s-values` prints. A value set by hand on the release is dropped by the
  next `make k3s-up`.
- A client's values reach the dev estate only from its own repository, as an extra values file.
- A values file carrying a removed or misspelt top-level key fails the render instead of passing silently.
- A deploy from the dev registry names the build's tag first (`make k3s-pins TAGS=…`).

## Considered options

- **Feed the live values back and prune the dead keys by hand:** an install from git would miss that step, and the next value set
  by hand would drift the same way.
- **`--reuse-values`:** the same thing under another name. It also keeps an old key while a renamed one deploys at its default.
