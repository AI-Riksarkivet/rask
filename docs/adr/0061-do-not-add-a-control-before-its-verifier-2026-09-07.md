# 0061. Do not add a control before its verifier (2026-09-07)

**Status:** accepted.

**Decision.** A control needs its enforcement point named before it is built. Ask what would refuse the thing the control
exists to catch. If the answer is nothing, the work is to build the refusal, not the artifact it would inspect.

**Why.** An image signature that no admission check reads is created, pushed and verified by nothing. It is worse than no
signature, because a person who later asks whether the images are signed is told yes. Signing is a question of who holds
the key and what refuses an unsigned image, not a step in a build.

An SBOM is separate from that. It gives someone downstream a manifest to scan without rebuilding the image, and is judged
on that use.
