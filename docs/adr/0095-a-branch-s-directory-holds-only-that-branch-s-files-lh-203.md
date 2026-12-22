# 0095. A branch's directory holds only that branch's files (LH-203, 2026-10-05)

**Status:** accepted.

**Problem.** The format joins a branch's name onto `tree/` as it stands and allows `/` and `_` in it
(`lance_docs/lance/format/table/branch_tag.md` § Branch Name, § Branch Dataset Layout). So `a/b` lies inside `tree/a/`, and
`a/_versions` is branch `a`'s own version directory. Lance treats whatever lies under a branch's directory as that
branch's: a reclaim of `a` deletes manifests of `a/_versions`, and deleting `a/_versions` deletes `a`'s whole history.

**Decision.** That a branch's directory holds only its own files is rask's rule, kept in
`lakehouse.lancekit.branch_layout`.

- Create refuses 400 a segment that is a layout name (`_versions`, `data`, `tree` and the rest). It refuses 409 a name that
  is a `/`-prefix of an existing branch or has one: the name is well formed, and the table's state refuses it.
- A branch's write vend grants its own file directories, not `tree/<b>/*`.
- Delete goes through the branches nested inside the named one, deepest first. A branch inside another's file directories
  is refused 409, because Lance would delete the parent's files with it. A branch outside the set that forked from a
  member of it refuses the whole delete before anything is removed.
- Every reclaim refuses a branch with another inside it. Create prevents such a pair, so only a table that predates the
  rule has one.

**Alternative.** Refusing to delete a branch that has others inside it. It leaves such a pair undeletable by either name.
