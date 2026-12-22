"""The filters of a table's change feed, and the refusal of a window they would answer wrongly.

Lance keeps two version columns per row (`lance_docs/lance/format/table/row_id_lineage.md`). A wrong filter over them does
not fail: it answers the wrong rows. Scan the table as it was at the window's end, because a row updated again after the
window carries the later version and would be missing.

A window that starts at version 0 is the whole table at its end. It needs neither `unfollowable` nor the manifest of
version 1, which maintenance may have removed.
"""

from collections.abc import Sequence
from typing import Final

import lance
from lance import LanceOperation
from lance_namespace import InvalidInputError, InvalidTableStateError

from catalog.schemas import ChangeKind


_CREATED = "_row_created_at_version"
_UPDATED = "_row_last_updated_at_version"

#: The columns added to every projection, since Lance returns them only when they are named. `_rowid` tells which row an
#: update applies to, for a table without a primary key.
FEED_COLUMNS: Final = (_CREATED, _UPDATED, "_rowid")


def require_row_versions(*, stable_row_ids: bool, table: str) -> None:
    """Refuse a change feed over a table without stable row ids.

    Such a table still answers both version columns, at 1 for every row, so its feed would be empty whatever changed. The
    ids can only be turned on when a table is created, and a registered table may lack them.

    Raises:
        InvalidTableStateError: The table has no stable row ids.
    """
    if not stable_row_ids:
        raise InvalidTableStateError(
            f"table {table} was created without stable row ids, so Lance tracks no row versions and keeps no deleted-row record "
            "for it: a change feed would answer an empty window whatever changed. Recreate it with enable_stable_row_ids=True."
        )


def validate_window(*, begin_version: int, end_version: int | None) -> None:
    """Refuse a malformed window, whose empty feed would read as "nothing changed".

    Raises:
        InvalidInputError: The window begins below 0, or ends before it begins.
    """
    if begin_version < 0:
        raise InvalidInputError(f"begin_version must be >= 0 (got {begin_version}) — version 0 is the empty dataset, so there is no wider window")
    if end_version is not None and end_version < begin_version:
        raise InvalidInputError(
            f"begin_version {begin_version} is after end_version {end_version} — an inverted window answers no rows, "
            "which is indistinguishable from 'nothing changed'"
        )


def unfollowable(transaction: lance.Transaction | None) -> str | None:
    """Why the version columns cannot describe a window holding `transaction`, or `None` when they can.

    A Restore and an Overwrite replace the table. An Update that names `fields_modified` rewrote a column in place, and
    Lance leaves the row's version unchanged then (pylance 12.0.0). `update` and `merge_insert` name none.
    """
    if transaction is None:
        return "records no transaction"
    operation = transaction.operation
    if isinstance(operation, LanceOperation.Restore):
        return "is a Restore, which replaces the table with an earlier version"
    if isinstance(operation, LanceOperation.Overwrite):
        return "is an Overwrite, which replaces every row"
    if isinstance(operation, LanceOperation.Update) and operation.fields_modified:
        return f"rewrote field ids {list(operation.fields_modified)} in place, which moves no row's version"
    return None


def change_filter(*, begin_version: int, end_version: int | None, kind: ChangeKind) -> str:
    """The SQL filter for the rows that changed after `begin_version`, up to and including `end_version`.

    An `end_version` of `None` puts no upper bound on the filter. Do not replace it with the table's current version: rows
    that land between that read and the scan would be left out.

    The `updated` filter also requires that the row existed at `begin_version`, or every insert would be reported twice.

    Raises:
        InvalidInputError: The window is malformed, or `kind` is `deleted`, which no filter can select.
    """
    validate_window(begin_version=begin_version, end_version=end_version)
    if kind == "deleted":
        raise InvalidInputError(
            "a 'deleted' feed is not a scan predicate: the row is gone from the table, so no filter over "
            "the version columns can name it — the door serves it from the transaction range instead"
        )
    if kind == "inserted":
        clauses = [f"{_CREATED} > {begin_version}"]
        if end_version is not None:
            clauses.append(f"{_CREATED} <= {end_version}")
        return " AND ".join(clauses)
    clauses = [f"{_CREATED} <= {begin_version}", f"{_UPDATED} > {begin_version}"]
    if end_version is not None:
        clauses.append(f"{_UPDATED} <= {end_version}")
    return " AND ".join(clauses)


def feed_projection(columns: Sequence[str] | None, *, data_columns: Sequence[str]) -> list[str]:
    """`columns`, or every one of `data_columns` when `None`, with `FEED_COLUMNS` added.

    A reader needs the versions to know where its next window begins. A column already asked for is not added again,
    because Lance refuses a projection that names one twice.
    """
    chosen = list(columns) if columns is not None else list(data_columns)
    return chosen + [column for column in FEED_COLUMNS if column not in chosen]
