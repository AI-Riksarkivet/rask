# 0227. A describer sees without reading, and a modifier runs the lifecycle without granting (2026-11-23)

**Status:** accepted.

## Context

A ladder of owner, writer and reader leaves two needs without a rung:

- **Seeing without reading.** A data steward or a discovery page could not see that a table exists without the right to read its
  rows.
- **The lifecycle without grant authority.** Drop, protection, restore, rename, the refs, retention, erasure, labels and the data
  contract asked `owner`, which outside managed access also grants. A pipeline that retires or restores tables had to hold the
  authority to hand out access.

## Decision

The ladder is **owner > modifier > writer > reader > describer**. Each rung holds the ones below it and is a stored relation with an
`_effective` twin.

Beside it, a warehouse and a namespace have a **`creator`** rung, which every writer holds. A creator creates tables and namespaces
there and beneath, and sees those containers. The rung alone reads, writes and shows no table. The catalog makes a person the owner
of what they create; a machine owns nothing it creates, and the project's admins own it through the parent.

Registering existing storage is not creating: the files may lie anywhere in the warehouse's bucket, so a right on one namespace does
not cover them. `RegisterTable` asks `can_register_table` twice: on the parent, which its `modifier` holds, and on the warehouse,
which a **`registrar`** of the warehouse or a `modifier` of it holds. `registrar` is stored on a warehouse only, shows nothing and
does nothing by itself. A refusal on either never tells whether files lie at the location.

1. **`describer` sees.** `can_get_metadata` reads it on a table, a namespace and a warehouse, and listings filter on it. A describer
   gets the describe answer everyone gets, the storage path included, and no credential. Reading a row, a blob or a change feed, and
   being vended a credential, stay the reader's.
   - A describer refused a table's data is told 403, since its own listing shows the table. A caller who cannot see the table is told
     it is absent.
   - Two things it does not get, because each is data: the `predicate` of a delete or an update in the commit history, which names
     row values, and standing to name the table as a commit's input, which asks `can_read_data`.
2. **`modifier` runs the lifecycle: all but granting.** It does everything an owner does to an object except giving or taking access,
   seeing who holds it, and classifying (5). It also writes and reads, because replacing or restoring a table already changes its
   rows. Moving a table into another namespace still asks grant authority beside the drop's rung.
   - Two acts are the warehouse owner's alone, so neither a modifier nor a table's own owner has them: skipping the recovery window of
     a drop (`can_skip_recovery_window`), and forcing a cascade over a protected descendant (`can_override_descendant_protection`).
3. **Grant authority is untouched.** The two rungs are handed out as the others are. The doors that disclose who holds access ask a
   verb of their own, `can_review_access` (`owner_effective or manage_grants`), which a modifier never has.
4. **Both are grantable on a project**, where one grant covers every warehouse of the project, later ones included. The project's
   admins hand them out, since an admin already owns every warehouse. Membership gives neither. A warehouse's managed access governs
   who may grant beneath it, not what a grant from above reaches.
5. **`classifier` and `tagger` do not include seeing.** A steward who labels and looks holds two grants, which the console offers as
   one choice. Classifying stays the classifier's and the owner's: removing a classification reopens raw vending of the column, which
   changes who may read it.

## Consequences

- "Hands out nothing" is about grants, not bytes. A modifier of a table who is also a modifier of a namespace and a registrar of its
  warehouse can deregister the table and register the same location there as a table it owns. The new table has a new uuid and none
  of the old one's grants.
- A new `can_*` that means "sees" reads `describer_effective`, one that means "lifecycle" reads `modifier_effective`, and none reads
  a bare rung.

## Considered options

- **Every rung grantable on a project:** it would let project-wide read be given alone.
- **Whoever may grant a rung also lists who holds access:** only an owner or a holder of `manage_grants` does, so a modifier never
  sees it.
