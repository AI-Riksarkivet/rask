# 0070. Four owner answers, and the reference implementation that unblocked three of them (owner, 2026-09-21)

**Status:** accepted, amended by [ADR 0225](0225-a-classifier-labels-a-tables-columns-without-holding-its-write-rights.md)
(classifying a column needs no write right on its table).

## The FGA model shape is a port

**Decision.** The authorization model takes its shape from Lakekeeper's. Existing tuples are no reason to keep an old
shape: old relations are deleted and new ones made.

| Question | What the reference model does |
| --- | --- |
| an estate type, or a warehouse as root | a top type (`server`) above projects; rask's is `estate` |
| a machine identity | a relation on the top type (`operator`), never a principal type; `type user` carries no relations |
| security, data and role administration | separate relations on `project`, each `[user, role#assignee] or <stronger>` |
| protection and drop | one tier for both |
| classifying a column | no `column` type; a tag type with an `apply` rung per tag, "Independent of `modify` (separation of duties: classify without holding data/DDL rights)" |
| governance per branch | no branch type; a version ref is not an authorization object |

**A role has owners of its own.** `owner` on `role` is stored, given to the person who makes the role, and opens
`can_manage_assignees` and `can_read` alone: describing the role, deleting it and saying who else owns it stay with the
project's `security_admin`. It takes `[user]` and never `role#assignee`, since an owner decides who is in the role, and
ownership reached through a role could be handed on by filling it. An owner of a role that holds `member` or a rung on
data decides who gets that rung through it. The line is the three rungs only a project's admin grants: a role that holds
`admin`, `security_admin` or `role_creator` on a project, itself or through a role it is in at any depth, is filled only
by who holds `can_grant_admin`, `can_grant_security_admin` or `can_grant_role_creator` there, or whoever may fill it
would make another. Taking somebody out asks only for `admin`, since a security admin may revoke the other two.

Three devices are what the port is for:

- **The `_effective` twin.** Each rung is two relations: the bare name, which grants are written to and listed from, and
  `_effective`, which adds the rungs that imply it and what flows down from the parent. Actions read the twin, so two
  actions can share a tier and stay two actions.
- **`visible_below`.** A recursion that only goes down, so a listing is filtered without a descendant asking its parent
  again.
- **Granting may be delegated, revoking may not.** "Taking a privilege back is administration, never delegation."

## The secrets rule is an outcome, not a mechanism

**Decision.** The question is whether a workload holds a secret or a reference it exchanges when it needs one, not which
Kubernetes field delivers it. In the owner's words: "my only concern is harden[ed] process regarding secret handling and
that we do zero trust idiomatic and best practices as well cloud native right way."

## A catalog change that no job performed is a `DatasetEvent`

**Decision.** DDL is announced as OpenLineage's `DatasetEvent`, not as a `RunEvent`.

**Why.** The spec defines it as "A Dataset sent within static metadata events" and forbids `job` and `run` on it. The cost
is that a standard consumer may show it thinly: Marquez stores the event, and marks static lineage as not yet supported.
