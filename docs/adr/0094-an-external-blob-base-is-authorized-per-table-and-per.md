# 0094. An external blob base is authorized per table and per object, and no vend grants one (LH-209, 2026-10-05)

**Status:** accepted.

**Problem.** An external blob is a pointer to bytes outside the table. If every table may use every approved base, any
create can name another tenant's object and read it back through the catalog, and every read credential reaches the whole
base.

**Decision.**

- **A create names the one external base it wants**, in the `external_blob_base` query parameter. A create that names none
  registers none, and a pointer in its rows is refused. The base must lie inside an entry of `LANCE_EXTERNAL_BLOB_BASES`
  approved for the table's warehouse, and must not overlap storage the catalog governs.
- **Confining the base confines the pointers.** A pointer has to map to a registered base and is resolved relative to it
  (`lance_docs/lance/format/table/blob.md` § External Resolution), and the catalog never sets
  `allow_external_blob_outside_bases`. So no pointer is checked on its own.
- **No vended credential covers an external base.** The table is still vended directly, and external bytes are read through
  the blob door.
- **The read side applies the same rule.** A holder of a write credential can add a base to the manifest by itself, so
  every door that opens or vends a table judges its declared bases against the record the catalog keeps, and refuses one
  that no door admitted.

The base is a query parameter because a create's body is an Arrow stream whose schema metadata becomes the table's, and
`rask.*` there is the platform's.

**Alternative.** Resolving each pointer to its owning table and checking `can_read_data` on it. A base that cannot overlap
governed storage makes that check vacuous. An approved base is the operator's statement that it holds external sources
and not tenant bytes.
