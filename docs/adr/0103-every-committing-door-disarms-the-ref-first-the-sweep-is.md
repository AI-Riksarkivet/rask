# 0103. Every committing door disarms the ref first; the sweep is the backstop (LH-245, 2026-10-05)

**Status:** accepted.

**Problem.** An ordinary append must never delete a version ([ADR 0102](0102-the-sweep-is-the-one-reclaimer-lance-s-commit-path-auto.md)).
Leaving the keys that arm Lance's auto-cleanup until maintenance's next pass reaches the table does not meet that: a table
waited 45 minutes for its pass, and three appends in between deleted two versions.

**Decision.**

- **No door can arm a table.** Create, declare, register, update and the namespace doors refuse `lance.auto_cleanup.*`
  400, and so does `version/create` for a manifest that carries it.
- **Every catalog door that commits removes the keys first**, from the ref it commits on, in a config-only commit made
  only when a key is present. An erasure does it on main and on every branch.
- **Restore refuses a version whose config carries the keys**, because its own commit brings them back and nothing can
  precede it.
- **Maintenance's pass is the backstop** for a table nobody commits to.

**Why this order works.** Lance's hook reads the config of the manifest a commit produces. A commit that removes the keys
therefore deletes nothing, and neither does an append through a handle opened before it, which rebases onto the disarmed
manifest.

**Alternative.** Skipping the cleanup per write. pylance's Python writers take no such option.
