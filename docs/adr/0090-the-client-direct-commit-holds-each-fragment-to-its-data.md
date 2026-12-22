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
- Each file's footer must agree with the declaration: its row count, its format version, and its columns by name, type and
  order.
- Every blob sidecar a descriptor points into must exist and be long enough. An external blob must name one of the table's
  registered bases by a relative path, to an object that exists.

**Cost.** Each added data file takes a HEAD and a ranged GET, and a table with blob columns more.

**Not checked:** what a file's values say, such as a NULL in a non-nullable column.
