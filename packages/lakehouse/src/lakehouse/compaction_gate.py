"""Whether compacting a dataset is refused.

Maintenance's due list and the catalog's `version/create` both ask here, so a table listed as due is one whose
compaction the catalog admits. Every branch is a shallow clone inside its table and so sets the base-paths flag
(`lance_docs/lance/format/table/branch_tag.md` § Branch Dataset Layout). A base inside the table is therefore not
weighed, and every other base is.
"""

import logging

from lakehouse.lancekit.features import (
    FLAG_BASE_PATHS,
    BasePathRef,
    CompactionBases,
    FragmentCarrier,
    data_file_base_paths,
    describe_compaction_unsupported_flags,
    gather_compaction_bases,
    manifest_feature_flags,
)
from lakehouse.records.base_registry import is_own
from lakehouse.storage.objectfs import dataset_root_probe
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


def compaction_refusal(ds: FragmentCarrier, table_location: str, storage_options: StorageOptions) -> str | None:
    """Why compacting `ds` is refused, or `None`.

    `table_location` is the root of the table `ds` belongs to, for a branch's handle too. When it is empty no base can be
    probed, and a dataset that sets the base-paths flag is refused. A dataset that sets the flag costs one store request
    per base outside the table; any other costs none.
    """
    reader, writer = manifest_feature_flags(ds)
    if not (table_location and (reader | writer) & FLAG_BASE_PATHS):
        return describe_compaction_unsupported_flags(reader, writer, None)
    # Bound to the table's store: a base without a scheme, probed on its own, reads as a local path, finds nothing, and
    # would permit compacting a real clone.
    probe = dataset_root_probe(table_location, storage_options)
    gathered = gather_compaction_bases(ds, lambda path: _own(table_location, path) or probe(path))
    if not any(_own(table_location, base.path) for base in gathered.bases):
        return describe_compaction_unsupported_flags(reader, writer, gathered)
    foreign = _outside_the_table(ds, gathered, table_location)
    if not foreign.bases and foreign.data_resolves_through_a_base is False:
        return describe_compaction_unsupported_flags(reader & ~FLAG_BASE_PATHS, writer & ~FLAG_BASE_PATHS, None)
    return describe_compaction_unsupported_flags(reader, writer, foreign)


def _own(table_location: str, path: str) -> bool:
    """Whether a base at `path` lies inside the table rooted at `table_location`, in its store."""
    return is_own(table_location, BasePathRef(path=path))


def _outside_the_table(ds: FragmentCarrier, gathered: CompactionBases, table_location: str) -> CompactionBases:
    """The bases outside the table, and whether a data file resolves through one (`None` when that cannot be read)."""
    try:
        through: bool | None = any(not _own(table_location, path) for path in data_file_base_paths(ds))
    except Exception as exc:  # noqa: BLE001 - an unread base is a refusal, never a permit
        log.warning("compaction_data_file_bases_unread", extra={"location": table_location, "error": str(exc)})
        through = None
    return CompactionBases(bases=[base for base in gathered.bases if not _own(table_location, base.path)], data_resolves_through_a_base=through)


__all__ = ["compaction_refusal"]
