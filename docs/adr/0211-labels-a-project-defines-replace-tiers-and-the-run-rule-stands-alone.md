# 0211. Labels a project defines replace tiers, and the run rule stands alone (2026-11-15)

**Status:** accepted, amended by
[ADR 0227](0227-a-describer-sees-without-reading-and-a-modifier-runs-the-lifecycle-without-granting.md) (a modifier attaches labels as
an owner does). It takes the tier out of C8 of [ADR 0156](0156-the-audit-grilling-amends-0155.md).

## Context

A fixed vocabulary of tiers (`bronze`, `silver`, `gold`) puts one layering pattern on every user and ties a real guarantee to it:
that a write into derived data names its run and its inputs. Neither Lance nor lance-namespace has tiers. The spec keeps free-form
`properties` on a namespace (`lance_docs/ns_catalog/spec.yaml`).

## Decision

1. **The platform has no tier.** A namespace create naming `rask.tier` is refused 400, and nothing reads a tier from a property or
   a name.
2. **The run rule is an opt-in namespace property**, `rask.requires_run`, whose only value is `"true"`.
   - The namespace's project admin declares it at create, or the estate admin where no project owns the namespace. Taking it back
     asks the same admin.
   - It binds every namespace beneath the one that declares it.
   - Under it, a write that adds data names its run and its inputs: in the spec's Context headers at a catalog door, in the
     `rask.*` transaction properties at `version/create`. `update`, `add_columns` and `register` are refused 406, and so is a
     rename in from a namespace that is not under the rule.
3. **A project defines its labels.**
   - A **definition** is its project admin's. It has a name, a scope (`namespace`, `table`), a kind (a marker, free text, or
     enumerated with allowed values) and a description. Its scope and allowed values only grow and its kind never changes, so every
     attached label stays valid. It cannot be deleted while a standing object carries it.
   - An **attachment** is the object's owner's or modifier's (`can_label`), and its value is judged against the definition.
   - **A label grants and refuses nothing.** No door reads one to decide.
4. **The console shows and filters by labels.**

## Consequences

- A project that wants bronze, silver and gold defines an enumerated label for them. One that wants the run guarantee declares the
  run rule on the namespaces its derived data lands in.
- A label ends with its object and with its definition, and an object restored from the trash comes back without a label whose
  definition was deleted meanwhile.
- A namespace's label is not its tables' label, so a sweep for completeness reads the namespaces too.

## Not taken

- **Labels on warehouses and columns.** A project's warehouse is the project's own tenancy, and a column already carries a
  classification, which does authorize.
- **Delegating who may apply one definition.** The object's owner applies any label of its project.
