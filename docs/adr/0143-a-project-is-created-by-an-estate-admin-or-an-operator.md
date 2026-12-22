# 0143. A project is created by an estate admin or an operator (2026-10-10)

**Status:** accepted, amended by
[ADR 0235](0235-the-rask-operator-declares-projects-warehouses-roles-and-grants-as-kubernetes-resources.md): the operator
declares a project under a verb of its own, `can_declare_projects`, and `can_create_project` is the estate admin's alone.

## Context

The Lance namespace spec has no project level, so who may create one is rask's authorization policy and not a format
question. A project made at its door makes its creator the admin, and therefore the owner of every warehouse under it,
and a warehouse create provisions a bucket.

## Decision

- The create door asks `can_create_project` on the estate root, which an estate admin holds. No door reuses a verb meant
  for something else, such as watching the event feed.
- A project declared from git is made by the declaring identity, which gains no event feed and no storage access from it.

## Consequences

Self-service tenant creation is not offered.
