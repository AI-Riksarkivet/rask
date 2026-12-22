# 0018. Lance-spec landmines

**Status:** accepted.

**Decision.** Catalog code and pipeline code honour these constraints of the format and the spec. Breaking one passes
tests and fails silently.

- `enable_stable_row_ids` takes effect only at create and is ignored later, so check the `FLAG_STABLE_ROW_IDS` bit
  rather than trust the request. A table created wrong must be recreated.
- `data_storage_version` is fixed for a dataset, and blob v2 needs 2.2.
- A secondary index references the row address, not `_rowid`, and compaction invalidates it. Stable row ids for indexes
  are experimental.
- Conflicts are judged per operation: `Append` rebases over `Append`, while `Overwrite` and `Restore` do not. A commit
  retry loop classifies the error instead of retrying blindly.
- Creating a tag or a branch makes no version, so anything that follows a table by its versions does not see it.
- Implement to the spec's model files, not its prose: a rename takes `RenameTableRequest.new_table_name` and
  `new_namespace_id`, never `new_id`.
