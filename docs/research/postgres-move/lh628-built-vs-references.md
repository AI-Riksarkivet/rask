# LH-628 as built, against Lakekeeper, Polaris, Marquez and Unity Catalog

On 2026-11-30 I compared what #879 (LH-628) built with how four other projects handle the same thing in their source.
The build is provenance as rows in the catalog's Postgres, the three lineage doors, and erasure's walk over the rows.
I read rask `main` at `f35bc2697`; the row's code is in `28ac5c505` and `a4b14703c`. The references, each read at its
main:

- Lakekeeper (`lakekeeper/lakekeeper` @ `1141d285c71a0c8b3807067c75bdaec610d24f80`).
- Apache Polaris (`apache/polaris` @ `f0379a093bcfabf029e292ea8e8bcf78c7b1d250`).
- Where those two have nothing: Marquez (`MarquezProject/marquez` @ `180f37b22387146187af1ef0279e3ee1d1ccd789`, last
  commit 2026-04-12) and Unity Catalog OSS (`unitycatalog/unitycatalog` @ `80b1c5e1ae00da7dde22bb16c77630b0a6681563`).

I read every reference claim below at these commits. Lakekeeper has no lineage code: `grep -ri 'lineage|openlineage'`
over `crates/` finds nothing, and the word appears only in two prose lines of `docs/docs/customize.md:52-53`. In
Polaris, the lineage query is an extension whose handler throws, and the OpenLineage intake defaults to a provider that
discards every event. I record both as they are and do not credit them with behaviour they lack.

Abbreviations:

- `LK` = `crates/lakekeeper/src`.
- `PL` = Polaris `extensions/lineage/src/main/java/org/apache/polaris/extensions/lineage`.
- `POL` = Polaris `extensions/openlineage/src/main/java/org/apache/polaris/service/lineage`.
- `PC` = Polaris `polaris-core/src/main/java/org/apache/polaris/core`.
- `MQ` = Marquez `api/src/main/java/marquez`, and `MQ-m` = Marquez `api/src/main/resources/marquez/db/migration`.
- `UC` = Unity Catalog `server/src/main/java/io/unitycatalog/server/persist`.
- `prov` = `services/catalog/src/catalog/services/provenance.py`.
- `tl` = `services/catalog/src/catalog/api/v1/endpoints/table_lineage.py`.
- `ed` = `services/catalog/src/catalog/services/erasure_derived.py`.
- `op` = `services/catalog/src/catalog/services/owed_publisher.py`.
- `design` = `docs/research/postgres-move/lh628-design.md`.

## 1. Where the record of a table's inputs lives, and who writes it

| | |
|---|---|
| **Lakekeeper** | Nowhere. A commit emits `CommitTransactionEvent` (`LK/service/events/types/table.rs:26-33`), which carries the warehouse, the request, the commits and the request metadata, and names no input. Lineage is left to a tool fed by the event sinks (`docs/docs/customize.md:53`). |
| **Polaris** | Nowhere yet. The intake (`POST /api/openlineage/v1/lineage`, `api/openlineage-service/.../PolarisOpenLineageApi.java:57-83`) hands each event to an `OpenLineageIngestProvider` (`POL/OpenLineageIngestProvider.java:21-41`). The default provider "Accepts and discards every event. Persistence, dataset resolution, and downstream forwarding will land in follow-up PRs" (`POL/NoOpOpenLineageIngestProvider.java:23-34`). |
| **Marquez** | An event consumer. Engines post OpenLineage events (`MQ/api/OpenLineageResource.java:68-85`). The service stores the raw event in `lineage_events` and, separately, updates its model (`MQ/service/OpenLineageService.java:122-157`): runs, `runs_input_mapping`, `dataset_versions.run_uuid` and `job_versions_io_mapping`. |
| **Unity Catalog** | The catalog itself, for views only. A view's `view_dependencies` are written by the create (`UC/TableRepository.java:990-1003`). No table records what it was written from. |
| **rask** | The catalog itself, at every commit one of its doors makes or admits. It writes a row per commit (`provenance`), a row per pair of tables (`provenance_links`), the before-the-commit declaration (`provenance_declared`) and where each table was seen. All go through one seam (`prov:1-16`). Data doors, `version/create` and create declare their inputs (`services/catalog/src/catalog/api/lineage_deps.py:56-67`; `services/catalog/src/catalog/api/v1/endpoints/versions.py:276`; `services/catalog/src/catalog/api/table_create.py:329`). A clone's registration links its bases (`services/catalog/src/catalog/services/table_bases.py:730`). |

**Verdict: on purpose.** ADR 0231 gives the reason in its Context: "Iceberg engines report lineage through their own
OpenLineage integrations. Lance engines have none, and rask's erasure needs the record". Decision 4 also ends the
lakehouse's intake of claims. Unity Catalog is the one reference whose catalog records dependencies itself. It does so
for the same reason rask does: it is the only party present at the write.

## 2. When it is written relative to the commit, and what survives a crash

| | |
|---|---|
| **Lakekeeper** | Not applicable (point 1). Its events are dispatched after the commit and are at-most-once (see `lh624-built-vs-references.md` §1-2). |
| **Polaris** | Not applicable (point 1). |
| **Marquez** | After the job ran, when the engine sends its event. The raw event and the model update are two `CompletableFuture`s on an executor (`MQ/service/OpenLineageService.java:124-157`), not one transaction. A failure of one leaves the other. An event the engine never sends is lineage that never exists. |
| **Unity Catalog** | In the view's create transaction. `createDependencies` takes the create's `session` (`UC/TableRepository.java:1000-1002`; `UC/DependencyRepository.java:22-30`), so the view and its dependencies commit together. |
| **rask** | Three moments. (1) **Declare.** Before the commit can land, a transaction of its own writes each input pair not yet linked, immediately before the door files its pending commit entry (`services/catalog/src/catalog/services/table_claims.py:520-536`; `prov:100-114`, `:219-230`). If the database does not answer, the commit is refused. (2) **Record.** Right after the commit, the commit's `provenance` row and its links are written in the transaction that writes its owed event (`op:179-207`, `prov:133-174`), so a commit has both or neither. (3) **Repair.** The reconciler re-records a commit whose announcement was lost, from the version's `rask.*` transaction properties (`op:226-241`). A crash between the commit and (2) leaves the declaration, so erasure still finds the table. The lineage doors miss the commit until the reconciler records it. |

**Verdict: on purpose, and stricter than Marquez.** The commit point is the object store's put-if-absent, so no row can
share its transaction (ADR 0230 §3). That is why rask's record cannot be atomic with the commit the way Unity
Catalog's view dependencies are. The design covers the gap with the before-the-commit declaration, which is ADR 0183's
guarantee as rows (`design` § What the row must hold, item 3). `design` states one known hole: a `no_row` commit gets
no `provenance` row or link until #880 (`design:116-119`). Its declaration stands, so the hole reaches the lineage doors
only.

## 3. The shape

| | |
|---|---|
| **Lakekeeper** | None. |
| **Polaris** | A response model only: `LineageGraph(node, upstream, downstream)` (`PL/LineageGraph.java:42`). Each `LineageNode` is `(id, type, data, opaque, fieldMappings)` (`PL/LineageNode.java:24-41`). Its `LineageData` holds a numeric `datasetId` and a namespace and name (`PL/LineageData.java:26-33`). The model has dataset or column granularity (`PL/LineageGranularity.java`). Nothing is stored. |
| **Marquez** | Per run: `runs_input_mapping (run_uuid, dataset_version_uuid)`, and each output's `dataset_versions.run_uuid` (read at `MQ/db/LineageDao.java:154-177`). Per job version: `job_versions_io_mapping (job_version_uuid, dataset_uuid, io_type, job_uuid)` with `is_current_job_version` (`MQ-m/V67.1__job_versions_io_mapping_add_job_reference.sql:1-12`). A dataset is identified by namespace and name, with a uuid surrogate; `dataset_symlinks` aliases names (`MQ-m/V48__dataset_symlinks.sql:3-11`). |
| **Unity Catalog** | One row per view and dependency: the dependent by uuid, the dependency by three-part name (`dependency_catalog`, `dependency_schema`, `dependency_name`; `UC/dao/DependencyDAO.java:60-81`). There are no versions, runs or jobs. |
| **rask** | Per commit: `provenance (table_uuid, ref, incarnation, version)`, with operation, author, run id, job namespace and job (all three or none), the commit time, the event id, and `inputs` as `[{uuid, version, branch?}]`, at most 64 (`r0008_provenance.py:28-54`). Per distinct link: `provenance_links (out_table, in_table)`, with its first declaration and its newest confirming commit (`r0008_provenance.py:57-79`). Per declared pair: `provenance_declared (out_table, in_table, declared_at)` (`r0009_provenance_declared_by_input.py:137-151`). Every key is a stable table uuid, and names live apart, in `provenance_tables`. |

**Verdict: the same shape as Marquez's.** Both keep a per-run record with input versions and an aggregate of table to
table edges for walks. rask keys everything by the table's uuid, where Marquez keys datasets by name and Unity Catalog
keys dependencies by name. Rask's run is the writer's OpenLineage triple (`run_context.py:1-6`), the same identity
Marquez keys runs by.

## 4. How a walk is done

| | |
|---|---|
| **Lakekeeper** | None. |
| **Polaris** | None. `query` throws "Lineage query is not implemented yet" once `polaris.lineage.enabled` is on, and "Lineage is disabled" otherwise (`PL/DefaultPolarisLineageHandler.java:35-44`; `PL/LineageConfiguration.java:24-28`, default `false`). |
| **Marquez** | One `WITH RECURSIVE` query. `getLineage` (`MQ/db/LineageDao.java:56-99`) aggregates every current job version's inputs and outputs into arrays (`:59-68`), then recurses on array overlap (`&&`) with `depth < :depth` (`:78-82`). It walks both directions at once. Cycles are bounded only by `UNION`'s duplicate removal and the depth cap. `getUpstreamRuns` (`:193-238`) recurses run to input dataset version to producing run. It stops on `ur.u_r_uuid <> ur.r_uuid AND depth < :depth` (`:225`), the comment "also avoid following cycles (ex: merge statement)", and takes `DISTINCT ON` for diamonds (`:228-230`). Depth defaults to 20 (`MQ/api/OpenLineageResource.java:51`). There is no result cap. |
| **Unity Catalog** | None. Dependencies are read one level, by dependent id (`UC/DependencyRepository.java:36-58`). |
| **rask** | Level by level, breadth first, one query a level over the frontier, leaving out tables already met (`prov:255-339`). Depth is 1 to 20, default 20 (`tl:34-35`, `:202`). The walk stops at 500 tables, and looks one step further only to learn whether more lies beyond (`prov:57-58`, `:328-338`). Cycles end because a met table is never re-entered. A last query reads the links among the answered tables (`prov:362-400`). Erasure's walk (`prov:276-298`) has no depth or result cap and reads links `UNION` declarations. |

**Verdict: on purpose.** `design` § Reads records the measurement (PostgreSQL 16.13, 8,000 tables in 40 layers). The
recursive query did work in proportion to every reachable table at every depth: 879.7 ms and 51,406 rows walked to
return 501. The level-by-level walk stops when the answer is full. Rask's 20-level default matches Marquez's. Marquez
has no result cap and no explicit cycle guard, so rask is stricter on both.

## 5. Authorization of a lineage answer

| | |
|---|---|
| **Lakekeeper** | None. |
| **Polaris** | Designed, not enforced on a query, since none runs. `TABLE_READ_LINEAGE` and `VIEW_READ_LINEAGE` are their own privileges (`PC/entity/PolarisPrivilege.java:283-294`), mapped from `QUERY_TABLE_LINEAGE` and `QUERY_VIEW_LINEAGE` (`PC/auth/RbacOperationSemantics.java:457-459`). The changelog says "Table and view lineage privileges never confer each other" (`changelog.d/lineage-privileges.md`). `LineageNode` carries `opaque` (`PL/LineageNode.java:29`), and its `data` is not required to be non-null (`:31-35`). My inference: a node the reader may not see is kept in the graph without its details. No code sets the flag. |
| **Marquez** | None. `OpenLineageResource` has no authorization (`MQ/api/OpenLineageResource.java`, whole file). |
| **Unity Catalog** | No lineage read. I did not check whether `view_dependencies` returned on a table read are filtered per dependency (see "Not confirmed"). |
| **rask** | The named table needs `can_get_metadata` through the router (`tl:4-6`). Every other table in the answer is judged on its own uuid in one `batch_check` before any name is read (`tl:153-159`, `:184-186`, `:245-247`). A hidden table is dropped with every link that touches it, and `complete` is false (`tl:186-198`). `complete` is also false at the depth asked with more beyond, or at 500 tables. The version door does the same for its inputs (`tl:262-274`). |

**Verdict: on purpose.** ADR 0231 Decision 2 says: "A table the reader may not see is left out and the answer says it is
incomplete". Polaris's design differs in one way, and it is not implemented: its `opaque` flag apparently keeps a
hidden node as a placeholder. Its lineage read privilege has a name of its own (`TABLE_READ_LINEAGE`) but is implied by
`TABLE_READ_PROPERTIES` and `TABLE_READ_DATA` (`PC/auth/PolarisAuthorizerImpl.java:830-846` at `53b08d76`, read
2026-12-03), so whoever may read a table's properties may read its lineage, as with rask's `can_get_metadata`. See Notes for the consequence of leaving a hidden node out.

## 6. Renames and drops

| | |
|---|---|
| **Lakekeeper** | None for lineage. `RenameTableEvent` carries the source table and the destination (`LK/service/events/types/table.rs:56-62`) for a sink to follow. |
| **Polaris** | None. |
| **Marquez** | A dataset is its namespace and name, so a rename is a new dataset unless an alias joins them (`MQ-m/V48__dataset_symlinks.sql:3-11`). Lineage queries join `dataset_symlinks ... is_primary` (`MQ/db/LineageDao.java:108-127`). A delete hides the dataset (`UPDATE datasets SET is_hidden = true`, `MQ/db/DatasetDao.java:284-294`), and `datasets_view` filters hidden rows (`MQ-m/R__Datasets_view.sql:32`). A deleted dataset leaves the graph. |
| **Unity Catalog** | A dependency is stored by name (`UC/dao/DependencyDAO.java:74-81`), so renaming a source leaves the view pointing at the old name. Dropping a view deletes its dependencies in the drop's transaction (`UC/TableRepository.java:1443-1447`). |
| **rask** | Every row is keyed by uuid, so a rename moves nothing. The name is read at answer time from the table's location claim, because "a rename never moves a location" (`tl:131-150`; `prov:403-408`). A table that no longer stands keeps its links and is answered under the name it was last recorded under, with `standing: false` (`tl:45-52`). |

**Verdict: on purpose, and stricter than Marquez and Unity Catalog.** `design` § Names. `design` states one exception
(`design:112-114`): an input renamed or dropped between the door's judgement and the post-commit read by name is left
out of the link. Its declaration, keyed by uuid, still holds erasure. See Notes.

## 7. Branches and other refs

| | |
|---|---|
| **Lakekeeper** | None for lineage. |
| **Polaris** | None. |
| **Marquez** | None. Dataset versions have no branch. |
| **Unity Catalog** | None. |
| **rask** | `provenance` keys on `ref` (`''` for main) and `incarnation`, the branch identifier, "since a recreated branch numbers again" (`r0008_provenance.py:32-35`, `:47`). Each input carries its `branch` (`prov:139`). The version door answers a recreated branch's newest incarnation (`prov:411-420`; `tl:231-233`). Links are table to table and carry the newest commit's ref (`r0008_provenance.py:63-73`). |

**Verdict: on purpose.** No reference records refs in lineage. Rask needs `incarnation` because a Lance branch made again
under its name numbers its versions again (`design` § Tables).

## 8. Deletion and retention of lineage records

| | |
|---|---|
| **Lakekeeper** | Nothing to retain. |
| **Polaris** | Nothing stored. |
| **Marquez** | `DbRetention` deletes jobs, job versions, runs, datasets, dataset versions and `lineage_events` older than `retentionDays` (default 7), in batches of 1,000 (`MQ/db/DbRetention.java:40-72`, `:94-101`). It spares what lineage needs now: a job's current version, a version's current run, a dataset that is an input or output of a job version, and a dataset version that is current or a run's input (`:43-55`). Edges through a superseded job version go with it. |
| **Unity Catalog** | A dependency lives as long as its view, and is deleted with it (`UC/TableRepository.java:1443-1447`). |
| **rask** | Nothing deletes a declaration or a link. The catalog's role holds `SELECT, INSERT` on `provenance_declared` and `provenance`, and `SELECT, INSERT, UPDATE` on `provenance_links` (`r0009_provenance_declared_by_input.py:151`; `r0008_provenance.py:54`, `:79`). `provenance_declared` and `provenance_links` hold one row per pair of tables. `provenance` holds one row per announced commit and has no retention. |

**Verdict: on purpose.** The owner ruled on 2026-11-30 that "a declared input is kept for good" (`design` § What the row
must hold, item 4). Three review rounds each found that deleting the record of a failed commit could delete the record of
a landed one and release an erasure wrongly. Precedent for keeping the record that matters exists: Marquez's retention
spares every dataset and dataset version an existing edge needs (`DbRetention.java:49-55`), and Unity Catalog keeps a
dependency for its view's life. The two pair tables are bounded by the number of table pairs. The per-commit `provenance`
table grows with commits, and no document decides its retention. See Notes.

## 9. Lineage used for erasure or any guard

| | |
|---|---|
| **Lakekeeper** | None. "GDPR" appears only as an example use of an event hook in prose (`LK/service/events/dispatch.rs:732`, `:749`). |
| **Polaris** | None (`grep -ri 'erasure|gdpr'` over the Java tree finds nothing). |
| **Marquez** | None. |
| **Unity Catalog** | A guard at write only: each listed view dependency must exist (`UC/TableRepository.java:1048-1065`). Nothing uses the dependencies to guard a deletion. |
| **rask** | An erasure names every table derived from the erased one, to the last, reading links `UNION` declarations (`prov:273-298`). It holds the obligation open while any derived table is `failed` or `held` (`ed:276-316`, `:428-449`, `:493-509`). Late-derived tables are listed after a release (`ed:369-395`, `:403-422`). |

**Verdict: on purpose.** ADR 0178, ADR 0183 and ADR 0231 Decision 5. No reference has this.

## 10. What a writer must send, and what is trusted

| | |
|---|---|
| **Lakekeeper** | Nothing. |
| **Polaris** | An OpenLineage event at the intake, which returns 501 unless `ENABLE_OPENLINEAGE_INGEST` is on (`POL/OpenLineageAdapter.java:69-80`, `:137-139`). Its designed checks: `INGEST_TABLE_LINEAGE` needs `TABLE_INGEST_LINEAGE`, and `REFERENCE_LINEAGE_INPUT_TABLE` needs `TABLE_READ_PROPERTIES` (`PC/auth/RbacOperationSemantics.java:460-463`; Ranger `extensions/auth/ranger/.../RangerPolarisOperationSemantics.java:463-486`). I found no call to them in `POL` or `PL`. |
| **Marquez** | An OpenLineage `RunEvent` from the engine, with no authentication or check on the datasets it names (`MQ/api/OpenLineageResource.java:68-85`). Everything is trusted. |
| **Unity Catalog** | `view_dependencies` in the create request. Each must resolve to an existing table or function (`UC/TableRepository.java:1048-1065`). Optional for a plain view, required for a metric view. |
| **rask** | On the catalog's write doors, the headers `x-rask-run-id`, `x-rask-job-namespace`, `x-rask-job` and `x-rask-inputs`. On a stock client's staged commit through `version/create`, the same as `rask.*` transaction properties (`services/catalog/src/catalog/core/run_context.py:8-28`, `:41-51`). `rask.inputs` holds at most 64 `{table, version, branch?}` (`:26-28`, `:71`). Trusted: the author, which is the verified caller and is refused if it names another (`:14-20`). Checked: each input names a table the committer may read (`services/catalog/src/catalog/api/authz/write_doors.py:141-161`). Not checkable: an input the writer read and did not name (ADR 0231 Consequences). Where a namespace sets `rask.requires_run`, a write that adds data without a run is refused (`services/catalog/src/catalog/core/write_judge.py:6`, `:34`). |

**Verdict: the same as Polaris's designed check, and different on purpose from Marquez.** Polaris requires that a claim
name only inputs the caller may read, which is rask's `require_declared_inputs`. Marquez trusts any event. ADR 0231
Decision 4 removes the intake of unverifiable claims (zero trust).

## 11. Indexes and query cost

| | |
|---|---|
| **Lakekeeper** | None. |
| **Polaris** | None. |
| **Marquez** | `job_versions_io_mapping` has an index on `(job_uuid, job_symlink_target_uuid)` (`MQ-m/V67.1__...sql:10`). The older split tables were indexed by dataset and by job version in both directions (`MQ-m/V31__alter_job_io_mapping.sql:10-13`). `getLineage`'s `job_io` aggregates every current job version's mapping on each call before recursing (`MQ/db/LineageDao.java:59-68`), and its `&&` join on aggregated arrays cannot use those indexes (inferred from the SQL). |
| **Unity Catalog** | Dependencies are read by dependent id (`UC/DependencyRepository.java:47-58`). |
| **rask** | Upstream reads `provenance_links` by its key `(out_table, in_table)`. Downstream reads it by `provenance_links_by_input (in_table, out_table)` (`r0008_provenance.py:76-77`). Erasure reads `provenance_declared_by_input (in_table, out_table)` (`r0009_provenance_declared_by_input.py:147-150`). Each level's work is the links out of its frontier, capped at the room left (`prov:255-270`, `:320-339`). A link's newest commit is joined by `provenance`'s full key (`prov:362-368`). |

**Verdict: the same as Marquez in indexing both directions, and cheaper per answer.** See Notes for the version door's
lookup.

## 12. Signals about lineage completeness

| | |
|---|---|
| **Lakekeeper** | None. |
| **Polaris** | None as a metric. A batch ingest answers per event, `SUCCESS`, `PARTIAL` or `FAILURE` with failed indexes (`POL/OpenLineageAdapter.java:78-135`), to the client that sent it. |
| **Marquez** | Counters of datasets and dataset versions created (`MQ/service/DatasetService.java:28-40`). Hourly and daily counts of run events by state, as materialized views (`MQ-m/V71__add_mat_views_lineage_metrics.sql:1-23`). Neither says whether lineage is complete. |
| **Unity Catalog** | None. |
| **rask** | Per answer, `complete` (point 5). Per estate, `CatalogEventsSentWithoutRow` pages on a `no_row` commit, which also lacks its `provenance` row until #880 (`deploy/alerting/rules.yml:287`). `CatalogCommitsReannounced` (`:377`) counts the reconciler's repairs, which include provenance. `OwedPublisher.direct` logs `provenance_not_recorded` (`op:209-224`), with no counter. |

**Verdict: the same.** No reference measures lineage completeness, and rask has more than any of them. The uncounted
`provenance_not_recorded` is in Notes. It is rask's own observation, not a reference's practice.

## Count

- The same: 4 (points 3, 10, 11, 12; point 12 because no reference measures completeness either).
- Different on purpose: 8 (points 1, 2, 4, 5, 6, 7, 8, 9).
- Gaps: 0.

**Total: 12 points: 4 the same, 8 different on purpose, 0 gaps.**

## Gaps

None. No reference does something that ADR 0231 or the four facts would want and the build lacks. The closest
candidates are Polaris's lineage privilege (implied by a metadata read, as rask's is) and its `opaque` node. Both are designs with no running code
(`PL/DefaultPolarisLineageHandler.java:37`), and ADR 0231 §2 decided the opposite of the second. They are in Notes, not
here.

## Notes (no gap)

- **A hidden table in the middle disconnects the answer.** In a chain `A <- H <- C` where the reader may see A and C
  but not H, the walk still reaches C through H. Then H and every link touching H are dropped (`tl:185-188`), so C is
  shown at depth 2 with no link to A. `complete: false` says something is missing, but not where. Polaris's `opaque`
  node (`PL/LineageNode.java:29`) is a designed answer to this, which would keep a placeholder edge without H's name or
  data. It would disclose that a table exists, which ADR 0231 §2 chose not to do. The smallest change, if the owner
  wants one: give each shown table whose shortest path crossed a hidden table a `via_hidden: true` flag. That discloses
  no uuid.
- **Polaris names a lineage read privilege of its own** (`TABLE_READ_LINEAGE`, `PC/entity/PolarisPrivilege.java:283-287`),
  implied by a read of the table's properties or data (`PC/auth/PolarisAuthorizerImpl.java:830-846` at `53b08d76`).
  Rask's doors ask `can_get_metadata` (`design` § Doors), the same in effect: a describer of a table sees the author
  principal and the run and job of each commit that links it. ADR 0231 records that this was weighed (2026-11-30).
- **An input renamed between the judgement and the post-commit read is lost to the lineage doors for that commit**
  (`design:112-114`). The door already holds each input's uuid when it declares (`services/catalog/src/catalog/api/lineage_deps.py:56-67`).
  Building the `Commit`'s inputs from those uuids would close it, instead of re-reading them by name after the commit.
  It is stated, and erasure is unaffected.
- **`provenance` grows one row per commit, with no stated retention.** Erasure does not read it: it reads links and
  declarations (`prov:276-279`). The version door reads it. No document decides whether a version's row outlives the
  Lance version that maintenance's cleanup removes.
- **A purged table may be hidden from every reader** (inferred). A purging drop revokes the table's tuples
  (`services/catalog/src/catalog/api/v1/endpoints/tables.py:847`), and a table's `can_get_metadata` derives through its
  `parent` tuple (`packages/lakehouse/src/lakehouse/governed/auth/model.fga`, type `table`). With authorization on, a
  purged table would then be hidden, not shown `standing: false`. Every answer crossing it would read `complete: false`
  for good. That matches Marquez, which hides deleted datasets (`MQ-m/R__Datasets_view.sql:32`), but it makes
  `standing: false` reachable mainly with authorization off or for a table in the trash.
- **The version door's lookup filters `table_uuid`, `ref` and `version` but not `incarnation`** (`prov:411-420`). The
  key is `(table_uuid, ref, incarnation, version)`, so on PostgreSQL 16 the index range is the whole `(table_uuid, ref)`
  prefix, with `version` applied as an index filter (inferred, not measured). On main that is every recorded version of
  the table.
- **`provenance_not_recorded` is a log line with no counter** (`op:218-224`). It is the one path where a commit's
  provenance can be missing with nothing counting it. #880 makes the reconciler judge by the catalog's own rows, which
  would then repair it.
- **Marquez can walk at version precision, and rask's doors cannot.** `getUpstreamRuns` follows each input dataset
  version to the run that produced it (`MQ/db/LineageDao.java:193-238`). Rask stores each input's version on the
  commit's row (`prov:139`), but its walks are table to table, and only the version door answers one hop at a version.
  ADR 0231 Decision 2 asks for no more.

## Not confirmed, and where I looked

- **Polaris's `opaque` semantics.** `PL/LineageNode.java` has no javadoc for the flag, and no code sets it. I inferred
  "a node shown without its details" from the field and the nullable `data`. I read all of `PL`, `POL`,
  `api/openlineage-service/.../PolarisOpenLineageApi.java`, `PolarisPrivilege.java:280-295`,
  `RbacOperationSemantics.java:457-463` and the Ranger mapping. I did not read `LineageGrantAuthzTest.java` past its
  class header.
- **That Polaris never enforces its lineage privileges on the intake.** A `grep -i 'authoriz|privilege'` over `POL`, `PL` and
  `api/openlineage-service/src/main` found nothing. The check may sit in a generic resource filter I did not read.
- **Unity Catalog's filtering of `view_dependencies` on a table read.** I read `DependencyDAO.java`,
  `DependencyRepository.java` and `TableRepository.java:990-1065` and `:1430-1450`, not the read path's authorization.
- **Marquez's index use in `getLineage`.** Inferred from the SQL. Not measured.
- **The purged-table hiding and the version door's index range in rask.** Inferred from the code cited. Not measured.
- **Whether rask checks that an input's declared version exists.** `RunInput.version` must be at least 1
  (`run_context.py:76-82`). I did not find a check against the input table's versions, and did not search past
  `write_doors.py:141-190`.
- **Lakekeeper.** I found no lineage code by grep over `crates/` and `docs/`. I did not read its UI repository.
- **Marquez's main is old.** Its newest commit is 2026-04-12, so "current main" there is eight months stale.
- **rask's live behaviour.** I ran nothing. Every rask claim is from the code at `f35bc2697` and from `design`.
