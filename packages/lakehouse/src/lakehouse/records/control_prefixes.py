"""The segments on a store that hold the estate's own state, never a table's bytes ([[LH-532]]): each spelled here once.

One set, read by every plane that judges a path: the catalog's destructive drop refuses a location crossing one
(``catalog.services.tables.destroy``), the maintenance purge refuses a trash record whose location crosses one
(``maintenance.services.purge``), and discovery never descends into one (``maintenance.services.discovery``). A
location crossing a control prefix names a record store, a lease, a staging area or a backup, so a delete there
destroys the estate's own registries, and a walk into one costs round trips and records coverage gaps that block the
purge's clean-report gate.

Every store that keeps state under a control root takes its prefix from here rather than spelling it, so a store the set
does not name cannot exist. The set is in three classes, which a control-root backup reads
(``scripts/control_root_backup.py``): the records it copies and a restore brings back, the leases and caches it skips
because each lapses on the store's clock, and the three that are not control-root records at all.
"""

from typing import Final


__all__ = [
    "BACKUPS",
    "COMMIT_AUTHORS",
    "COMMIT_MARKS",
    "COMMIT_PENDING",
    "COMMIT_TURNS",
    "CONTROL_PREFIXES",
    "FILE_IDENTITIES",
    "HISTORY_FENCES",
    "LEASE_PREFIXES",
    "MAINTENANCE_FILES",
    "NAMESPACE_INDEX",
    "RECORD_PREFIXES",
    "STAGING",
]


# The retired records: rows of the catalog's database since revisions 0037 to 0040 (ADR 0230 §4), so no lakehouse code
# reads or writes them. They stay named while the control-root backup that copies them stands, and so that no path guard
# or walk treats what an upgraded estate left under them as a table's bytes.
COMMIT_AUTHORS: Final = "_commit_authors"
COMMIT_MARKS: Final = "_commit_marks"
FILE_IDENTITIES: Final = "_file_identities"
MAINTENANCE_FILES: Final = "_maintenance_files"

#: Retired with the records above, each a lease that lapsed on the store's clock: a door's filing of a commit it is about to
#: make is a row (revision 0037), a hold of a table's history is one (revision 0039), and so is a ref's commit turn
#: (revision 0040).
COMMIT_TURNS: Final = "_commit_turns"
COMMIT_PENDING: Final = "_commit_pending"
HISTORY_FENCES: Final = "_history_fences"

#: The namespace backend's own index of a root: a Lance dataset, not a record (``lance-dir.md``).
NAMESPACE_INDEX: Final = "__manifest"
#: Where a distributed write lands its output before the merge that converges it into the tier.
STAGING: Final = "_staging"
#: The control-root backups.
BACKUPS: Final = "_backups"


RECORD_PREFIXES: Final[frozenset[str]] = frozenset(
    {
        COMMIT_AUTHORS,
        COMMIT_MARKS,
        FILE_IDENTITIES,
        MAINTENANCE_FILES,
    }
)
"""The records a control-root backup copies and a restore brings back."""

LEASE_PREFIXES: Final[frozenset[str]] = frozenset({COMMIT_TURNS, COMMIT_PENDING, HISTORY_FENCES})
"""The records that lapse: a restored one would hold a turn, a pending commit or a fence whose time has passed."""

CONTROL_PREFIXES: Final[frozenset[str]] = RECORD_PREFIXES | LEASE_PREFIXES | {NAMESPACE_INDEX, STAGING, BACKUPS}
"""Every segment that holds the estate's own state, which no table's location crosses."""
