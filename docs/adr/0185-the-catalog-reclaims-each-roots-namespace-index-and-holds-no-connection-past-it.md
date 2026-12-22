# 0185. The catalog reclaims each root's namespace index, and holds no connection past it (2026-10-30)

**Status:** accepted.

## Context

A `dir` root keeps its namespaces and tables as rows of one Lance table, `<root>/__manifest`
(`lance_docs/ns_catalog/catalog/dir/index.md` § V2: Manifest). Every namespace operation rewrites that table whole as a new
version and keeps every old one, so the history grows without bound and a dropped name stays readable in it. A
`lance.auto_cleanup.*` policy armed on the table bounds nothing, because the backend's rewrite commits with
`skip_auto_cleanup`.

The backend relies on that history. A connection holds one version of the table and reloads by probing only the version after
it. A cleanup that removes a held connection's successor leaves that connection answering `InternalError` on every call, and a
writer on it would commit into a version slot the cleanup emptied.

## Decision

1. **The catalog reclaims the history.** It is the table's only writer, so a timer in the catalog runs Lance's own
   `cleanup_old_versions(older_than=manifest_retain_seconds)` on its root and on every registered warehouse's, deactivated ones
   included. Maintenance does not, because the condition below lives in the catalog's connections, and one setting holds both
   halves.
2. **No connection is served past a quarter of the retention.** The catalog builds it again at the index's latest version. A
   connection within that age last read the index after its successor was written, so no connection is left below a removed
   version. The rest of the retention is the margin for clocks that disagree.
3. **The index builds no index of its own:** the catalog sets `inline_optimization_enabled=false`, so a changed upstream default
   changes nothing. Measured at 100 and 1,000 objects, the indexes cost more store requests on a create and a describe than they
   save.
4. **The catalog's timers run in its serving process, and no worker role is built.** One replica claims each timer's window, so
   a tick runs once per window whatever the replica count. `LakehouseTimerSlow` pages when a timer's runs average more than half
   its period, and that page is when a worker role, a longer period or more CPU is decided.
5. **The request thread pool is 24 threads, and its writers cannot hold it whole.** An admitted bulk write holds a thread while
   it commits (`catalog.maxConcurrentWrites`, 16), and a door's commit waiting for its ref's turn holds another (at most 4). The
   two together stay below the pool, which the catalog's settings and the chart's render both enforce, so a read always finds a
   thread.

## Consequences

- A dropped namespace or table stays readable in the index's history for up to the retention plus one period (3,600 s and 600 s
  by default, `catalog.manifestReclaim`).
- Creating or removing a name rewrites the root's whole list, so it slows as the root grows, while finding a table does not
  change much. Measured on 2026-11-26 with pylance 14.0.3 on moto: a `register_table` took 41 ms at 100 tables, 90 ms at
  1,000 and 220 ms at 10,000 (the last through a proxy that added delay, so it is an upper bound), and a describe took
  three requests at every size. Without a reclaim the stored bytes grow
  with the square of the number of tables: 1.7 GB at 10,000, 14.45 GB at 30,000. Thirty-two creates at once lost no table;
  from 32 separate connections, as from as many replicas, they took twelve times the requests and eight times as long as
  one after another.
- A root the reclaim keeps failing on pages (`CatalogManifestReclaimFailing`). One tick's failure is repaired by the next.
- The safety argument assumes no two clocks disagree by more than three quarters of the retention, and that no single call on a
  connection runs that long.
- A pylance bump re-reads the backend's reload, since a reload that never probes the successor would let the age bound go.
