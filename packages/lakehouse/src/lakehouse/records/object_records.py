"""The control-root records a governed object holds under its uuid, in one list (ADR 0173 §8, [[LH-523]]).

Every record rask attaches to a table or namespace on the control root is keyed ``record_key(<prefix>, kind, uuid)``,
by the uuid the catalog minted for the object, never by its name. A rename keeps the uuid, so it moves no record, and a
name another object gave up reaches none of them. A door that ends an object ends its records through
:data:`OBJECT_RECORD_PREFIXES` rather than naming the stores one by one, so none ends some and forgets the rest; a
record an ending missed governs nothing, since no other object holds its uuid.

Not listed, each for its own reason:

- A table's history fence (:mod:`lakehouse.records.history_fences`) ends last, after the object's rows
  (:func:`end_history_fence`): an ending that holds it keeps every branch step on the table out until those rows are
  gone, and a branch step taking it once the record went would write its row under a table about to lose its own.

- The trash record (:mod:`lakehouse.records.trash`) is the record of an object that is not live, and a drop files it
  rather than ending it.
- Grants live in OpenFGA; the catalog's ``authz.object_grants`` revokes them.
- An object's deletion protection, a table's data contract and a table's or namespace's maintenance policy are rows of
  the catalog's database (ADR 0230), which the catalog's ``services.object_endings`` ends with these, under the same uuid.
- Location claims and base records are keyed by the table's location, and the claim records the uuid.
- A clone's ending (:mod:`catalog.services.clone_ending_records`) is keyed by its location too, and is filed BY the ending of the
  object, to outlive it until the clone's holds are released: ending it here would end it before its work is done.
- A due record and an erasure obligation each end on their own terms: the sweep clears a due record no table holds,
  and an obligation stays as the record of a request.

Every function is BLOCKING IO; callers threadpool it.
"""

import logging
from typing import Final

from lakehouse.records import commit_records, commit_turns, control_prefixes, file_identities, history_fences, maintenance_policies
from lakehouse.records.record_store import delete_record, record_key
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


__all__ = [
    "OBJECT_RECORD_PREFIXES",
    "end_history_fence",
    "end_object_records",
]


#: Every control-root registry holding one record per object under its uuid.
OBJECT_RECORD_PREFIXES: Final = (
    commit_turns.PREFIX,
    commit_records.MARKS_PREFIX,
    control_prefixes.LABELS,
)


def end_object_records(control_root: str, storage_options: StorageOptions, kind: str, *, uuid: str) -> list[str]:
    """Delete every record the object ``uuid`` names holds, and return the prefixes of the records that existed.

    A table also holds one record per stock commit whose author the catalog recorded (:mod:`commit_records`), one per
    commit that added a file (:mod:`file_identities`) and maintenance's stamps (:func:`maintenance_policies.end_table_state`),
    each under a directory of its uuid, which go with the rest.
    """
    ended: list[str] = []
    for prefix in OBJECT_RECORD_PREFIXES:
        if delete_record(control_root, storage_options, record_key(prefix, kind, uuid)):
            ended.append(prefix)
    if kind == "table" and commit_records.end_authors(control_root, storage_options, uuid):
        ended.append(commit_records.AUTHORS_PREFIX)
    if kind == "table" and file_identities.end(control_root, storage_options, uuid):
        ended.append(file_identities.PREFIX)
    if kind == "table" and maintenance_policies.end_table_state(control_root, storage_options, uuid):
        ended.append(maintenance_policies.STATE_PREFIX)
    return ended


def end_history_fence(control_root: str, storage_options: StorageOptions, *, uuid: str) -> None:
    """Delete the history fence record of the table ``uuid``, once the rest of what it kept has ended. A hold still on
    it ends with it: its release finds no record and returns. Never raises: the ending it closes is complete, and a
    record the store kept governs nothing, since its holds lapse and no other table holds the uuid."""
    try:
        delete_record(control_root, storage_options, history_fences.fence_key(uuid))
    except OSError as exc:
        log.warning("history_fence_not_ended", extra={"table_uuid": uuid, "error": str(exc)[:300]})
