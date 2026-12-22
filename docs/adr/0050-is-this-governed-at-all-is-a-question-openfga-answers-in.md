# 0050. "Is this governed at all" is a question OpenFGA answers in one pass (2026-09-11)

**Status:** accepted, amended by [ADR 0197](0197-maintenance-writes-only-under-a-vend-and-no-workload-holds-a-store-key.md)
(the catalog serves the reading as its grant census, and maintenance asks for it there).

**Problem.** Maintenance's drift report has to say which tables hold no authorization tuple at all. Nobody can read,
maintain or drop such a table, its creator included. Asked one object at a time, the question costs a call per table.

**Decision.** Read the whole store once, paged, and count tuples per object (`census` in
`lakehouse.governed.fga_reads`). OpenFGA refuses a `Read` whose `tuple_key` names a type and no object id, so there is no
filter by type; leaving `tuple_key` out entirely is a different call, which pages everything.

**A partial answer is no answer.** The set is asked what is missing from it, so a short read would report every object it
never reached as ungoverned. The census raises instead of returning what it managed to read, and the report marks the
categories built on it as unavailable.

**Ungoverned tables have a line of their own** (`ungoverned_tables`), apart from lost storage. An alarm that is mostly
benign is one an operator learns to skim.
