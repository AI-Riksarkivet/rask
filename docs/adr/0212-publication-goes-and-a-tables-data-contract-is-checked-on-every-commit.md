# 0212. The catalog publishes nothing, and a table's data contract is checked on every commit (2026-11-16)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md): a contract is a row of the
catalog's database. It takes C1, and the reserved column of C9, out of
[ADR 0156](0156-the-audit-grilling-amends-0155.md).

## Context

A promotion workflow in the catalog (a gate per project, a publish door, review holds) fixes one publication pattern on every
user. Lance has no publish, gate or promotion. It has a tag, a user-named pointer to a version, and a tagged version is exempt from
cleanup (`lance_docs/lance/guide/tags_and_branches.md`).

What consumers of a table need from the catalog is that a commit cannot drop, rename or retype a column they rely on. The Open Data
Contract Standard (ODCS v3) is the open format for stating that.

## Decision

1. **The catalog serves no gate, publish or promotion** (owner: "Pure: remove publication").
2. **Marking a version ready is the user's.** A pipeline tags the version it vetted, under a name it chooses, through the spec's tag
   doors, and its readers open that tag. The catalog reserves only the names of the tags it writes itself. The `tagger` rung lets a
   pipeline tag without owning.
3. **A table holds a data contract its owner sets** (`POST /management/v1/table/{id}/contract/{set,describe,delete}`).
   - The document is a strict subset of ODCS v3, and any other field is refused 400.
   - **No promise nobody keeps:** a quality rule, an SLA, or `unique` on a column that is no primary key is refused 406, since the
     catalog scans no data and runs no timer.
   - The table meets the contract when it is set, on main and every branch, or the set is refused 409 code 19.
   - A contract that takes back what the standing one promises needs a higher major version, and any change a higher version.
4. **The contract is checked on every commit, and nowhere else.** A commit that drops, renames, retypes or loosens a contracted
   column is refused 409 code 19, naming the column and the contract's version. Additive changes pass. A commit is refused only for
   a violation it introduces, so no table is frozen by a state its writers did not make.
5. **The platform names no column of a table's.** A column a consumer relies on is held by the contract.

## Consequences

- A stock client cannot bypass the contract, since its commit passes the same check at `version/create`.
- A record that is there and cannot be read as a contract refuses every commit, because it may be the contract the commit breaks.
  Its owner replaces or deletes it.

## Considered options

- **A publish door without holds:** a reserved tag, and a second way to say what a tag already says.
- **Quality and freshness rules:** they need a data scan and a clock. A pipeline that vets its data tags the version it vetted.
- **A contract set from the properties door or at create:** a door of its own makes the audit trail name the act.
