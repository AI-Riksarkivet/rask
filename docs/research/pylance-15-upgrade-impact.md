# What changes for rask when Lance and lance-namespace are upgraded

Researched 2026-12-03, read-only, against rask at `5a6d2c7cf`. Every "measured" line below was run in a throwaway
environment outside the repository (Python 3.15.2, local file datasets), never in the repository's own.

## One-minute summary (for the owner)

There is one new Lance release since rask last pinned: **pylance 15.0.0** (2026-11-30). lance-namespace has **no new
release** (still 0.13.0) and its spec is **unchanged** (upstream `main` is the commit rask already vendors). pylance
15 still requires lance-namespace 0.13, so the upgrade is pylance (and lancedb 0.42.1) only.

pylance 15 is not a drop-in upgrade for rask. Running rask's own offline suite on it gave 49 failures that pass on
14.0.3. About half are test set-ups that pylance 15 now forbids. The rest are real changes rask must make in the same
commit as the bump:

1. **Any index built with pylance 15 on a rask table sets a new feature flag (2^18).** rask refuses flags it does not
   know, so today a client on pylance 15 cannot commit an index through rask, and a table that got the flag could no
   longer be written by rask's pylance 14. This is the most important item: it also bites *before* rask upgrades, the
   day any client moves to pylance 15.
2. **An ExistOk namespace create on an existing namespace now looks like a fresh create to rask**, so rask grants the
   caller roles on a namespace someone else owns. A zero-trust regression, fixed by sending the backend a plain create.
3. Blob columns are read in a new shape, so rask's commit judge would refuse every honest blob write.
4. An update that matches no rows no longer makes a new version, and rask's update door would answer 500.
5. When rask refuses a stock client's commit, pylance 15 tells the client "outcome unknown" rather than rask's reason:
   every refusal at version/create (400, 406, 409 and 500 alike) is read as a conflict, verified, and reported unknown
   within 0.2-0.5 s, with rask's reason only in Lance's WARN line (measured 2026-12-03 on the 26 refusal cases of the
   stock-client suite, against a local store, at `dfbcf625e`).

pylance 15 also **fixes four things rask works around**: reading back a compaction that rewrote an index (the stand-in
in `lakehouse.lancekit.transactions` can go), an insert on a branch landing on main, writes to a deleted branch, and
over-long branch names. It also brings a native table rename in the `dir` backend, which bears on #869.

Recommended order: stay on 14.0.3 for now and tell client authors not to build indexes with pylance 15 against rask
yet. Then make one bump row that changes the five seams above, deletes the `read_transaction` stand-in, reworks the
test fixtures, re-vendors `lance_docs/` and re-measures `PROVENANCE.md`. It is proven by the offline suite, the
stock-client and spec-conformance tests, and the live bring-your-own-pipeline lane with a pylance-15 client that
builds an index.

## 1. Installed vs latest

| Package | Locked (`uv.lock`) | Latest on PyPI (2026-12-03) | Notes |
| --- | --- | --- | --- |
| `pylance` | 14.0.3 (2026-11-15) | **15.0.0** (2026-11-30) | requires `lance-namespace>=0.13.0,<0.14` (PyPI `requires_dist`) |
| `lance-namespace` | 0.13.0 | 0.13.0 | no release since 2026-09-14 |
| `lance-namespace-urllib3-client` | 0.13.0 | 0.13.0 | unchanged |
| `lancedb` | 0.41.0 | **0.42.1** (2026-11-30) | `pylance>=15.0.0` only under its `pylance` extra; `lance-namespace>=0.13.0` |
| `pyarrow` | 26.0.1 | not checked | pylance 15 needs `>=14` |

Upstream git (cloned 2026-12-03): lance `main` = `e20666eb4` (2026-12-03), 328 commits past `v15.0.0`
(`0134628aa`, branched from main at `cb8c25692`, 2026-11-25); the newest tag is `v16.0.0-beta.7`. lance-namespace
`main` = `a13c746bd` (2026-10-23) = **the vendored pin**. The vendored lance pin `f9fd19edf` (2026-11-22) is an
ancestor of `v15.0.0`, as are #11118 (`714c51635`), #11360 (`69dd590`) and #11156 (`ddebf3a`) from the 2026-11-19/22
memory notes. Transaction V2 (#7954, #8644-8646) ships in 15 but is **opt-in experimental**
(`rust/lance/src/dataset/tests/dataset_transactions.rs:3036` at v15.0.0); measured: 15 writes byte-identical
transaction field numbers to 14 (manifest fields `[1,2,3,6,7,9..15,23]`, field 23 inline transaction, `_transactions/`
top fields `[1,2,100..107]`), so `catalog.core.manifest_bytes` and `lakehouse.lancekit.manifest_wire` read 15's
manifests unchanged.

## 2. The namespace spec diff

**None.** `git diff a13c746bd..origin/main` on lance-namespace is empty, and there is no release past `v0.13.0`. All
54 operations, request and response fields, and error codes 0 to 23 are as vendored. What changed is the **`dir`
backend's behaviour inside pylance 15**, which lives in the lance repo (section 3).

## 3. Changes and what each means for rask

Classes: **BREAKS** (code must change at the bump), **BREAKS-NOW** (bites while rask is still on 14.0.3, as soon as a
client moves to 15), **FIXES** (a rask workaround can be deleted), **NEW** (a capability relevant to an open issue),
**TEST** (only a test fixture or expectation moves), **NO EFFECT**. "M" means measured (section 5), and "S" means
shown by rask's own suite on pylance 15.

| # | Upstream change (v15.0.0) | Class | Evidence | rask file it touches |
| --- | --- | --- | --- | --- |
| 1 | Any scalar index (BTREE, BITMAP) on a stable-row-id table sets **writer flag 2^18 `FLAG_ROW_ADDR_INDICES`**, which persists through compaction (#9858, #10352, #11012; `rust/lance-table/src/feature_flags.rs:547-549`) | **BREAKS-NOW + BREAKS** | M: flags `(3,3)` -> `(3,262147)` after `create_scalar_index`, `(2,262146)` after compact. A non-stable table stays `(0,0)`. pylance 14.0.3 then refuses append, delete and cleanup on that table ("cannot be written by this version of Lance. Flags: 262146") but **compacts it**. S: 6 stock-client tests refused with `unsupported manifest feature flags: 262144` | `packages/lakehouse/src/lakehouse/lancekit/features.py:224,237` (`SUPPORTED`), gate `services/catalog/src/catalog/services/managed_versions.py:537-550` (`_refuse_added_feature_flags`), `describe_gc_unsupported_flags` in `services/maintenance/src/maintenance/services/expiry.py:256` and `services/catalog/src/catalog/services/erasure.py:631`, the orphan scan `services/maintenance/src/maintenance/services/orphans.py:286`. Every table rask creates has stable row ids (`features.CREATE_FORMAT`), so every BYO index build from a pylance-15 client is refused today (fail-closed, as designed). At the bump: measure compaction, GC, the orphan scan and erasure on such a table, then add the bit to `SUPPORTED` |
| 2 | `dir` backend honours `create_namespace` mode (#9867): ExistOk on an existing namespace **succeeds**, and Overwrite raises `Unsupported` | **BREAKS (zero trust)** | M: 14.0.3 raises `NamespaceAlreadyExistsError` for every mode, while 15 answers ok for `exist_ok`/`ExistOk` and `UnsupportedOperationError` for `Overwrite`. S: `test_a_create_over_a_standing_namespace_keeps_it_and_grants_its_caller_nothing[exist-ok-keeps-it]` fails with "the create changed who holds what"; the three Overwrite tests get 406; the run-rule test's ExistOk returns 200, not 409 | `services/catalog/src/catalog/api/v1/endpoints/namespaces.py:197-206`, `create_or_keep_namespace` `:247-265` (its docstring records the 2026-09-13 measurement), `_create_or_replace_empty_namespace` `:314-350`. The catalog passes the caller's `mode` through, so ExistOk reports `kept_existing=False` and seeds owner grants on a namespace that already stood. Fix: send the backend a plain create (mode unset) and keep rask's own ExistOk/Overwrite. `create_table` modes behave the same on 14 and 15 (M) |
| 3 | Raw file reader returns a Blob v2 descriptor **as a struct with its five children** (#10946). 14.0.3 returned `struct<>` with the children flattened beside it | **BREAKS** | M: file schema `payload: struct<>` + top-level `kind…blob_uri` on 14, `payload: struct<kind,position,size,blob_id,blob_uri>` on 15. S: every blob case of `test_a_forged_fragment_is_refused_and_the_table_is_unchanged.py` (honest writes refused: "is not a blob descriptor in the file"), and `test_a_writer_lands_rows_with_only_what_its_vend_allows` | `services/catalog/src/catalog/services/client_fragments.py:82` (`_BLOB_DESCRIPTOR_CHILDREN`), `_footer_matches`/`_fields_the_footer_names` `:280-325`. The shape is the judge's reader, so this bites only when the catalog runs 15 |
| 4 | `update()` that matches no rows **commits no version** (#10839); delete and merge_insert still do | **BREAKS** | M: 14.0.3 goes v2->v3, 15 stays at v2; delete and merge-update no-match still bump on both | `services/catalog/src/catalog/services/tables/commits.py:670-700` (`captured`: `namespace.staged is None` -> `InternalError("the operation committed no staged version…")`), via `services/catalog/src/catalog/services/tables/writes.py:178`. Predicted from the code and the measurement: an update whose predicate matches nothing answers 500. Not driven through the door (no suite test covers it) |
| 5 | Commit verification (#11379, `rust/lance-table-runtime/src/commit/transaction.rs:746`): when the namespace refuses a staged commit, the client reports **"Commit result for version N is unknown … commit reported a conflict but the manifest at the target version could not be read back"** after 3 verification attempts, and keeps the staging manifest | **BREAKS (client contract)** | S: `test_a_writer_lands_rows_with_only_what_its_vend_allows` (rask's 400 code 13 shows only in a WARN log line), `test_a_lost_commit_race_is_retryable_not_a_server_fault.py` ×3 ("the change landed after 30.3 s", bound 10 s), the stock-client staged-manifest test ("found []") | `packages/lakehouse/src/lakehouse/lancekit/commit_verdict.py`: the full text ("Wrapped error: Commit result for version 4 is unknown: the commit may or may not have been applied; check the table state before retrying: commit reported a conflict but …", measured 2026-12-03) matches none of rask's markers, so it was classed `STORE_UNAVAILABLE`, which tells a caller to retry; it is now `OUTCOME_UNKNOWN`. A stock client no longer sees rask's refusal reason. Candidate upstream report (needs the owner's yes) |
| 6 | Describe's JSON schema keeps timestamp/duration units (#11059): `timestamp:us:UTC`, `duration:s` | **BREAKS (rask's mirror drifts)** | S: `test_a_door_answers_a_table_by_its_own_storage[describe-detailed]` | `services/catalog/src/catalog/core/json_arrow.py:47-63` (`_NAMED`: "timestamp", "duration" with no unit; docstring `:1-20` says the unit is lost). rask mirrors Lance's `arrow_schema_to_json`, and the backend now answers differently. A client-visible change (tell the workbench). `arrow_type` can now read a re-type to a timestamp back |
| 7 | `read_transaction` reads a Rewrite that rewrote an index (#11118) | **FIXES** | M: 15 reads `Rewrite` unaided (14.0.3: `TypeError … missing 3 required positional arguments`). S: the strict-xfail `test_pylance_itself_reads_a_rewrite_that_rewrote_an_index` XPASSes, which is its designed signal | delete `packages/lakehouse/src/lakehouse/lancekit/transactions.py:34-46` (the `_REWRITTEN_INDEX` stand-in and its `setattr`), the xfail test, the `pyproject.toml:202` ruff note, and the PROVENANCE bullet |
| 8 | `dir` backend `insert_into_table(branch=…)` writes to the branch | **FIXES** | M: on 14.0.3 main goes to v2 with 6 rows and the branch stays at 3; on 15 main stays at v1 with 3 rows and the branch goes to v2 with 6 | PROVENANCE bullet "insert_into_table with branch=work appends to main". The catalog's insert door commits through its own handle on the ref (`commits.py` `captured`) for stamping anyway, so nothing has to change; only the recorded defect goes |
| 9 | Writes and checkouts of a **deleted branch** are refused (#10736) | **FIXES (hazard)** | M: 14.0.3 appends through a stale handle of a deleted branch; 15 raises "Ref not found error: branch work does not exist" | branch trash/delete paths (`#868` LH-619). Nothing to delete, but a stale-handle hazard closes |
| 10 | Branch names are validated before any write: over-long names (#10734), and a reserved directory after the first segment (`a/_versions`) | **FIXES + TEST** | M: a 300-char name gave `File name too long` on 14 and `Ref is invalid` on 15. S: all 9 tests in `tests/integration/test_a_branch_cannot_nest_inside_another_branchs_files.py` error at fixture (pylance itself refuses `a/_versions`) | `packages/lakehouse/src/lakehouse/lancekit/branch_layout.py` keeps its rule (older clients, the nesting cases Lance does not judge). The fixtures need another way to plant the hostile state; LH-048's "branch validated after writing the manifest" (#177) is fixed for these cases |
| 11 | `dir` backend implements **`rename_table`**, manifest-backed (#6975) | **NEW** (#869 LH-620) | M: 14.0.3 raises `NotImplementedError`; on 15 `a.t` -> `a.u` keeps the location and answers `u` | `services/catalog/src/catalog/services/tables/rename.py` renames by deregister + register (two steps, hence #869's "an interrupted rename is finished"). A one-commit native rename could remove that window; cross-namespace rename was not measured |
| 12 | `describe_table_version` takes typed requests (#10943), an unknown version is `TableVersionNotFound` (#10826), and the namespace always returns response models (#11113) | **NO EFFECT** (measured) | M: the `dir` backend took only Mappings on 14 and takes models on 15; an unknown version raises `TableVersionNotFoundError` | `commits.py:607-640` (`_CapturingNamespace` reads `dict(request)`, which works on a model). The stock-client suite passes on 15 apart from items 1 and 5 |
| 13 | `versions()` entries gain `manifest_size` (#9102); `Transaction` gains `tag`; `DataReplacement` gains `data_change` (#9705) | **NO EFFECT** / NEW | M | `writes.py:501` builds `Transaction(...)` by keyword. PROVENANCE "not judged: `DataReplacement.data_change`" is now judgeable |
| 14 | Cleanup: `keep_one`/`policy` retention (#10306), `expire_versions` (#9438), tagged versions kept in **automatic** cleanup (#10541), detached versions' files kept (#10611), cleanup from a detached checkout refused (#10331), orphans newer than the floor listed (#8945, #10899) | **NO EFFECT** on the calls; NEW options | M: `cleanup_old_versions` still refuses a tagged old version unless `error_if_tagged_old_versions=False`, and still has `delete_concurrency`. S: the maintenance staged-manifest test fails because 15 now **opens a 0-byte planted `d<id>.manifest`** ("manifest is only 0 bytes") and maintenance's write probe gives up (`maintenance_write_probe_unreadable`) | `services/maintenance/src/maintenance/services/expiry.py`, `table_pass.py:202`. A real detached manifest left by a dead commit is a full manifest, so production impact is not shown; the fixture plants a 0-byte one. Whether rask's listing floor (`lakehouse.lancekit.listing_floor`) still matches #10899 was **not measured** |
| 15 | Opening a damaged manifest raises "Encountered corrupt file … manifest is only N bytes" (#10585) instead of `LanceError(IO): does not have sufficient data` | **TEST** | S: `test_a_tables_orphan_check_holds_its_next_by_what_it_found.py::…[its-manifests]` regex | no production classifier matches either text (grep of `services`, `packages`) |
| 16 | Data overlay files (flag 64) refused at commit unless `LANCE_ENABLE_UNSTABLE_DATA_OVERLAY_FILES` | **TEST** | S: `test_orphan_files.py::test_a_real_overlay_dataset_is_refused_with_the_flag_named`, the forged-fragment `[overlay]` case | rask refuses 64 anyway; the fixtures need the env var |
| 17 | `lance.dataset.Index` moved (now `lance.Index` / `lance._dataset.index`) | **TEST** | S: `services/catalog/tests/test_a_stock_client_commits_every_operation_through_version_create.py:46` ImportError (the whole file failed to collect) | test import only; `AlterColumn`, `Transaction`, `DatasetBasePath`, `Tags`, `Branches` still import from `lance.dataset` |
| 18 | Erasure fixtures: a file deleted under a still-listed version, a MemWAL shard (per-incarnation directory, #10432), and the byte oracle over encoded pages | **TEST (production impact unconfirmed)** | S: 12 cases of `services/catalog/tests/test_erasure_verifies_what_storage_holds.py` ("main v2 must be listed with a file gone…", "the byte oracle must find the identifier before the erasure", `StopIteration` on `dangling:main@2`) | `services/catalog/src/catalog/services/erasure.py`. The set-up states can no longer be built the old way; whether the erasure's MemWAL and dangling-version surfaces still name the right paths on 15 was **not established** |
| 19 | Vector index optimize consolidates differently (#10335, #10755) | **TEST / small behaviour** | S: `services/maintenance/tests/test_index_health.py` `segments_to_merge` 6 vs 5 | `services/maintenance/src/maintenance/services/index_health.py` (what an index-due report names) |
| 20 | `alter_columns` list form | **NO EFFECT (defect stands)** | M: both refuse a list ("'list' object is not an instance of 'dict'") | #177 LH-048 stays as filed |
| 21 | `lance.arrow` without pandas | **NO EFFECT (defect stands)** | M: both raise `ImportError: PandasBFloat16Array` | `pyproject.toml:51-54` keeps pandas |
| 22 | `list_indices()` still deprecated, and `describe_indices()` names the same segment uuids | **NO EFFECT**; #858 unchanged | M: same uuids on 14 and 15 (main only; branch and rewrite cases were not measured) | #858 LH-609 sites `managed_versions.py:688,807`, `committed_files.py:180-181` |
| 23 | Inline deletions (2^19), deletion file paths (2^21), local fragment aliases (2^20), BTree key layout (2^22): not written by default | **NO EFFECT** today | M: a one-row delete on 15 writes `_deletions/*.arrow` with flags `(3,3)` | `features.py` names them; `SUPPORTED` excludes them |
| 24 | Per-store `aws_profile` (#11360) | **work at the bump** | from the 2026-11-22 memory note; in v15 | `packages/lakehouse/src/lakehouse/storage/options.py` and the hostile-environment tests |
| 25 | `~` regex filter ops (#11156); `CASE WHEN` (main only) | **NO EFFECT** | rask hands filters to Lance (`core/query_bounds.py`) | — |
| 26 | `#8518` from_namespace's first describe asks for vended credentials; `#10400` Retry-After kept on throttling | **NO EFFECT expected**, live-unconfirmed | not measured | rask answers Retry-After (`api/load_shed.py`, `lakehouse/problems/ns_errors.py`), and vended describe is a door rask serves. Prove on the live BYO lane |
| 27 | `#10764` `dir` backend publishes S3 markers with conditional PUT; `#11196` ASCII STS session names | **NO EFFECT expected** | not measured on RustFS | RustFS must honour `If-None-Match` on those puts (it does for manifests) |
| 28 | Thread pools: `LANCE_IO_CORE_RESERVATION` defaults to min(2, cpus/4), and AIMD has per-category settings | **NO EFFECT** (rask sets no Lance thread variable) | docs diff | PROVENANCE § The thread pools is stale |

Suite totals (`pytest -m "not e2e" -n 8`, worktree at `5a6d2c7cf`): **pylance 15.0.0 + lancedb 0.42.1: 43 failed,
4157 passed, 10 errors**. Re-running those 31 test files' failures on pylance 14.0.3 left **4 failures**, the same on
both versions and caused by how this harness was run (the OTLP token test, the hostile-environment fresh-process test,
two chart-route tests run with PYTHONPATH rather than an installed workspace). So 49 failures are attributable to
pylance 15, all accounted for in rows 1-6, 7, 10 and 14-19. lancedb 0.42.1 caused no failure.

### Coming after 15 (on `main`, `v16.0.0-beta.*`, unreleased)

To check at the next bump; none is in 15:
- `FLAG_DECIMAL32_AND_DECIMAL64` (2^23, #11593 docs): `features.py` names flags up to 2^22.
- `#11356` validates registered sizes when opening finalized manifests. rask's finalize rewrites manifest bytes
  (`manifest_bytes.with_manifest_version`), so this needs measuring.
- `#11543` rejects stale tag updates, and S3 tag retargets send `If-Match` (`aws_conditional_put`, default `etag`).
  RustFS must enforce `If-Match` for the tag door (`services/catalog/src/catalog/services/tables/refs.py:269`).
- `#11326` rejects clones and branches of detached versions (rask only reads detached ones); `#11657` gives each
  transaction file a fresh per-attempt name; `#11469` adds `page_token` for descending version listings; `#11833` and
  `#11352` handle Unicode tag keys.

## 4. Stale vendored `lance_docs` pages

`ns_catalog/`: **none stale** (pin = upstream `main`).

`lance/` (pinned `f9fd19edf`, 2026-11-22). Changed by `v15.0.0`: `format/table/index.md` (deletion Arrow file is
`UInt32Array`), `format/table/row_id_lineage.md` (bitmap is least-significant-bit first), `format/table/transaction.md`
(Clone deep copy; Update covers merge-insert), `guide/object_store.md` (streaming download resume),
`guide/performance.md` (core reservation, per-category AIMD), `guide/read_and_write.md` (RetentionPolicy naming).
Changed again by `main` (30 pages in all, +1226/−214): `format/table/versioning.md` (2^23),
`format/table/schema.md` (decimal32/64), `format/file/versioning.md`, `format/file/encoding.md` (+638 lines),
`format/table/mem_wal.md` (Restore), `format/index/scalar/json.md`, `list_element.md`, `guide/tags_and_branches.md`
(If-Match, Unicode tag keys, local tag locks), `guide/object_store.md` (client backoff, `aws_conditional_put`, Azure
URIs), `guide/observability.md`, `guide/read_and_write.md` (CASE WHEN, `LANCE_ENCODING_BOUNDED_DICT`, total-hits),
`guide/row_ids.md` (Python `migrate_to_stable_row_ids`), `guide/vector_search.md`, `guide/full_text_search.md`,
`guide/distributed_indexing.md`, `guide/arrays.md`, `guide/json.md`, `integrations/*`, `quickstart/*`, `sdk_docs.md`.

`PROVENANCE.md` claims that pylance 15 makes false: "eighteen flags" (15 writes 2^18); the `read_transaction`
TypeError (fixed); `insert_into_table branch=work appends to main` (fixed); `DataReplacement.data_change` not possible
(now present); the thread-pool reservation; `create_namespace` raising AlreadyExists for every mode (now honoured);
the blob-v2 reader shape. New facts to record: update matching no rows commits nothing; `rename_table` implemented;
`versions()` has `manifest_size`; "commit result unknown" on a refused commit; the `aws_profile` option.

## 5. Measurements (exactly what ran)

Throwaway uv-managed environments, Python 3.15.2, local file datasets, `PYTHONDONTWRITEBYTECODE=1`, `python -I`. The
script names below (`m/*.py`) are the scratch scripts of that session and are not kept:

- `venv14`/`venv15`: `uv venv -p 3.15` + `uv pip install pylance==14.0.3|15.0.0 lance-namespace==0.13.0 pyarrow numpy pydantic pandas`.
- `m/flags.py`: a stable-row-id 2.2 table taken through create, append, delete, update, merge_insert, a BTREE and a
  BITMAP index, compact, add_columns, tag, branch and shallow clone. Each version's flags and refusal were read with
  rask's own `lakehouse.lancekit.features` (imported by `sys.path` from the repo), and pylance's `read_transaction`
  was called on each → rows 1, 7, 13, 23.
- `m/tx.py`: field numbers of every manifest and `_transactions/` file through rask's `manifest_bytes`/`manifest_wire`
  → identical on 14 and 15 (Transaction V2 not written).
- `m/make15.py` + `m/use14.py`: a table indexed on 15, then append, delete, cleanup and compact on 14 → row 1's
  one-way door.
- `m/ns.py`, `m/br.py`: `lance_namespace.connect("dir", {root, inline_optimization_enabled=false,
  dir_listing_enabled=false})`, as `catalog/core/config.py:222-255` builds it → rows 2, 8, 11, 12.
- `m/misc.py`, `m/noop.py`, `m/blob.py`: alter_columns forms, the cleanup signature and tagged refusal, tags, branch
  names, a deleted-branch write, no-op update/delete/merge, `Transaction`/`DataReplacement` fields, the blob file
  schema through `LanceFileReader` → rows 3, 4, 9, 10, 13, 14, 20.
- `lance.arrow` without pandas: a fresh venv per version with `pylance pyarrow numpy` only → row 21.
- The offline suite: `uv export --frozen --all-packages --all-groups --no-emit-workspace` (reads the lock, writes
  nothing to the repo), installed into `venvT` with `pylance==15.0.0`, `lancedb==0.42.1`, and into `venvB` unchanged.
  Workspace sources were reached by `PYTHONPATH` (`packages/*/src`, `services/*/src`).
  `python -m pytest -p no:cacheprovider -m "not e2e" -n 8 -W ignore::DeprecationWarning` from the worktree ran
  everything on `venvT`; the failures were then re-run on `venvB`. The stock-client file was re-run with a scratch
  plugin (`-p lance15shim`) that aliases `lance.dataset.Index = lance.Index`, to get past its import.

## 6. Proposed upgrade order and its proof

0. **Now, on 14.0.3 (no bump):** tell client authors (the workbench) that an index built with pylance 15 on a rask
   table is refused at `version/create`. Two changes can land before the bump and are correct on both versions: send
   the backend a create with no mode (row 2, a zero-trust fix, pre-approved by CLAUDE.md), and #858 (`describe_indices`).
1. **The bump row** (pylance 15.0.0, lancedb 0.42.1; lance-namespace stays 0.13.0; one commit, no shims):
   `SUPPORTED |= FLAG_ROW_ADDR_INDICES`, after compaction, GC, the orphan scan and erasure are measured on a flagged
   table (row 1); the blob-descriptor shape (row 3); update-matches-nothing answers `updated_rows=0` at the unchanged
   version and announces no write (row 4); an "outcome unknown" verdict in `commit_verdict` that is not a retryable
   conflict (row 5); `json_arrow` units (row 6); delete the `read_transaction` stand-in and its xfail test (row 7);
   rework the fixtures of rows 10 and 14-19; `aws_profile` hostile-environment cases (row 24); re-vendor `lance_docs/`
   and rewrite PROVENANCE's measured lists on 15.
2. **Proof:** `make test` (the full offline suite at 0 failures);
   `services/catalog/tests/test_a_stock_client_commits_every_operation_through_version_create.py` and
   `test_a_lost_commit_race_is_retryable_not_a_server_fault.py`; `tests/integration/test_spec_conformance.py`;
   `tests/integration/test_a_namespace_mode_does_what_the_spec_says.py` (row 2's grants);
   `packages/lakehouse/tests/test_a_rewrite_that_rewrote_an_index_reads_back.py`; `make check`; the Dagger lanes; then
   deploy and read back live with the e2e lanes `tests/e2e-py/test_a_bring_your_own_pipeline_runs_end_to_end.py`
   (driven by a pylance-15 client that builds a BTREE index and commits through `version/create`) and
   `tests/e2e-py/test_the_catalog_is_correct.py`.
3. **Upstream reports (the owner's yes first):** a namespace refusal surfaced as "commit result unknown" (row 5), and
   `compact_files` on 14.0.3 ignoring an unknown writer flag (row 1).

## Could not confirm

- The update door answering 500 on a no-match update (row 4) was inferred from `commits.py:670-700` and the measured
  pylance behaviour; it was not driven through the HTTP door.
- Whether rask's maintenance (compaction gate, expiry, orphan scan) and erasure are correct on a 2^18 table: not
  measured; only the refusals were seen.
- Production impact of rows 14 and 18 (detached-manifest opening, the erasure's MemWAL and dangling-version surfaces):
  only fixture failures were seen.
- `describe_indices` vs `list_indices` on a branch and after a rewrite (#858): only main was measured.
- Native `rename_table` across namespaces, and its behaviour under concurrency: not measured.
- The `listing_floor` interaction with #8945/#10899: not measured.
- Anything against RustFS or S3 (rows 26, 27 and the v16 `If-Match` tag change): everything ran on local files and
  the suite's moto.
- The deep-OR-chain planner crash (LH-278), Clone-transaction panics on 12 (both read fine here), timings, and thread
  pools on 15: not re-measured.
- lancedb 0.42's release notes were not read; only its `requires_dist` was, plus the suite's lancedb tests passing on it.
