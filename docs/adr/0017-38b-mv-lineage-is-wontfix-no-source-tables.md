# 0017. #38b — MV-lineage is WONTFIX (no source_tables)

**Status:** accepted.

**Decision.** The materialized-view doors emit no lineage. An edge is never fabricated from the view's own id or output
schema: that names the output, not its sources, and is a false provenance claim.

**Rationale.** A view's source arrives only as an opaque `source_query` the catalog does not interpret, so there is no
list of source tables to name. Naming them takes either a SQL or plan parser, which the repository does not have, or a
structured `source_tables: list[str]` beside `source_query` in the API. Neither is built until something reads a view's
lineage.
