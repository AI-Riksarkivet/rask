# 0020. FEATURE-GAP minor deviations #1–#7 — the spec-deviation register

**Status:** accepted.

**Decision.** The catalog deviates from `ns_catalog/spec.yaml` in the ways below and no others. Each is a choice, and the
register keeps a later cleanup from undoing it. A row keeps its number, because code and docs cite it; the missing
numbers are deviations that were closed.

| # | What the catalog does | What the spec says | Why |
|---|-----------|-----------|--------|
| 4 | CreateTable takes no location and no `storage_options` from the caller | the caller may choose both | storage access is the catalog's to vend |
| 6 | A `delimiter` other than `$` is refused 400 on every route, before authorization | any `delimiter` the request names, `$` when it names none | authorization judges the object the identifier names split on `$`; honouring another split at a door would authorize one object and act on another. The native backend also cannot join a `ListAllTables` response on another delimiter |
| 8 | `branch` is refused 406 on describe, `query`, `explain_plan`, `analyze_plan`, `stats` and the index doors | the named branch is read | the upstream `dir` operation behind these doors answers from main whatever `branch` says. A door that serves a branch reads it through a handle opened on the ref, as the write doors do; until then it refuses rather than answer with main's data |
| 9 | `schema_metadata/update` merges the map, and a `null` deletes a key | "Replace the schema metadata" | the `dir` backend merges, and a replace would delete the platform's `lineage.*` and `rask.*` keys, which the map a caller reads leaves out |
| 10 | `version/delete` refuses a range reaching the current version, `(0, -1)` included | the versions the ranges name are deleted | Lance commits a version by put-if-not-exists on its number, so deleting the latest manifest rolls the table back and the next write mints that number again |
| 11 | 406 (code 0, Unsupported) is answered, and published in the OpenAPI, on every spec operation | each operation lists its error statuses, 406 on few | the error model maps code 0 to 406 whatever the operation (`ns_catalog/namespace/operations/errors.md`), and so does Lance's own reference server. The catalog answers it wherever a request names a field or feature it does not serve, and for a method the native backend lacks, so the schema declares it beside each operation's own list (`lakehouse.problems.spec_routes.UNSUPPORTED_STATUS`) |

**Rationale.** Each row trades the letter of the spec for a safety property: no storage chosen by a caller, one reading of
an identifier, no answer from another ref, the platform's reserved keys, a version line that never rewinds, and a
published contract that names every status a door serves.
