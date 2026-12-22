# 0159. A table writer writes every branch of it (2026-10-12)

**Status:** accepted for D3. The principal key (D5) is
[ADR 0208](0208-a-person-is-named-by-their-issuer-and-subject-at-any-openid-provider.md)'s. The rungs of the ref doors are
[ADR 0227](0227-a-describer-sees-without-reading-and-a-modifier-runs-the-lifecycle-without-granting.md)'s and ADR 0212's:
a modifier creates and deletes branches and restores, and a tagger tags.

## Decision

**D3, branch writes.** A table's writer (`can_write_data`) writes every branch of that table. Creating or deleting a
branch and restoring a version ask a higher rung.

In `lance_docs/ns_catalog/spec.yaml` a branch is a parameter of a table operation, not an object with its own creator, so
it carries no authorization of its own and the model has no branch object.
