# 0213. A project's administrators are everyone its admin reaches through its roles (2026-11-16)

**Status:** accepted.

## Context

A role's assignees may be people and other roles, and a project's `admin` may be held by a role. A guard that reads only direct
tuples is wrong both ways: filling a role nested beneath the one holding `admin` makes an administrator unseen, and emptying it
leaves a project whose `admin` reaches nobody.

OpenFGA resolves a nested userset when it answers a check, and offers no constraint on the resulting set, so a floor on it is the
application's.

## Decision

1. **Who administers a project is every person its `admin` tuples reach**, directly or through roles nested to any depth.
2. **A removal that leaves a project's `admin` reaching no person is refused** 409 code 14, whichever door asks. A removal that
   takes nothing the `admin` passes through is not judged.
3. **While a project's `admin` reaches a role, filling, emptying or ending that role asks `can_grant_admin`** on the project. A
   refusal answers the role's 404.
4. **Every such change is one write that moves the project's `admin_revision`.** The store refuses the write whole once another
   change committed after the read it was judged on, and the loser reads again. A role assignment is arbitrated too, because it can
   change whether a role is beneath an `admin`.
5. **A read that fails refuses the change** 503: the analysis never answers on a partial graph.

## Consequences

- Each role assignment and removal reads its project's whole administration, so two changes to one project's roles take turns.
- A project already left with an `admin` that reaches nobody refuses further removals from that chain until an admin is granted.
- The estate admin's raw tuple editor writes past the arbitration, as it writes past every door. It still refuses a role on
  an object of another project, a role whose `project` would become another, and a grant on an object that does not exist: a
  project's own security admin fills its roles and passes their grants on, so one such tuple hands another tenant, or the
  estate, to people the estate admin never named, and a grant on an absent object waits for whatever takes that id.

## Considered options

- **Refuse a role nested beneath an admin role:** it removes a shape the model allows and projects may already hold.
- **Answer 409 to a security admin who empties a nested admin role:** the role holding `admin` answers that caller 404 for want of
  `can_grant_admin`, and a nested role answers the same.
- **A model change:** no relation expresses "at least one person".
