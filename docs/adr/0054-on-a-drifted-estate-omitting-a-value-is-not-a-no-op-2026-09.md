# 0054. On a drifted estate, omitting a value is not a no-op (2026-09-07)

**Status:** accepted.

**Decision.** On an estate whose live objects differ from the last render, "change nothing here" cannot be said by leaving
a value empty. Split a deploy by what the render owns, not by what the values mention, and move a value's consumer and
its provider together or not at all.

**Why.** Emptying a value is a change relative to the drift, and it can change a different object than the one it names.
Two store access keys were left empty to hold a change back. The job that seeds the secret store then rewrote it without
the matching secrets, while the Deployments still carried a hand-patched field that asked for them: Helm patches only
fields that changed between releases, so it never removed one it had not rendered. Both services crash-looped.

They failed closed, and a rolling update kept the old pods serving until the new ones were ready, which made this a
visible failed upgrade instead of an outage.

**A rename reaches every image its changed files are built into.** One route rename bumped the producer's image and not
the router's, and both the old and the new path answered 404 while every pod was ready. Map changed source paths to
images before a deploy.
