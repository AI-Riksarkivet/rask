# `lance_docs/` — where these files came from

This tree is VENDORED upstream documentation. It is cited as the authority for what is idiomatic to Lance and
lance-namespace, so a reader has to be able to tell which version of the contract they are reading.

**Re-vendoring is how a contract change reaches this repo.** Upstream ships breaking changes under an unchanged
`info.version` (the `spec.yaml` entry below), so "1.0.0 both sides" is not evidence of agreement.

## Two upstream trees, verbatim

Each is the upstream `docs/src/` directory as it stands at the commit named, every file kept (images included) but
`lance/community/cards/` (32 MB of contributor photographs, which no page of the format or guide reads), nothing
edited; the repo's pre-commit hooks trim trailing whitespace and add final newlines.

| Directory | Source | Pinned at | Read by |
| --- | --- | --- | --- |
| `lance/` | [`lance-format/lance`](https://github.com/lance-format/lance) `docs/src/` | `main` at `cf146835cde2df718b67df3c7bfe316f3e64e4d8` (2026-12-19) | citations across the estate |
| `ns_catalog/` | [`lance-format/lance-namespace`](https://github.com/lance-format/lance-namespace) `docs/src/` | `main` at `a13c746bdf369b62d4fc583357564f0cddfad667` (2026-10-23) | `tests/integration/test_spec_conformance.py` and criterion 2's `tests/e2e-py/test_the_catalog_is_correct.py` read `ns_catalog/spec.yaml` |

The site's Lance Reference pages (`docs/lance/file-format.md`, `guide.md`, `namespace.md`) embed every page of
`lance/format/`, `lance/guide/` and `ns_catalog/` in tree order, so a re-vendoring that adds or removes a page
regenerates those three lists.

**What is not vendored.** lance-ray's docs, LanceDB's rendered Python API reference and the blog posts on multi-base,
branching and blob v2 have no copy here. A claim once taken from them is cited to a page of these two trees, or to the
installed package (pylance's own docstrings, measured behaviour), or to lance-ray's upstream `docs/src/` by file name.

## These docs run ahead of the installed pylance

`lance/` is `main`, and the lock holds pylance 15.0.0. The docs therefore describe behaviour the installed package does
not have, and a claim taken from them is settled on pylance 15.0.0 before rask relies on it (CLAUDE.md: "or by
measuring on the installed pylance"). Measured examples of the gap:

- **The feature-flag table allocates twenty-seven flags** (`lance/format/table/versioning.md` § Current Feature Flags,
  `2^0` through `2^26`; the docs support `2^20`, `2^23` and `2^26` and keep `2^12`, `2^22`, `2^24` and `2^25` reserved).
  pylance 15.0.0 knows twenty-three (`FLAG_UNKNOWN = 1 << 23`, `rust/lance-table/src/feature_flags.rs` at v15.0.0),
  supports all but `2^12`, `2^20` and `2^22`, which it masks as reserved, and `2^6` and `2^9` only behind an opt-in
  (`supported_flags_when`). `lakehouse.lancekit.features` names the twenty-three and supports `2^18` above `2^13`
  (`FLAG_ROW_ADDR_INDICES`, which pylance 15.0.0 sets on every scalar index of a stable-row-id table); a table carrying
  any other is refused by name. `2^23` (Decimal32/Decimal64), `2^24` (index feature flags), `2^25` (index minor
  versions) and `2^26` (a persistent `table_uuid`, opt-in at create, `lance/format/table/index.md` § Table UUID) wait
  for the pylance 16 upgrade (LH-640, #913).
- **A fragment may name its deletion file by path** (`lance/format/table/index.md` § Deletion Files,
  `FLAG_DELETION_FILE_PATHS`). pylance 15.0.0 writes none by default (a one-row delete writes `_deletions/*.arrow` under
  flags `(3, 3)`, measured 2026-12-03); the vend's `_deletions/*` glob covers such a file, and where rask derives a
  deletion file's path from its fragment id it reads the form 15.0.0 writes.
- **The scan read-ahead is sized from the cgroup memory limit** (`lance/guide/performance.md:304-308`). pylance 15.0.0's
  default is a fixed 2 GiB (`rust/lance-table-runtime/src/fragment/read_defaults.rs:70` at v15.0.0); the catalog sets
  its own bound at boot either way (`catalog.main.bound_lance_scans`).
- **The table layout adds `_blobs/{UUID}.blob`** (`lance/format/table/layout.md` § Basic Layout), Managed blob
  payloads under `FLAG_MANAGED_BLOBS`. pylance 14.0.3 writes them: a table created with schema metadata
  `lance.blob.managed = "true"` carries flags `(16386, 16386)` and a `_blobs/` directory (measured 2026-11-17). The
  catalog serves none: every door refuses the key (`catalog.core.formats.FLAG_LOCKING_KEYS`), every flag gate refuses
  `2^14`, and the vend allow-list (`lakehouse.lancekit.table_layout.WRITER_PUT_GLOBS`) names no `_blobs/*`. Serving them needs
  the directory judged there, and in the orphan scan, before a table may opt in.
- **Repacking a fragment's columns** (`lance/guide/read_and_write.md` § Repack columns: `max_data_files_per_fragment`,
  `scope`, `dataset.stats.column_layout_stats()`, and a compaction that commits two versions). Holds on pylance 15.0.0:
  `compact_files(scope="repack_columns", max_data_files_per_fragment=1)` made one data file of two, and the stats call
  answers each fragment's file count, sizes and dead slots (measured 2026-12-23). pylance 14.0.3 had neither.
- **Moving a table to stable row ids** (`lance/guide/row_ids.md:66`: `LanceDataset.migrate_to_stable_row_ids`). pylance
  15.0.0 has no such method (measured 2026-12-23), so a table still gets stable row ids only when it is created.
- **`packed`.** `lance/format/file/encoding.md` § Compression Configuration says the knob takes any string; pylance
  13.0.0 packs a struct on `true`, `1`, `yes` or `on` in any case and ignores every other value, while a 2.0 file packs
  on any value (measured 2026-10-26, `catalog.core.encoding`).
- **A new Blob v2 table is Managed by default** (`lance/format/table/blob.md` § Capability and compatibility,
  `lance/guide/blob.md`; in v16.0.0-rc.2): a create whose schema holds a Blob v2 field at file version 2.2 or 2.3 records
  `lance.blob.managed = "true"` and sets `2^14` unless the creator writes `"false"`. pylance 15.0.0 makes a table
  Managed only on request (measured 2026-11-17, above). rask refuses the key and the flag, so on pylance 16 a blob table
  is refused at create until LH-640 (#913) decides.
- **A single-PUT data file is written create-only on S3** (`lance/guide/object_store.md:368-371`, in v16.0.0-rc.2):
  `If-None-Match: *` on an ordinary V2 data file under a generated name. Multipart uploads, blob, deletion and index
  files are not covered. pylance 15.0.0 does not send it; whether RustFS honours it is unmeasured (LH-640).
- **Ref writers coordinate through `_refs/intents/`** (`lance/format/table/branch_tag.md`, `lance/guide/tags_and_branches.md`;
  on `main` after v16.0.0-rc.2): a writer puts, lists and deletes intent records there, and an abandoned record never
  expires. pylance 15.0.0 writes none.
- **Moving a tag sends `If-Match` on S3** (`lance/guide/object_store.md:350`, `aws_conditional_put`, default `etag`).
  Whether RustFS enforces it is unmeasured, and the tag door (`catalog.services.tables.refs`) will rest on it.
- **Opening a finalized manifest checks the file sizes it registers** (lance #11356, on `main` on 2026-12-03, after
  v15.0.0). The catalog rewrites a staged manifest when it finalizes it (`catalog.core.manifest_bytes`), so the upgrade
  measures that.
- **File format 2.3 is stable** (`lance/format/file/versioning.md`, in v16.0.0-rc.2). rask creates at 2.2
  (`lakehouse.lancekit.features.CREATE_FILE_VERSION`).
- **The functions a caller's SQL may call change with each release.** The catalog bounds what an expression builds by a
  rule per function (`catalog.core.expression_bounds`); one with no rule is taken to answer no more than its arguments
  together and 128 bytes. `services/catalog/tests/test_no_expression_builds_more_than_its_rule_counts.py` builds each of the
  394 names in `pylance_15_functions.txt` beside it and holds the answer to its rule. At an upgrade that test and list
  replace reading the names by hand: write the new release's names to the list, run the test, and give a rule to each
  function it reports. The test does not see a function that parses a text by recursion. The docs already
  name `filter_elements` and `transform_elements`, which 15.0.0 lacks and the rules cover, and slices (`items[2:4]`,
  `lance/guide/read_and_write.md`), which 15.0.0 refuses and the catalog refuses too (measured 2026-12-23).
- **SSE-C is a documented algorithm** (`lance/guide/object_store.md:361`, `:364`). pylance 15.0.0 already accepts it
  with a key and refuses an algorithm outside the four when the store client is built (measured 2026-12-19); rask
  offers the other three (`lakehouse.storage.objectfs`).

### Pages that the installed pylance contradicts

Measured 2026-11-12 on pylance 13.0.0 and lance-namespace 0.11.1, on local datasets. Each is a page to read with its
correction, and the correction is what rask relies on. Re-measured on pylance 14.0.3 and lance-namespace 0.13.0,
2026-11-17: the shallow clone's base paths, a branch's own data files, the error codes, the missing `.proto`, the
branch ref file's `version_mapping`, cleanup's refusal of a tagged version, the `compaction_mode` spellings,
`LANCE_FTS_TARGET_SIZE` and the percent-encoded ref file name hold as written. The copied dataset and the absent
fragment tree were not re-measured.

- **A shallow clone's base paths** (`lance/format/table/layout.md` § Shallow Clone gives the clone root at id 0 and the
  source at id 1, named after its tag, with new files at `base_id: 0`). `shallow_clone` writes one base path, id 0, with
  no name, naming the source's root even when cloned from a tag; inherited files carry `base_id` 0 and the clone's own
  files carry none and resolve under the clone's root.
- **A branch's own data files** (`lance/format/table/branch_tag.md` § Branch layout lists `_versions`, `_transactions`,
  `_deletions` and `_indices`). A written branch holds `tree/<branch>/data/*.lance` too, and its base path 0 is the
  parent's root as an absolute path, through which its inherited files resolve.
- **A copied dataset** (`lance/format/table/layout.md`: a copied dataset "will function immediately"). Holds for a
  dataset with no base paths: after copying a root and removing the original, main reads, and a branch (or a shallow
  clone) fails `Not found` on its inherited files, which resolve through the original root's absolute path.
- **The error codes** (`ns_catalog/namespace/operations/errors.md` lists 0 to 21). `spec.yaml` and lance-namespace
  0.13.0 define 22 (`TableBranchNotFound`) and 23 (`TableBranchAlreadyExists`); cite `spec.yaml`.
- **Unrendered message tables.** `lance/` holds 79 placeholders (77 `%%% proto.message.* %%%`, 2
  `%%% mem_wal.message.* %%%`), and pylance 15.0.0 ships no `.proto`, so a message's field numbers are measured or read
  off the binary, never off these pages (`lakehouse.lancekit.manifest_wire`).
- **A branch's ref file** (`lance/format/table/branch_tag.md` § Branch File Format). `_refs/branches/<branch>.json` also
  carries `identifier.version_mapping`, a list of `[version, uuid]` pairs, which the page's field table omits.
- **`lance.auto_cleanup.delete_concurrency`** (`lance/guide/read_and_write.md`). pylance 14.0.3's
  `cleanup_old_versions` takes `delete_concurrency`, as the page says; whether the table config key is parsed was
  measured on 13.0.0 (never) and not since.
- **Tagged versions and cleanup** (`lance/guide/read_and_write.md`: tagged versions are exempt). `cleanup_old_versions`
  refuses the whole call when an old version is tagged unless `error_if_tagged_old_versions=False`; with it, it cleans
  the untagged versions and keeps the tagged one. Every age-bounded reclaim rask runs passes it (maintenance's expiry,
  `maintenance/run`, the erasure's, the namespace index's); `version/delete` names its versions and passes `True`, so a
  tagged one refuses the range whole.
- **`lance.compaction.compaction_mode`** (`lance/format/table/table_config.md`) takes `reencode`, `try_binary_copy` and
  `force_binary_copy`, where the page spells them with hyphens. A wrong value is refused when a compaction runs, not when it is stored; every
  door refuses a `lance.compaction.*` key ([[LH-538]]).
- **The `fmindex` scalar index** (`lance/format/index/scalar/fmindex.md`) is asked for as `index_type="FM"` and listed as
  `Fm`: pylance 15.0.0 builds, commits, optimizes and drops one (measured 2026-12-23). `MINHASHLSH` builds on 14.0.3.
- **The fragment tree** (`_bt/`, flag 4096, listed in `lance/format/table/layout.md` § Basic Layout): pylance 13.0.0
  wrote none, and no write measured on 14.0.3 set the flag, as its own page says of released Lance, so the vend allow-list and the orphan scan name no `_bt/`.
- **`LANCE_FTS_TARGET_SIZE`** (`lance/format/index/scalar/fts.md` § Configuration) is not read; the other documented
  `LANCE_FTS_*` settings are.
- **Branch and tag names** (`lance/format/table/branch_tag.md`). A branch's ref file percent-encodes every character a
  file name cannot hold as it stands (`ä` is `%C3%A4.json`), not only `/`; Unicode letters are accepted in branch and
  tag names; a branch name may start or end with `.`. pylance 15.0.0 refuses, before any write, a name longer than a
  file name and one whose segment after the first is a dataset directory (`a/_versions`: "Ref is invalid"), and reads
  a branch an older client made under such a name. The catalog's create door holds a branch to its own rule
  (`lakehouse.lancekit.branch_layout`, [[LH-203]]), which also judges `_refs` and `tree` and what older clients wrote.

### Measured on pylance 15.0.0 and lance-namespace 0.13.0

For LH-631 (#885), on local datasets, 2026-12-02 and 2026-12-03. What changed from 14.0.3, and what rask does about it:

- **A scalar index on a stable-row-id table sets writer flag `2^18`** (`FLAG_ROW_ADDR_INDICES`), which compaction keeps:
  flags `(3, 262147)` after `create_scalar_index`, `(2, 262146)` after a compaction. Compaction, cleanup, the orphan
  scan and an erasure were run on such a table; `lakehouse.lancekit.features.SUPPORTED` holds it.
- **`create_namespace` honours its mode in the `dir` backend**: `ExistOk` on a standing namespace answers it, and
  `Overwrite` raises `UnsupportedOperationError`. The catalog's create door judges the mode itself, so an `ExistOk`
  that keeps a namespace grants its caller nothing.
- **The raw file reader returns a Blob v2 descriptor as one packed struct** of its five children, all non-null
  (`lance/format/table/blob.md` § Data File Schema), for a file pylance 14.0.3 or 15.0.0 wrote; 14.0.3 returned an empty
  struct with the children beside it. The commit judge reads it so (`catalog.services.client_fragments`).
- **`update()` matching no row commits no version** and answers `num_rows_updated: 0`; `delete`, `update_config` and
  `update_schema_metadata` still commit. The update door answers 0 rows at the version it planned on and announces no
  write.
- **A namespace that refuses a staged commit leaves the client "Commit result for version N is unknown: the commit may
  or may not have been applied"** (`rust/lance-table-runtime/src/commit/transaction.rs:746` at v15.0.0) after three
  reads of the target manifest, and the namespace's reason only in a WARN log line. `lakehouse.lancekit.commit_verdict`
  names it `OUTCOME_UNKNOWN`, neither retryable nor an outage. The catalog's own capture answers that read itself
  (`tables.commits._CapturingNamespace.describe_table_version`).
- **`describe`'s JSON schema keeps temporal units**: `timestamp:<s|ms|us|ns>:<zone or ->`, `duration:<unit>`, with
  microseconds and no zone spelled `timestamp` and `duration` (`catalog.core.json_arrow`).
- **`read_transaction` reads a `Rewrite` that rewrote an index**, and **the `dir` backend's `insert_into_table` with
  `branch=` writes to the branch**; writes and checkouts of a deleted branch are refused ("Ref not found").
- **A compaction on a branch that inherited a BTREE index rewrites it under the branch's own `_indices/`** and the
  branch answers through it
  (`test_a_compaction_of_a_branch_holding_an_inherited_index_lands_and_the_index_answers_on_the_branch`).
- **`create_branch` writes the branch's ref before it clones the source into it**, so a branch is listed before it can
  be checked out. A checkout of a listed branch whose directory holds no version answers `TableBranchNotFound` (22),
  as Lance's namespace-backed store reads a chain with no version (`catalog.core.namespace._branch_checkout_error`).
- **`rename_table` is implemented in the `dir` backend**, keeping the location. The catalog's rename door does not use
  it.
- **Cleanup reads detached manifests**: one left by a real detached commit survives `cleanup_old_versions`, and a
  0-byte one fails the open "Encountered corrupt file … manifest is only 0 bytes", as a damaged manifest does ("only
  N bytes").
- **A MemWAL's directory carries an id** (`_<dir id>_mem_wal/`, `lance/format/table/layout.md`).
- **Data overlay files (`2^6`) are refused at commit** unless `LANCE_ENABLE_UNSTABLE_DATA_OVERLAY_FILES` is set in the
  committing process, read per call.
- **An IVF index's `optimize_indices` keeps a delta per round**: five append-and-optimize rounds leave six segments, where
  14.0.3 left five.
- **`aws_profile` is a storage option** defaulting to `AWS_PROFILE`: a process naming no store lists at the profile's
  endpoint, signed with its keys for its region. Options that name the endpoint, region and key pair, as every
  `lakehouse.storage.options.StorageOptions` does, are not moved by it
  (`packages/lakehouse/tests/test_explicit_credentials_beat_the_ambient_environment.py`).
- `lance.dataset.Index` moved to `lance.Index`; `versions()` entries carry `manifest_size`; `Transaction` carries
  `tag` and `DataReplacement` `data_change`; `list_indices()` is still deprecated, and rask reads `describe_indices()`.

### Measured on pylance 14.0.3 and lance-namespace 0.13.0

For LH-595 (#831), on local datasets, 2026-11-15 and 2026-11-17. What changed from 13.0.0, and what rask does about it:

- **A compaction of a stable-row-id table rewrites a BTREE index** under a new uuid (BITMAP, LABEL_LIST and INVERTED
  are not rewritten). A materialising compaction leaves a deleted row's key out of the rewritten BTREE; a BITMAP
  segment keeps it after cleanup. `optimize_indices()` after a delete commits nothing. ADR 0138's rule, drop or
  rebuild every index, stands.
- **A compaction on a branch that inherited a BTREE index commits a version no reader can open**: the rewritten
  index's files are written under `tree/<branch>/_indices/<uuid>/` and its entry still names base 0, the parent's
  root, so a query the index serves fails `Not found`. Not filed upstream. `version/create` refuses such a commit from
  any client (`managed_versions._refuse_an_index_read_elsewhere`), and an erasure job drops the index before it
  compacts. pylance 15.0.0 no longer writes it (below).
- **`DirectoryNamespace.namespace_exists` on a table's id raises `NamespaceNotFoundError`**, where 13.0.0 answered
  present.
- **The bundled REST client sends POST** for `count_rows`, `tags/list` and index stats, as `spec.yaml` says, so the
  catalog serves each spec operation at the spec's method only. The client implements 51 of the 54 operations; the
  three it leaves to the base class are `update_field_metadata`, `batch_create_table_versions` and `batch_commit_tables`.
- **pylance writes managed blobs**, which the catalog refuses (above): schema metadata `lance.blob.managed = "true"` at create stamps `(16386, 16386)` and
  writes `_blobs/`. No other create, append, delete, update, merge, schema change, index build, compaction, tag, branch
  or config write sets a flag above `2^13`, and `lance.row_lineage.spill` with an append stamps none (`(2, 10)`).
- **The inline transaction is written at manifest field 23 only**: the field holds 0 on an Append's manifest and 151
  on a CreateIndex's, field 21 is absent from both, and `catalog.core.manifest_bytes` reads the transaction from each
  (it reads field 23 first and field 21 after it).
- **A write that names neither** writes file version 2.2 with no stable row ids (`write_dataset(table, uri)`: flags
  `(0, 0)`). Every create the catalog makes names both (`lakehouse.lancekit.features.CREATE_FORMAT`).
- `cleanup_old_versions` takes `delete_concurrency`; `compact_files(defer_index_remap=True)` is refused on a
  stable-row-id table; `MINHASHLSH` builds.
- lance-namespace 0.13's `MergeInsertIntoTableRequest.on` and the urllib3 client's `merge_insert_into_table` take the
  key as a list; a string is refused by the model.

Held as before, measured again on 14.0.3: an append at another file version stamps flag 256 (`(258, 258)`), and
lancedb 0.41.0 opens such a table; `update`, `delete`, `add_columns`, `alter_columns`, `drop_columns`, `drop_index`,
`compact_files` and `optimize_indices` take no transaction properties; `LanceDataset.commit` keeps a caller's
transaction uuid; `cleanup_old_versions` deletes `_transactions/` files and refuses a tagged old version unless
`error_if_tagged_old_versions=False`; a same-type `alter_columns` re-mints the field id and drops its metadata; Lance
accepts dropping the declared primary key; `register_table` at an absent location is accepted and keeps no properties;
`tags.get_version` answers the version alone; `LanceFileReader` cannot project a file holding a blob-v2 column;
`add_bases` writes `is_dataset_root` as given; a branch's ref file is percent-encoded and carries
`identifier.version_mapping`; the cleanup floor keeps `_transactions/` and `_deletions/` files above it; a read of an
overlapping index's statistics still migrates the table unless `LANCE_AUTO_MIGRATION` is `false`.

Held by tests that drive pylance itself and pass on 15.0.0: managed versioning's detached copy, the finalize's
put-if-not-exists and a lost commit's outcome
(`services/catalog/tests/test_a_stock_client_commits_every_operation_through_version_create.py`,
`test_a_lost_commit_race_is_retryable_not_a_server_fault.py`), flag 16 on a shallow clone
(`packages/lakehouse/tests/test_maintenance_features.py::test_a_shallow_clone_sets_the_base_paths_flag`), `tracked_files` over old
versions (`services/maintenance/tests/test_orphan_files.py::test_the_scan_names_exactly_the_files_no_retained_version_tracks`) and the
maintenance index readers (`services/maintenance/tests/test_index_health.py`). `explain_cleanup_old_versions` counts the versions a
cleanup at the same age would remove and leaves a tagged one out (measured: 4 of 6 with one tagged). Flag 64 (data
overlay files) is set by no release build, so nothing writes it to measure.

Not possible through pylance 14.0.3, so not judged: a BTree over `_rowid` (`KeyError`). A client's `DataReplacement`, which
carries `data_change` on pylance 15.0.0, is judged by comparing the new values with the old ones.

**Not re-measured on 14.0.3 or 15.0.0.** These are still as measured on 12.0.0 or 13.0.0, and each inline comment names its
release: the timings and thread-pool figures (the retry budgets against a store that drops or never answers, the
124.9 s and 182.6 s bounds, the memory peaks, § The thread pools below); the races (a tag created during a cleanup,
concurrent renames, row-id order under racing appends, the merge that drops its key check, § Transaction properties);
what needs a counting or faulting store (the request counts of a pass and of an open, the store-fault message texts,
endpoint scheme handling); the crash measurements (a pyarrow offset past its buffer, 150,000 OR terms); the spelling
hazards `lakehouse.lancekit.base_refs` refuses; and every `rust/...` source line cited at `v12.0.0` or `v13.0.0`.

## `ns_catalog/spec.yaml`

`tests/integration/test_spec_conformance.py` checks that every operation in the vendored copy has a served catalog route.
Nothing checks the copy itself: not whether it still matches upstream, nor whether the pin above names the commit its
bytes came from. Comparing the copy with upstream is a network check, and no scheduled job runs one.

**The copy is at the installed SDK's minor.** The lock holds `lance-namespace` 0.13.0, because pylance 15.0.0 declares
`lance-namespace>=0.13.0,<0.14` (its installed `METADATA`, read 2026-12-03). This copy carries `v0.12.0`'s
`merge_insert` `on` as a repeatable array (`eb1de88e`, `feat(spec)!: allow multiple columns for the merge insert on
key`) and `v0.13.0`'s optional `minimum_nprobes` / `maximum_nprobes` query fields, and the installed model carries
both: the catalog's `merge_insert` door reads `on` as that array into the request (LH-537,
`catalog/api/v1/endpoints/data.py`).

**The namespace prose is not the route authority; `spec.yaml` is.** `ns_catalog/namespace/supported-catalogs/lance-rest.md`
gives operations at paths the OpenAPI contradicts (read 2026-10-26 on this copy, lines 707-933); measured 2026-09-20,
16 of the 47 operations the prose documented were at such paths (`.../index/create` for `create_index`, `.../tag/create` for `tags/create`, `.../count` for `count_rows`,
`.../merge-insert` for `merge_insert`, `.../schema/metadata` for `schema_metadata/update`, `query/analyze` and
`query/explain` for `analyze_plan` / `explain_plan`), while `spec.yaml`, the generated
`lance_namespace_urllib3_client` and the deployed catalog agreed on 54 paths. Cite `spec.yaml` for a route; the prose
is for vocabulary, error codes and semantics.

The per-model pages under `ns_catalog/namespace/operations/models/` are generated from the spec upstream; where one and
`spec.yaml` disagree, `spec.yaml` is the one the conformance test reads.

## Measured against the installed release

### A dataset's default file format version is fixed at create; each data file's is not

The guide says so itself (`lance/guide/blob.md:24-27`: "Append and compaction can select another exact `2.x` version
without rewriting existing files or changing that default"; `lance/guide/data_types.md:53` calls it the dataset's default). Measured on pylance 12.0.0, 2026-09-25, on local tables at 2.1 and 2.2 with stable row
ids:

- An append (`write_dataset(mode="append")` or a committed `LanceOperation.Append`), or a committed
  `LanceOperation.Overwrite`, whose files were written at ANOTHER version keeps the manifest's version, writes the files
  at the named one, and sets reader and writer flag 256 (`FLAG_MIXED_DATA_FILE_VERSIONS`,
  `lance/format/table/versioning.md` § Current Feature Flags). The flag is sticky: it survived deleting the foreign
  rows, a `write_dataset` overwrite and `compact_files` back to a single file version.
- `merge_insert`, `delete`, `add_columns`, `update`, `compact_files` and an overwrite that names no version keep the
  manifest's version. `write_dataset(mode="overwrite", data_storage_version=X)` moves it to X; it does not set flag 256,
  and on a table that already carries the flag it does not clear it.
- From pylance 13.0.0, `update()`, `merge_insert().data_storage_version()` and `compact_files()` also take a
  `data_storage_version`, which can stamp the flag: measured 2026-10-12 (only `update` was run),
  `update(data_storage_version="2.1")` on a 2.2 table leaves flags `(258, 258)`. No rask code passes it, and a stock
  client's `update` is judged at `version/create`, which refuses the files that would set it.

`lakehouse.lancekit.features.describe_foreign_data_file_versions` names the files that would set it.

### The thread pools

`lance/guide/performance.md:117-135` sets two widths, and both hold as written. The I/O parallelism is the object
store's, a count of requests in flight rather than of threads (8 on a local store, 64 on a cloud one, `LANCE_IO_THREADS`
to override), and the compute pool is the tokio runtime
`lance-cpu`, which `LANCE_CPU_THREADS` sizes. Every pool Lance sizes by CPU count counts the cgroup quota, so the
lakehouse sets no Lance thread variable ([[LH-250]]). The pools in a lakehouse process that size themselves to the
visible CPUs instead are numpy's OpenBLAS and pyarrow's CPU pool, which the image runs one thread wide
(`OMP_NUM_THREADS=1` in `.docker/rest-catalog.dockerfile`, measured at build by `.docker/pool-gate.py`). The CPU-sized
pools, from the pylance 13.0.0 source (tag `v13.0.0`):

- **`lance-cpu`** (`rust/lance-core/src/utils/tokio.rs:78-87`): one worker and up to N blocking threads, kept for the
  life of the process. N is `LANCE_CPU_THREADS`, otherwise `num_cpus::get()` less `LANCE_IO_CORE_RESERVATION` (2), and 1
  on two CPUs or fewer (`:19-43`); `num_cpus::get()` counts the cgroup quota.
  The re-vendored page gives pylance 15's reservation instead: a quarter of the CPUs, rounded down and capped at 2,
  none on three CPUs or fewer (`lance/guide/performance.md:125-135`); not re-measured.
- **`lance_background_thread`**, pylance's executor (`python/src/executor.rs:44-48`; `lance_backgroun` in
  `/proc/*/task/*/comm`, which keeps 15 characters): a default tokio runtime, one worker per available CPU, plus blocking
  threads started on demand that end after 10 s idle. Under load its count follows the work's concurrency, not the CPUs.
- **rayon's global pool**, on unnamed threads, which carry the process name: an index build's compute runs there, not on
  `lance-cpu`. With `RAYON_NUM_THREADS=1`, an IVF_PQ build that took 6 s ran on one thread for 48 s.

Measured on pylance 13.0.0, numpy 2.4.6 and pyarrow 25.0.0, 2026-10-31, on a 20-CPU aarch64 host. Each row is one fresh
process per run that writes a 200,000 x 128 float32 local table, scans it, builds an IVF_PQ index (16 partitions) and idles
12 s, its threads counted by name (`/proc/self/task/*/comm`) every 20 ms; each cell is the range over 3 runs. The quota is
`systemd-run --user --scope -p CPUQuota=<n>%`:

| Quota | Variable set | `lance-cpu` peak | `lance_background` after the scan / during the build / idle | OpenBLAS workers started by `import numpy` | `pa.cpu_count()` | Build CPU/wall |
| --- | --- | --- | --- | --- | --- | --- |
| none (20 CPUs) | none | 12-14 | 21 / 29-31 / 20 | 19 | 20 | 12.7-12.8 |
| 1 CPU | none | 2 | 2 / 11-16 / 1 | 19 | 20 | 1.0 |
| 1 CPU | `OMP_NUM_THREADS=1` | 2 | 2 / 10-13 / 1 | 0 | 1 | 1.0 |
| 4 CPUs | none | 3 | 5 / 15-19 / 4 | 19 | 20 | 3.6 |
| none | `LANCE_CPU_THREADS=1` | 2 | 21 / 30 / 20 | 19 | 20 | 10.8-11.0 |
| 1 CPU | `LANCE_CPU_THREADS=8` | 9 | 2 / 10-12 / 1 | 19 | 20 | 1.0 |

- **`LANCE_CPU_THREADS` moves `lance-cpu` in both directions, and the work that runs there with it.** Compacting 64
  fragments of 4,000 rows into one took 0.2-0.3 s at 2.0-2.1 CPU/wall unset and 1.5 at `LANCE_CPU_THREADS=1`, its CPU
  split between `lance-cpu` and `lance_background` (no quota, 2 runs each). It bounds no other pool: at 1 the IVF_PQ
  build still ran at 10.8-11.0 CPU/wall, on rayon's threads. A quota bounds all three Lance pools: rayon's ran the build
  on 20, 1 and 4 threads with no quota, a 1-CPU and a 4-CPU quota (1 run each). The lakehouse builds no index and
  compacts no table (ADR 0162); a bring-your-own job's process runs those pools.
- **An idle `lance_background` is its workers, one per CPU of the quota.** The 10-19 during the build are blocking
  threads, so a count of a process under load includes them, whatever its quota.
- **OpenBLAS and pyarrow ignore the quota**: 19 workers and a 20-wide pool under a 1-CPU quota, as with none. Both read
  `OMP_NUM_THREADS`.

Measured on pylance 12.0.0, 2026-09-25, on a 64-CPU host, by thread name after a fresh process writes a 200,000-row
local table and scans it once (5 runs each): with no quota, `lance_background` held 6-7, 18-19 and 66-67 threads at 4,
16 and 64 visible CPUs (`taskset -c`), and neither `LANCE_CPU_THREADS` (1, 8, 64) nor `LANCE_IO_THREADS` (2, 64) moved
that base. Its threads started on demand follow the IO pool: scanning a 3,000,000-row, 15-file local table added 10-16
of them by default, 1-3 at `LANCE_IO_THREADS=2` and 13-37 at `=64` (3 runs each). On the estate's S3 store the IO pool
is 64 wide by default; how that shows in `lance_background` there is not measured.

### Transaction properties (pylance 13.0.0, 2026-10-14)

What [[LH-225]] relies on was measured:

- **They persist with the commit.** `write_dataset(..., transaction_properties=...)`, `LanceDataset.insert(...,
  transaction_properties=...)` (passed through to `write_dataset`) and `LanceDataset.commit(Transaction(...,
  transaction_properties=...))` each write them into the version's transaction, and
  `read_transaction(v).transaction_properties` returns them. A stock client committing through the namespace under
  `managed_versioning` carries them in the transaction its staged manifest names.
- **`update`, `delete` and `add_columns` take none**, and neither does `MergeInsertBuilder.execute`; a merge can carry
  them only through `execute_uncommitted` and `LanceDataset.commit`.
- **That path drops the merge's key check under a race.** The Python `LanceOperation.Update` has no inserted-rows
  filter, so `LanceDataset.commit` rebases an `execute_uncommitted` merge over a writer that landed first without
  re-checking keys: two racing `when_matched_fail().when_not_matched_insert_all()` inserts of one key both committed,
  with `max_retries=0` as well, where `execute` refuses the second. A detached commit finalized at exactly the next
  version through the `dir` backend's `create_table_version` loses the race instead (`ConcurrentModificationError`,
  "Version 2 already exists ... with different content"), and re-planning sees the winner's rows.
- **`cleanup_old_versions` deletes `_transactions/`**, so a reader of the stamp must run inside version retention.

## Re-vendoring

```bash
D=$(mktemp -d)
git -C "$D" clone -q --depth 1 --filter=blob:none --sparse https://github.com/lance-format/lance.git lance
git -C "$D/lance" sparse-checkout set docs/src
git -C "$D" clone -q --depth 1 --filter=blob:none --sparse https://github.com/lance-format/lance-namespace.git ns
git -C "$D/ns" sparse-checkout set docs/src
rm -rf lance_docs/lance lance_docs/ns_catalog && mkdir -p lance_docs/lance lance_docs/ns_catalog
cp -a "$D/lance/docs/src/." lance_docs/lance/ && rm -rf lance_docs/lance/community/cards && cp -a "$D/ns/docs/src/." lance_docs/ns_catalog/
git -C "$D/lance" log -1 --format='%H %cs'; git -C "$D/ns" log -1 --format='%H %cs'
uv run pytest tests/integration/test_spec_conformance.py -q
```

Then, in the same commit: update the two pins above (a pin that names a different commit than the bytes is worse than
no pin), regenerate the page lists of `docs/lance/{file-format,guide,namespace}.md`, re-point every citation whose page
or line moved (a line citation names the same text in the new copy), and re-read the "ahead of the installed pylance"
list against the lock.
