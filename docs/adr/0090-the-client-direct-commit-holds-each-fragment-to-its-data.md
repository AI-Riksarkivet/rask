# 0090. The client-direct commit holds each fragment to its data files (LH-211, 2026-10-05)

**Status:** accepted, amended by [ADR 0157](0157-stock-clients-commit-through-managed-versioning.md) (the checks guard
`CreateTableVersion`, the door a stock client commits through).

**Problem.** A client that writes its data files directly describes them itself, and Lance's commit trusts what it says. On
pylance 12.0.0 each of these committed: a false size or row count, a file at another format version than it declares, a
file listed twice, permuted or unknown field ids, a missing blob sidecar, a file the table already held (which brought a
deleted row back), and an external blob naming any object by absolute URI, which the catalog then served.

**Decision.** The description is a claim and the data file is the authority (`catalog.services.client_fragments`):

- A fragment carries only bare paths, each field id once and each file once, no file the table already holds, and nothing
  Lance assigns itself.
- Each added file's footer must agree with the declaration: its row count, its format version, and its columns by name and
  type under the table's field ids. A footer names the columns as they were when its writer opened the table, so where
  another commit has renamed or dropped one since, the names are paired with the ids of an earlier version: from the one
  the transaction reads, at most 100 back. An `Update` states the version it was rebased onto and never the one its
  writer opened (pylance 15.0.0), which is why the search goes back. An id the table still has must have the type and
  place it had there, and Lance skips one it no longer has. A client gains nothing by naming another version: the names
  are its own words, and the id's type decides how the values are read. A file may hold some of a struct's children, in any order, where the others are
  nullable or held by another file of the fragment; it holds a list's items whole.
- A file the fragment already held is compared with what the followed version says of it, never with its footer, which
  keeps the columns it was written under when one is dropped, renamed or retyped. Its path, `column_indices`, format
  version, base and known size do not change, and each field id stays or becomes `-2`, Lance's mark for a replaced column.
  A size Lance learned since must be the object's own. The fragment keeps its stable row ids, and each column of the new
  schema that its files held is still in one of them, since Lance reads a missing one as null.
- A row keeps the version it was created at. It was last updated at the version it was, or at the one this commit makes,
  and a `Rewrite` changes neither. A new row was created and last updated by this commit. The change feed finds new and
  changed rows by these versions.
- `next_row_id` rises by at most the rows of the fragments the commit adds, and `max_fragment_id` by at most their
  number, except under a `ReserveFragments`. A counter at its end leaves later writers no id. In a first version as in any other,
  the new rows share no id and lie below `next_row_id`. An `Overwrite` keeps no fragment, since the kept rows could share ids with new ones.
- The columns read from held files are judged by field id. A field keeps its type. A field id the commit brings into the
  schema is none that a held file still carries, since that is a dropped column's and its type is no longer known. A field
  turns not nullable only where the held rows have no null in it, as `alter_columns` itself requires; one inside a list or
  a map stays nullable, since Lance does not reach it there.
- A deletion file that is new, or another than the fragment had, brings no deleted row back and deletes as many rows as the
  fragment says. One that deletes a row past the fragment is refused.
- Every blob sidecar a descriptor points into must exist and be long enough. An external blob must name one of the table's
  registered bases by a relative path, to an object that exists.

**Cost.** Each added data file takes a HEAD and a ranged GET, and a table with blob columns more. Where a commit must carry rows
unchanged (a `Rewrite`, a `DataReplacement` with `data_change=False`, a segment that follows its rows), each side is read once and
summed: a keyed digest of every row, under a random key drawn for that comparison and never told, so the rows need not be held and a
writer cannot choose rows whose digests cancel. Otherwise the judge holds the ids of the rows the commit moves, and it reads the
fragments they came from about 100,000 rows at a time, or one larger fragment. That takes about 40 bytes for each row moved: one commit that
updates 20 million rows needs 1.1 GiB.

**Not checked:** what a new file's values say, such as a NULL in a non-nullable column.
